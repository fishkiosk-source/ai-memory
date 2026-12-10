"""Write path: store episodes / facts / procedures / working (+vec index)."""

from __future__ import annotations
import json
import random
import re
import sqlite3
import time

from . import salience
from .db import has_vec, vec_delete, vec_insert, vec_search  # noqa: F401 (re-export)
from . import relations as R


def _nid(prefix: str = "mem") -> str:
    return f"{prefix}_{int(time.time() * 1000):x}_{random.randint(0, 0xFFFF):04x}"


# Procedure-only semantic dedupe threshold (T2.4). Fact similarity is diagnostic,
# not enough to supersede a fact with a different key; see doctor.fact_audit.
PROC_MERGE_SIM = 0.90  # procedure near-duplicate trigger+steps → merge


def normalize_fact_key(entity: str, key: str) -> str:
    """Strip a redundant ``<entity>.`` prefix from a fact key.

    Agents often store key="user.name" with entity="user" (rendered later as
    user.user.name). Normalizing at write time makes such a store land on the
    same (entity, key) row as the clean form instead of a second parallel fact.
    """
    cleaned = (key or "").strip()
    ent = (entity or "").strip()
    if ent and cleaned.lower().startswith(ent.lower() + "."):
        stripped = cleaned[len(ent) + 1 :].strip()
        if stripped:
            return stripped
    return cleaned


def clean_fact_value(entity: str, key: str, value: str) -> str:
    """Strip a leading ``entity.key =`` / ``key =`` prefix from a fact value.

    Agents frequently store the whole rendered line ("project.bot-status =
    CLOSED ...") as the value for entity=project, key=bot-status, so recall
    renders it twice ("project.bot-status = project.bot-status = CLOSED ...").
    Only a prefix at the very start of the value is stripped, repeatedly, so
    double-prefixed legacy values clean up at read time too.
    """
    if value is None:
        return value
    ent = (entity or "").strip()
    nkey = normalize_fact_key(entity, key)
    patterns: list[str] = []
    if ent and nkey:
        patterns.append(re.escape(ent) + r"\." + re.escape(nkey))
    if nkey:
        patterns.append(re.escape(nkey))
    # A different entity's prefix (entity=user, value="project.x = ...") is
    # still a rendered fact line, not statement content.
    patterns.append(r"[A-Za-z][\w\-]*\.[A-Za-z][\w\-]*")
    prefix_re = re.compile(r"\s*(?:" + "|".join(patterns) + r")\s*=\s*", re.I)
    out = value
    for _ in range(3):
        m = prefix_re.match(out)
        if not m:
            break
        out = out[m.end() :]
    return out


def _is_active(status: str | None) -> bool:
    return (status or "active") == "active"


# Working memory is short-lived (session context). Drop trivia older than this so
# the table doesn't grow without bound across sessions.
WORKING_TTL_DAYS = 7


def store_episode(
    con: sqlite3.Connection,
    text: str,
    actor: str = "user",
    harness: str = "opencode",
    importance: float | None = None,
    vec: list[float] | None = None,
    namespace: str = "default",
) -> str:
    imp = salience.score(text, "episode", importance)
    mid = _nid("ep")
    ts = time.time()
    con.execute(
        "INSERT INTO episodes(id,ts,actor,text,harness,importance,ns) VALUES(?,?,?,?,?,?,?)",
        (mid, ts, actor, text, harness, imp, namespace),
    )
    con.execute("INSERT INTO episodes_fts(id,text) VALUES(?,?)", (mid, text))
    vec_insert(con, "vec_episodes", mid, vec)
    con.commit()
    return mid


def _supersede_row(con: sqlite3.Connection, old_id: str, new_id: str) -> None:
    """Mark old row superseded and drop its index slots (T1.3 hygiene)."""
    row = con.execute("SELECT ns FROM facts WHERE id=?", (old_id,)).fetchone()
    namespace = (row["ns"] or "default") if row else "default"
    con.execute(
        "UPDATE facts SET status='superseded', superseded_by=? WHERE id=?",
        (new_id, old_id),
    )
    con.execute("DELETE FROM facts_fts WHERE id=?", (old_id,))
    vec_delete(con, "vec_facts", old_id)
    R.add_fact_relation(
        con,
        new_id,
        old_id,
        "supersedes",
        namespace=namespace,
        asserted_by="write_path",
    )


