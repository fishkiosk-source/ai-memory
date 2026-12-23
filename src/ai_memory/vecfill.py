"""Fill missing vector rows (shared by SDK, CLI and the consolidation worker).

Keeping this in one place matters: the "which rows count as missing" rule has to
match between the writer that skips vectors (offline / hash-disabled) and the
repair path. Facts are special-cased — superseded rows must never get a vector
back (T1.3), because a live vector slot for a dead fact resurrects it in recall.
"""

from __future__ import annotations

import sqlite3
from typing import Callable

from .db import vec_delete, vec_insert
from .embeddings import CHUNK_CHARS

VecFn = Callable[[str], "list[float] | None"]

JOBS = (
    ("episodes", "vec_episodes", lambda r: r["text"]),
    ("facts", "vec_facts", lambda r: f"{r['entity']} {r['key']} {r['value']}"),
    (
        "procedures",
        "vec_procedures",
        lambda r: (
            f"{r['trigger'] if 'trigger' in r.keys() else ''} "
            f"{r['steps'] if 'steps' in r.keys() else ''}"
        ),
    ),
)


def _missing_ids(con: sqlite3.Connection, base: str, vec_tbl: str) -> list:
    """Rows in `base` with no vector. Superseded facts never count (T1.3)."""
    is_fact = base == "facts"
    try:
        return [
            r[0]
            for r in con.execute(
                f"SELECT id FROM {base} WHERE id NOT IN "
                f"(SELECT id FROM {vec_tbl})"
                + (" AND (status IS NULL OR status='active')" if is_fact else "")
            ).fetchall()
        ]
    except Exception:  # vec tables absent
        return []


def has_pending_vectors(con: sqlite3.Connection) -> bool:
    """True when backfill_vecs() would have anything to fill or evict.

    Cheap read-only probe for the worker: it lets the cron skip loading the
    sentence-transformer model on cycles where there is no work at all.
    """
    for base, vec_tbl, _text_fn in JOBS:
        if _missing_ids(con, base, vec_tbl):
            return True
    try:
        stale = con.execute(
            "SELECT 1 FROM vec_facts WHERE id IN "
            "(SELECT id FROM facts WHERE status IS NOT NULL AND status!='active')"
            " LIMIT 1"
        ).fetchone()
    except Exception:
        stale = None
    return stale is not None


def backfill_vecs(con: sqlite3.Connection, vec_fn: VecFn) -> dict:
    """Recompute vectors for rows missing from the vec tables. Returns counts."""
    out: dict = {}
    for base, vec_tbl, text_fn in JOBS:
        try:
            is_fact = base == "facts"
            missing = _missing_ids(con, base, vec_tbl)
            if is_fact:
                evicted = 0
                for r in con.execute("SELECT id FROM vec_facts").fetchall():
                    row = con.execute(
                        "SELECT status FROM facts WHERE id=?", (r["id"],)
                    ).fetchone()
                    if row and (row["status"] or "active") != "active":
                        vec_delete(con, "vec_facts", r["id"])
                        evicted += 1
                out.setdefault("facts_evicted", evicted)
        except Exception:
            missing = []
        done, failed = 0, 0
        for mid in missing:
            row = con.execute(f"SELECT * FROM {base} WHERE id=?", (mid,)).fetchone()
            if row is None:
                continue
            try:
                vec = vec_fn(text_fn(row))
            except Exception:
                vec = None
            if vec is None:
                failed += 1
                continue
            try:
                vec_insert(con, vec_tbl, mid, vec)
                done += 1
            except Exception:
                failed += 1
        out[base] = {"missing": len(missing), "filled": done, "failed": failed}
    try:
        con.commit()
    except Exception:
        pass
    return out


def reembed_long_vecs(
    con: sqlite3.Connection, vec_fn: VecFn, min_chars: int = CHUNK_CHARS
) -> dict:
    """Recompute vectors for rows whose embed text exceeds ``min_chars``.

    Vectors written before chunk-mean-pooling (embeddings.CHUNK_CHARS)
    were truncated to the embedder's first ~256 wordpieces, so long
    episodes/facts lost their tails in vec recall (FTS was unaffected).
    Re-embedding with the current embedder replaces those slots in place
    (vec_insert delete-then-insert); superseded facts are skipped, as in backfill.
    Returns per-table counts.
    """
    out: dict = {}
    for base, vec_tbl, text_fn in JOBS:
        is_fact = base == "facts"
        checked = refreshed = failed = 0
        try:
            rows = con.execute(f"SELECT * FROM {base}").fetchall()
        except Exception:
            rows = []
        for row in rows:
            if is_fact and (row["status"] or "active") != "active":
                continue
            text = text_fn(row)
            if len(text or "") <= min_chars:
                continue
            checked += 1
            try:
                vec = vec_fn(text)
            except Exception:
                vec = None
            if vec is None:
                failed += 1
                continue
            try:
                vec_insert(con, vec_tbl, row["id"], vec)
                refreshed += 1
            except Exception:
                failed += 1
        out[base] = {"checked": checked, "refreshed": refreshed, "failed": failed}
    try:
        con.commit()
    except Exception:
        pass
    return out
