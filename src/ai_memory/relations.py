"""Typed, provenance-bearing links between fact versions and episodes."""

from __future__ import annotations

import json
import sqlite3
import time

EVIDENCE_RELATIONS = frozenset({"derived_from", "supports", "contradicts"})
FACT_RELATIONS = frozenset({"supersedes", "contradicts", "derived_from"})
ASSESSMENT_KINDS = frozenset({"evidence", "relation"})
_RELATIONS_BY_KIND = {"evidence": EVIDENCE_RELATIONS, "relation": FACT_RELATIONS}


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


def _check_probability(name: str, value: float | None) -> None:
    if value is not None and not (0.0 <= value <= 1.0):
        raise ValueError(f"{name} must be within [0, 1], got {value}")


def add_assessment(
    con: sqlite3.Connection,
    edge_kind: str,
    fact_id: str,
    other_id: str,
    relation: str,
    evaluator: str,
    verdict: str | None = None,
    confidence: float | None = None,
    weight: float | None = None,
    context: str = "",
) -> bool:
    """Record one evaluator's assessment of a fact<->episode/fact link.

    `confidence` is classification confidence (how sure the evaluator is
    the link verdict is right); `weight` is evidential weight
    (reliability/relevance/independence of the endpoint). They are kept
    separate on purpose. Assessments are keyed by evaluator+context, so
    competing evaluators coexist (disagreement preserved, never merged);
    the same evaluator re-assessing the same context replaces their row.
    Returns False when an endpoint is missing or namespaces differ,
    matching add_fact_evidence/add_fact_relation.
    """
    if edge_kind not in ASSESSMENT_KINDS:
        raise ValueError(f"invalid assessment edge_kind: {edge_kind}")
    allowed = _RELATIONS_BY_KIND[edge_kind]
    if relation not in allowed:
        raise ValueError(f"invalid {edge_kind} relation: {relation}")
    verdict = verdict or relation
    if verdict not in allowed | {"uncertain"}:
        raise ValueError(f"invalid {edge_kind} verdict: {verdict}")
    _check_probability("confidence", confidence)
    _check_probability("weight", weight)
    if edge_kind == "evidence":
        fact_ns = _namespace(con, "facts", fact_id)
        other_ns = _namespace(con, "episodes", other_id)
    else:
        fact_ns = _namespace(con, "facts", fact_id)
        other_ns = _namespace(con, "facts", other_id)
    if fact_ns is None or other_ns is None or fact_ns != other_ns:
        return False
    con.execute(
        "INSERT OR REPLACE INTO fact_assessments"
        "(edge_kind,fact_id,other_id,relation,evaluator,verdict,context,"
        "confidence,weight,created_at,ns) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
        (
            edge_kind,
            fact_id,
            other_id,
            relation,
            evaluator,
            verdict,
            context,
            confidence,
            weight,
            time.time(),
            fact_ns,
        ),
    )
    return True


def list_assessments(
    con: sqlite3.Connection,
    fact_id: str | None = None,
    other_id: str | None = None,
    relation: str | None = None,
    edge_kind: str | None = None,
    namespace: str | None = None,
    limit: int = 25,
) -> list[dict]:
    """List assessments, newest first, optionally scoped to one fact.

    With only `fact_id`, returns assessments where the fact is either
    endpoint: evidence assessments of the fact, outgoing relation
    assessments sourced at the fact, and incoming relation assessments
    targeting it. That is the disagreement-preserving view explain uses.
    """
    clauses: list[str] = []
    args: list = []
    if namespace is not None:
        clauses.append("ns=?")
        args.append(namespace)
    if edge_kind is not None:
        clauses.append("edge_kind=?")
        args.append(edge_kind)
    if relation is not None:
        clauses.append("relation=?")
        args.append(relation)
    if fact_id is not None and other_id is not None:
        clauses.append("fact_id=? AND other_id=?")
        args.extend([fact_id, other_id])
    elif fact_id is not None:
        clauses.append("(fact_id=? OR (edge_kind='relation' AND other_id=?))")
        args.extend([fact_id, fact_id])
    elif other_id is not None:
        clauses.append("other_id=?")
        args.append(other_id)
    q = "SELECT * FROM fact_assessments"
    if clauses:
        q += " WHERE " + " AND ".join(clauses)
    q += " ORDER BY created_at DESC, evaluator LIMIT ?"
    args.append(max(1, min(100, int(limit))))
    return [dict(r) for r in con.execute(q, tuple(args)).fetchall()]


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
        removed += con.execute(
            f"DELETE FROM fact_assessments "
            f"WHERE edge_kind='evidence' AND other_id IN ({qs})",
            tuple(batch),
        ).rowcount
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
        removed += con.execute(
            f"DELETE FROM fact_assessments WHERE fact_id IN ({qs}) "
            f"OR (edge_kind='relation' AND other_id IN ({qs}))",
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