def _add_fact_sources(
    con: sqlite3.Connection, fact_id: str, episode_ids: list[str]
) -> None:
    for episode_id in episode_ids:
        if isinstance(episode_id, str) and episode_id:
            R.add_fact_evidence(
                con,
                fact_id,
                episode_id,
                relation="derived_from",
                asserted_by="store_path",
            )


def remove_episode_sources(con: sqlite3.Connection, episode_ids: set[str]) -> int:
    """Remove references to permanently deleted episodes from fact rows.

    This updates active facts and restorable fact snapshots in trash. Soft-delete
    itself does not call this: source links remain valid during the restore window.
    The caller owns the transaction and commit.
    """
    ids = {ref for ref in episode_ids if ref}
    if not ids:
        return 0

    removed = 0

    def clean(raw: str | None) -> tuple[str | None, int]:
        nonlocal removed
        try:
            refs = json.loads(raw or "[]")
        except (TypeError, ValueError):
            return raw, 0
        if not isinstance(refs, list):
            return raw, 0
        kept = [ref for ref in refs if not (isinstance(ref, str) and ref in ids)]
        count = len(refs) - len(kept)
        if count == 0:
            return raw, 0
        removed += count
        return json.dumps(kept), count

    for row in con.execute(
        "SELECT id, source_episodes FROM facts WHERE source_episodes IS NOT NULL"
    ).fetchall():
        updated, count = clean(row["source_episodes"])
        if count:
            con.execute(
                "UPDATE facts SET source_episodes=? WHERE id=?", (updated, row["id"])
            )

    has_trash = con.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='trash'"
    ).fetchone()
    if has_trash:
        for row in con.execute(
            "SELECT id, row FROM trash WHERE tbl='facts'"
        ).fetchall():
            try:
                fact = json.loads(row["row"] or "{}")
            except (TypeError, ValueError):
                continue
            if not isinstance(fact, dict):
                continue
            updated, count = clean(fact.get("source_episodes"))
            if count:
                fact["source_episodes"] = updated
                con.execute(
                    "UPDATE trash SET row=? WHERE id=?",
                    (json.dumps(fact), row["id"]),
                )
    R.remove_episode_links(con, ids)
    return removed


def store_fact(
    con: sqlite3.Connection,
    entity: str,
    key: str,
    value: str,
    confidence: float = 0.8,
    importance: float | None = None,
    source_episodes: list[str] | None = None,
    vec: list[float] | None = None,
    namespace: str = "default",
) -> str:
    source_episodes = source_episodes or []
    entity = (entity or "").strip()
    key = normalize_fact_key(entity, key)
    value = clean_fact_value(entity, key, value)
    imp = salience.score(f"{entity} {key} {value}", "fact", importance)
    ts = time.time()
    row = con.execute(
        "SELECT id,confidence,source_episodes,value,status FROM facts WHERE entity=? AND key=? AND ns=? AND status='active'",
        (entity, key, namespace),
    ).fetchone()
    mid = _nid("fact")
    if row:  # merge/invalidate = cortical consolidation (per-namespace)
        old_src = json.loads(row["source_episodes"] or "[]")
        merged = sorted(set(old_src) | set(source_episodes))
        old_value = row["value"]
        old_status = row["status"] or "active"
        if old_value == value and old_status == "active":
            # same key + same value: reinforce in place, no new row
            conf = min(1.0, max(confidence, row["confidence"]) + 0.05)
            con.execute(
                "UPDATE facts SET confidence=?,importance=?,updated=?,source_episodes=? WHERE id=?",
                (conf, max(imp, 0.5), ts, json.dumps(merged), row["id"]),
            )
            _add_fact_sources(con, row["id"], source_episodes)
            if vec is not None:
                vec_insert(con, "vec_facts", row["id"], vec)
            con.commit()
            return row["id"]
        # same key + new value: invalidate old active fact, insert new active row
        _supersede_row(con, row["id"], mid)
        con.execute(
            "INSERT INTO facts_fts(id,entity,key,value) VALUES(?,?,?,?)",
            (mid, entity, key, value),
        )
    else:
        # A similar fact under another key may be a compatible scope or
        # condition, not a correction. Preserve it and let doctor/supersede
        # provide the review and explicit owner-verdict path.
        con.execute(
            "INSERT INTO facts_fts(id,entity,key,value) VALUES(?,?,?,?)",
            (mid, entity, key, value),
        )
    con.execute(
        "INSERT INTO facts(id,entity,key,value,confidence,importance,updated,source_episodes,ns,status,superseded_by) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
        (
            mid,
            entity,
            key,
            value,
            confidence,
            imp,
            ts,
            json.dumps(source_episodes),
            namespace,
            "active",
            None,
        ),
    )
    _add_fact_sources(con, mid, source_episodes)
    vec_insert(con, "vec_facts", mid, vec)
    con.commit()
    return mid


