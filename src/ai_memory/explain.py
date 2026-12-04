"""Bounded, namespace-aware traversal of a fact's typed evidence links."""

from __future__ import annotations

import sqlite3

MAX_EXPLAIN_LIMIT = 25
EPISODE_TEXT_LIMIT = 2000
FACT_VALUE_LIMIT = 1000


def _clip(
    value: str | None, limit: int, source_truncated: bool = False
) -> tuple[str | None, bool]:
    if value is None:
        return value, source_truncated
    return value[:limit], source_truncated or len(value) > limit


def explain_fact(
    con: sqlite3.Connection,
    ref_id: str,
    namespace: str = "default",
    limit: int = 5,
) -> dict | None:
    """Return a fact with linked episodes and adjacent fact versions.

    Trashed endpoints are omitted. Superseded facts remain explainable while
    their rows are retained; only soft-deleted rows are hidden. Each relation
    section is independently bounded by ``limit``.
    """
    if not isinstance(limit, int) or not 1 <= limit <= MAX_EXPLAIN_LIMIT:
        raise ValueError(f"limit must be between 1 and {MAX_EXPLAIN_LIMIT}")

    fact = con.execute(
        "SELECT id,entity,key,substr(value,1,?) AS value,"
        "length(value)>? AS value_truncated,confidence,importance,updated,ns,status,"
        "superseded_by FROM facts WHERE id=? AND ns=?",
        (FACT_VALUE_LIMIT + 1, FACT_VALUE_LIMIT, ref_id, namespace),
    ).fetchone()
    if fact is None:
        return None

    evidence_rows = con.execute(
        "SELECT e.episode_id,e.relation,e.context,e.asserted_by,e.created_at,"
        "p.ts AS episode_ts,p.actor AS episode_actor,p.harness AS episode_harness,"
        "substr(p.text,1,?) AS episode_text,length(p.text)>? AS episode_text_truncated "
        "FROM fact_evidence e JOIN episodes p ON p.id=e.episode_id "
        "WHERE e.fact_id=? AND e.ns=? AND COALESCE(p.ns,'default')=? "
        "ORDER BY e.created_at DESC,e.relation,e.episode_id LIMIT ?",
        (
            EPISODE_TEXT_LIMIT + 1,
            EPISODE_TEXT_LIMIT,
            ref_id,
            namespace,
            namespace,
            limit + 1,
        ),
    ).fetchall()
    evidence_truncated = len(evidence_rows) > limit
    evidence = []
    for row in evidence_rows[:limit]:
        episode_text, text_truncated = _clip(
            row["episode_text"],
            EPISODE_TEXT_LIMIT,
            bool(row["episode_text_truncated"]),
        )
        evidence.append(
            {
                "relation": row["relation"],
                "context": row["context"],
                "asserted_by": row["asserted_by"],
                "created_at": row["created_at"],
                "episode": {
                    "id": row["episode_id"],
                    "ts": row["episode_ts"],
                    "actor": row["episode_actor"],
                    "harness": row["episode_harness"],
                    "text": episode_text,
                    "text_truncated": text_truncated,
                },
            }
        )

    relation_rows = con.execute(
        "SELECT r.src_fact_id,r.dst_fact_id,r.relation,r.context,r.asserted_by,"
        "r.created_at,r.ns,f.id AS other_id,f.entity AS other_entity,"
        "f.key AS other_key,substr(f.value,1,?) AS other_value,"
        "length(f.value)>? AS other_value_truncated,"
        "f.confidence AS other_confidence,"
        "f.updated AS other_updated,f.status AS other_status "
        "FROM fact_relations r JOIN facts f ON f.id=CASE "
        "WHEN r.src_fact_id=? THEN r.dst_fact_id ELSE r.src_fact_id END "
        "WHERE (r.src_fact_id=? OR r.dst_fact_id=?) AND r.ns=? "
        "AND COALESCE(f.ns,'default')=? "
        "ORDER BY r.created_at DESC,r.relation,r.src_fact_id,r.dst_fact_id "
        "LIMIT ?",
        (
            FACT_VALUE_LIMIT + 1,
            FACT_VALUE_LIMIT,
            ref_id,
            ref_id,
            ref_id,
            namespace,
            namespace,
            limit + 1,
        ),
    ).fetchall()
    relations_truncated = len(relation_rows) > limit
    relations = []
    for row in relation_rows[:limit]:
        other_value, value_truncated = _clip(
            row["other_value"],
            FACT_VALUE_LIMIT,
            bool(row["other_value_truncated"]),
        )
        relations.append(
            {
                "relation": row["relation"],
                "direction": "outgoing" if row["src_fact_id"] == ref_id else "incoming",
                "context": row["context"],
                "asserted_by": row["asserted_by"],
                "created_at": row["created_at"],
                "other_fact": {
                    "id": row["other_id"],
                    "entity": row["other_entity"],
                    "key": row["other_key"],
                    "value": other_value,
                    "value_truncated": value_truncated,
                    "confidence": row["other_confidence"],
                    "updated": row["other_updated"],
                    "status": row["other_status"],
                },
            }
        )

    fact_value, fact_value_truncated = _clip(
        fact["value"], FACT_VALUE_LIMIT, bool(fact["value_truncated"])
    )

    return {
        "fact": {
            "id": fact["id"],
            "entity": fact["entity"],
            "key": fact["key"],
            "value": fact_value,
            "value_truncated": fact_value_truncated,
            "confidence": fact["confidence"],
            "importance": fact["importance"],
            "updated": fact["updated"],
            "namespace": fact["ns"] or "default",
            "status": fact["status"] or "active",
            "superseded_by": fact["superseded_by"],
        },
        "evidence": evidence,
        "fact_relations": relations,
        "truncated": {
            "evidence": evidence_truncated,
            "fact_relations": relations_truncated,
        },
        "limit_per_section": limit,
    }
