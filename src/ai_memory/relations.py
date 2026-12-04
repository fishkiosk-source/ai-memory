"""Typed, provenance-bearing links between fact versions and episodes."""

from __future__ import annotations

import json
import sqlite3
import time

EVIDENCE_RELATIONS = frozenset({"derived_from", "supports", "contradicts"})
FACT_RELATIONS = frozenset({"supersedes", "contradicts", "derived_from"})


def _namespace(con: sqlite3.Connection, table: str, ref_id: str) -> str | None:
    if table not in {"facts", "episodes"}:
        raise ValueError(f"unsupported relationship endpoint table: {table}")
    row = con.execute(f"SELECT ns FROM {table} WHERE id=?", (ref_id,)).fetchone()
    if row is not None:
        return row["ns"] or "default"
    trash_exists = con.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='trash'"
    ).fetchone()
    if not trash_exists:
        return None
    row = con.execute(
        "SELECT row FROM trash WHERE id=? AND tbl=?", (ref_id, table)
    ).fetchone()
    if row is None:
        return None
    try:
        record = json.loads(row["row"] or "{}")
    except (TypeError, ValueError):
        return None
    return (record.get("ns") or "default") if isinstance(record, dict) else None


def add_fact_evidence(
    con: sqlite3.Connection,
    fact_id: str,
    episode_id: str,
    relation: str = "derived_from",
    context: str = "",
    asserted_by: str = "system",
    created_at: float | None = None,
) -> bool:
    if relation not in EVIDENCE_RELATIONS:
        raise ValueError(f"invalid fact-evidence relation: {relation}")
    fact_ns = _namespace(con, "facts", fact_id)
    episode_ns = _namespace(con, "episodes", episode_id)
    if fact_ns is None or episode_ns is None or fact_ns != episode_ns:
        return False
    cur = con.execute(
        "INSERT OR IGNORE INTO fact_evidence"
        "(fact_id,episode_id,relation,context,asserted_by,created_at,ns)"
        " VALUES(?,?,?,?,?,?,?)",
        (
            fact_id,
            episode_id,
            relation,
            context,
            asserted_by,
            time.time() if created_at is None else created_at,
            fact_ns,
        ),
    )
    return cur.rowcount > 0


def add_fact_relation(
    con: sqlite3.Connection,
    src_fact_id: str,
    dst_fact_id: str,
    relation: str,
    namespace: str = "default",
    context: str = "",
    asserted_by: str = "system",
    created_at: float | None = None,
) -> bool:
    if relation not in FACT_RELATIONS:
        raise ValueError(f"invalid fact relation: {relation}")
    if src_fact_id == dst_fact_id:
        raise ValueError("a fact cannot have a relation to itself")
    cur = con.execute(
        "INSERT OR IGNORE INTO fact_relations"
        "(src_fact_id,dst_fact_id,relation,context,asserted_by,created_at,ns)"
        " VALUES(?,?,?,?,?,?,?)",
        (
            src_fact_id,
            dst_fact_id,
            relation,
            context,
            asserted_by,
            time.time() if created_at is None else created_at,
            namespace,
        ),
    )
    return cur.rowcount > 0


def remove_episode_links(con: sqlite3.Connection, episode_ids: set[str]) -> int:
    if not episode_ids:
        return 0
    ids = list(episode_ids)
    removed = 0
    for start in range(0, len(ids), 400):
        batch = ids[start : start + 400]
        qs = ",".join("?" for _ in batch)
        cur = con.execute(
            f"DELETE FROM fact_evidence WHERE episode_id IN ({qs})", tuple(batch)
        )
        removed += cur.rowcount
    return removed


def remove_fact_links(con: sqlite3.Connection, fact_ids: set[str]) -> int:
    if not fact_ids:
        return 0
    ids = list(fact_ids)
    removed = 0
    for start in range(0, len(ids), 400):
        batch = ids[start : start + 400]
        qs = ",".join("?" for _ in batch)
        args = tuple(batch)
        removed += con.execute(
            f"DELETE FROM fact_evidence WHERE fact_id IN ({qs})", args
        ).rowcount
        removed += con.execute(
            f"DELETE FROM fact_relations WHERE src_fact_id IN ({qs}) "
            f"OR dst_fact_id IN ({qs})",
            (*args, *args),
        ).rowcount
    return removed


def backfill_edge_namespaces(con: sqlite3.Connection) -> int:
    """Populate namespace columns for links created before v2 migration."""
    changed = 0
    for edge in con.execute("SELECT rowid,fact_id FROM fact_evidence").fetchall():
        namespace = _namespace(con, "facts", edge["fact_id"])
        if namespace is not None:
            con.execute(
                "UPDATE fact_evidence SET ns=? WHERE rowid=?",
                (namespace, edge["rowid"]),
            )
            changed += 1
    for edge in con.execute("SELECT rowid,src_fact_id FROM fact_relations").fetchall():
        namespace = _namespace(con, "facts", edge["src_fact_id"])
        if namespace is not None:
            con.execute(
                "UPDATE fact_relations SET ns=? WHERE rowid=?",
                (namespace, edge["rowid"]),
            )
            changed += 1
    return changed


def backfill_legacy_relationships(con: sqlite3.Connection) -> dict:
    """Migrate legacy source IDs and supersession pointers idempotently."""
    episode_ns = {
        row["id"]: (row["ns"] or "default")
        for row in con.execute("SELECT id, ns FROM episodes").fetchall()
    }
    fact_rows = con.execute(
        "SELECT id,ns,source_episodes,updated,superseded_by FROM facts"
    ).fetchall()
    facts = {row["id"]: dict(row) for row in fact_rows}
    trash_exists = con.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='trash'"
    ).fetchone()
    if trash_exists:
        for row in con.execute("SELECT id,row FROM trash WHERE tbl='episodes'"):
            try:
                episode = json.loads(row["row"] or "{}")
            except (TypeError, ValueError):
                continue
            if isinstance(episode, dict):
                episode_ns[row["id"]] = episode.get("ns") or "default"
        for row in con.execute("SELECT id,row FROM trash WHERE tbl='facts'"):
            try:
                fact = json.loads(row["row"] or "{}")
            except (TypeError, ValueError):
                continue
            if isinstance(fact, dict) and fact.get("id"):
                facts[fact["id"]] = fact

    evidence_added = 0
    for fact_id, fact in facts.items():
        fact_ns = fact["ns"] or "default"
        try:
            refs = json.loads(fact.get("source_episodes") or "[]")
        except (TypeError, ValueError):
            refs = []
        if isinstance(refs, list):
            for episode_id in refs:
                if (
                    isinstance(episode_id, str)
                    and episode_id in episode_ns
                    and episode_ns[episode_id] == fact_ns
                ):
                    evidence_added += add_fact_evidence(
                        con,
                        fact_id,
                        episode_id,
                        relation="derived_from",
                        asserted_by="migration",
                        created_at=float(fact.get("updated") or time.time()),
                    )

    relations_added = 0
    for old_id, old in facts.items():
        new_id = old.get("superseded_by")
        new = facts.get(new_id)
        if (
            new_id
            and new is not None
            and (old.get("ns") or "default") == (new.get("ns") or "default")
        ):
            relations_added += add_fact_relation(
                con,
                new_id,
                old_id,
                "supersedes",
                namespace=old.get("ns") or "default",
                asserted_by="migration",
                created_at=float(old.get("updated") or time.time()),
            )

    return {"evidence_added": evidence_added, "relations_added": relations_added}