def store_procedure(
    con: sqlite3.Connection,
    trigger: str,
    steps: str,
    namespace: str = "default",
    vec: list[float] | None = None,
) -> str:
    trigger = (trigger or "").strip()[:120] or "procedure"
    steps = (steps or "").strip()[:800]
    row = con.execute(
        "SELECT id, uses FROM procedures WHERE trigger=? AND ns=?",
        (trigger, namespace),
    ).fetchone()
    merged = False
    if row is None and vec and has_vec(con):
        # semantic dedupe (T2.4): near-identical procedure under a different
        # trigger phrasing merges into the existing row instead of multiplying
        try:
            for ref_id, dist in vec_search(con, "vec_procedures", vec, limit=5):
                prow = con.execute(
                    "SELECT id, ns FROM procedures WHERE id=?", (ref_id,)
                ).fetchone()
                if prow is None or (prow["ns"] or "default") != namespace:
                    continue
                if 1.0 - dist >= PROC_MERGE_SIM:
                    row = prow
                    merged = True
                    break
        except Exception:
            pass
    if row:  # exact or semantic dedupe: update steps, reinforce uses
        con.execute(
            "UPDATE procedures SET steps=?, updated=?, uses=COALESCE(uses,1)+1 WHERE id=?",
            (steps, time.time(), row["id"]),
        )
        if vec is not None or merged:
            vec_insert(con, "vec_procedures", row["id"], vec)
        con.commit()
        return row["id"]
    mid = _nid("proc")
    con.execute(
        "INSERT INTO procedures(id,trigger,steps,updated,ns) VALUES(?,?,?,?,?)",
        (mid, trigger, steps, time.time(), namespace),
    )
    vec_insert(con, "vec_procedures", mid, vec)
    con.commit()
    return mid


def push_working(
    con: sqlite3.Connection,
    session_id: str,
    role: str,
    text: str,
    limit: int = 50,
    namespace: str = "default",
) -> None:
    con.execute(
        "INSERT INTO working(session_id,ts,role,text,ns) VALUES(?,?,?,?,?)",
        (session_id, time.time(), role, text, namespace),
    )
    con.execute(
        "DELETE FROM working WHERE session_id=? AND ns=? AND rowid NOT IN "
        "(SELECT rowid FROM working WHERE session_id=? AND ns=? ORDER BY ts DESC LIMIT ?)",
        (session_id, namespace, session_id, namespace, limit),
    )
    # bound working memory across sessions: drop trivia older than the TTL
    cutoff = time.time() - WORKING_TTL_DAYS * 86400
    con.execute("DELETE FROM working WHERE ts<?", (cutoff,))
    con.commit()


def prune_working(con: sqlite3.Connection, older_than_days: int = 7) -> int:
    cutoff = time.time() - older_than_days * 86400
    cur = con.execute("DELETE FROM working WHERE ts<?", (cutoff,))
    con.commit()
    return cur.rowcount
