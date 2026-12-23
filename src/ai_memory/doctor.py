"""Read-only diagnostics: fact audit, dead-slot report (T1.1, see docs/plan.md).

Never mutates. Reuses the SDK embedder so thresholds are comparable across
runners: same FactSet must audit identically under hash vs ST.
"""

from __future__ import annotations

import json
import sqlite3

from .embeddings import cosine
from .store import clean_fact_value, normalize_fact_key


LONG_VALUE_CHARS = 800  # beyond this a fact is a multi-topic bundle: the ST
# embedder chunk-pools it (no truncation since CHUNK_CHARS), but a split fact
# would embed sharper per topic — review signal, not a defect
SUSPECT_KEY_MAX = 40  # key length above which it is likely a truncated slug
SUSPECT_KEY_UNDERSCORES = 4  # underscore runs this high usually mean a sentence slug


def _is_active(status: str | None) -> bool:
    return (status or "active") == "active"


def _dead_slot(status: str | None) -> bool:
    """Index entry is dead when its base row is gone OR not active."""
    return status is None or not _is_active(status)


def fact_audit(
    con: sqlite3.Connection,
    embed_fn=None,
    namespace: str | None = None,
    sim_threshold: float = 0.85,
) -> dict:
    """Audit facts. Returns conflicts, dead slots, summary counts.

    conflicts: candidate pairs of active facts, same entity+ns, semantic sim >=
    sim_threshold, different key. Similarity is a review signal, not proof of a
    contradiction. Same-key actives should not exist (the write path enforces
    one per key) and get reported as `same_key_dupes` if they do.
    """
    active: list[dict] = []
    superseded_rows: list[dict] = []
    for r in con.execute(
        "SELECT id,entity,key,value,ns,status,updated FROM facts ORDER BY entity,ns"
    ).fetchall():
        ns = r["ns"] or "default"
        if namespace is not None and ns != namespace:
            continue
        rec = {
            "id": r["id"],
            "entity": r["entity"],
            "key": r["key"],
            "value": r["value"],
            "ns": ns,
            "updated": r["updated"],
        }
        if _is_active(r["status"]):
            active.append(rec)
        else:
            superseded_rows.append(rec)

    # Write-format hygiene (read-only): rows stored as a rendered fact line
    # ("entity.key = statement" as the value, or key="entity.key"). The write
    # path normalizes new stores and recall cleans at read time; this report
    # is how legacy rows get found for an owner-verdict cleanup.
    prefixed_values = [
        rec["id"]
        for rec in active
        if clean_fact_value(rec["entity"], rec["key"], rec["value"]) != rec["value"]
    ]
    prefixed_keys = [
        rec["id"]
        for rec in active
        if normalize_fact_key(rec["entity"], rec["key"]) != rec["key"]
    ]
    # Hygiene flags (read-only): very long values are usually journal
    # entries stored as facts; slug-like keys are
    # truncated-sentence accidents from extraction, not chosen keys.
    long_values = sorted(
        (
            {
                "id": rec["id"],
                "entity": rec["entity"],
                "key": rec["key"],
                "chars": len(rec["value"] or ""),
            }
            for rec in active
            if len(rec["value"] or "") > LONG_VALUE_CHARS
        ),
        key=lambda v: -v["chars"],
    )
    suspect_keys = [
        {"id": rec["id"], "entity": rec["entity"], "key": rec["key"]}
        for rec in active
        if len(rec["key"] or "") > SUSPECT_KEY_MAX
        or (rec["key"] or "").count("_") >= SUSPECT_KEY_UNDERSCORES
    ]

    # embed once, pairwise-compare (prod is ~51 facts, brute force fine)
    if embed_fn is not None:
        for rec in active:
            try:
                rec["_vec"] = embed_fn(f"{rec['entity']} {rec['key']} {rec['value']}")
            except Exception:
                rec["_vec"] = None

    conflicts: list[dict] = []
    same_key_dupes: list[dict] = []
    for i, a in enumerate(active):
        for b in active[i + 1 :]:
            if a["ns"] != b["ns"] or a["entity"] != b["entity"]:
                continue
            if a["key"] == b["key"]:
                same_key_dupes.append(
                    {"a": _clean(a), "b": _clean(b), "reason": "two active same key"}
                )
                continue
            sim = None
            if a.get("_vec") and b.get("_vec"):
                sim = cosine(a["_vec"], b["_vec"])
            if sim is not None and sim >= sim_threshold:
                conflicts.append(
                    {
                        "a": _clean(a),
                        "b": _clean(b),
                        "sim": round(sim, 4),
                    }
                )

    # dead slots: non-active (or missing) fact rows still holding index entries
    fact_status = {
        r["id"]: r["status"]
        for r in con.execute("SELECT id,status FROM facts").fetchall()
    }
    dead_fts = [
        r["id"]
        for r in con.execute("SELECT id FROM facts_fts").fetchall()
        if _dead_slot(fact_status.get(r["id"]))
    ]
    dead_vec: list[str] = []
    missing_vec: list[str] = []
    try:
        from .db import has_vec

        if has_vec(con):
            for r in con.execute("SELECT id FROM vec_facts").fetchall():
                if _dead_slot(fact_status.get(r["id"])):
                    dead_vec.append(r["id"])
            vec_ids = {
                r["id"] for r in con.execute("SELECT id FROM vec_facts").fetchall()
            }
            # only active rows: backfill_vecs deliberately skips superseded
            # facts (T1.3), so counting them would be a permanent false alarm
            missing_vec = [
                r["id"]
                for r in con.execute("SELECT id,status FROM facts").fetchall()
                if r["id"] not in vec_ids and _is_active(r["status"])
            ]
    except Exception:
        pass

    return {
        "namespace": namespace or "all",
        "active_facts": len(active),
        "superseded": len(superseded_rows),
        "conflicts": conflicts,
        "same_key_dupes": same_key_dupes,
        "prefixed_values": prefixed_values,
        "prefixed_keys": prefixed_keys,
        "long_values": long_values,
        "suspect_keys": suspect_keys,
        "dead_fts_slots": dead_fts,
        "dead_vec_slots": dead_vec,
        "missing_vec_rows": missing_vec,
        "sim_threshold": sim_threshold,
    }


def _clean(rec: dict) -> dict:
    return {k: v for k, v in rec.items() if k != "_vec"}


def audit_report(a: dict) -> str:
    """Human-readable summary of a fact_audit dict."""
    lines = [
        f"facts audit [{a['namespace']}]: active={a['active_facts']} "
        f"superseded={a['superseded']} conflicts={len(a['conflicts'])} "
        f"same_key_dupes={len(a['same_key_dupes'])} "
        f"dead_fts={len(a['dead_fts_slots'])} dead_vec={len(a['dead_vec_slots'])}"
    ]
    for c in a["conflicts"]:
        lines.append(
            f"  conflict sim={c['sim']}\n"
            f"    A {c['a']['entity']}.{c['a']['key']} = {c['a']['value'][:120]}\n"
            f"    B {c['b']['entity']}.{c['b']['key']} = {c['b']['value'][:120]}"
        )
    for d in a["same_key_dupes"]:
        lines.append(f"  same-key: {d['a']['entity']}.{d['a']['key']} ({d['reason']})")
    for slot, ids in (
        ("dead_fts", a["dead_fts_slots"]),
        ("dead_vec", a["dead_vec_slots"]),
    ):
        if ids:
            lines.append(
                f"  {slot}: {', '.join(ids[:10])}{', …' if len(ids) > 10 else ''}"
            )
    if a["missing_vec_rows"]:
        lines.append(
            f"  missing vec rows: {len(a['missing_vec_rows'])} — run backfill-vecs"
        )
    long_values = a.get("long_values", [])
    if long_values:
        shown = ", ".join(f"{v['id']}({v['chars']})" for v in long_values[:10])
        lines.append(
            f"  long_values: {len(long_values)} >{LONG_VALUE_CHARS} chars "
            f"(chunk-pooled; consider splitting): {shown}"
            f"{', …' if len(long_values) > 10 else ''}"
        )
    suspect_keys = a.get("suspect_keys", [])
    if suspect_keys:
        shown = ", ".join(f"{v['id']}[{v['key']}]" for v in suspect_keys[:10])
        lines.append(
            f"  suspect_keys: {len(suspect_keys)} slug-like keys: {shown}"
            f"{', …' if len(suspect_keys) > 10 else ''}"
        )
    for label, ids in (
        ("prefixed_values", a.get("prefixed_values", [])),
        ("prefixed_keys", a.get("prefixed_keys", [])),
    ):
        if ids:
            lines.append(
                f"  {label}: {len(ids)} {', '.join(ids[:10])}"
                f"{', …' if len(ids) > 10 else ''}"
                " — value/key repeats the entity prefix (see store normalization)"
            )
    return "\n".join(lines)


def evidence_audit(con: sqlite3.Connection, namespace: str | None = None) -> dict:
    """Audit current fact -> source-episode references without mutating data.

    ``source_episodes`` records provenance only; it does not assert that an
    episode supports or contradicts a fact. Soft-deleted episodes in ``trash``
    are reported separately so the restore window is not mistaken for data loss.
    """
    facts = con.execute(
        "SELECT id, ns, source_episodes FROM facts ORDER BY id"
    ).fetchall()
    episodes = {
        r["id"]: (r["ns"] or "default")
        for r in con.execute("SELECT id, ns FROM episodes").fetchall()
    }
    fact_namespaces = {
        r["id"]: (r["ns"] or "default")
        for r in con.execute("SELECT id, ns FROM facts").fetchall()
    }
    trashed_episodes: dict[str, str] = {}
    trashed_facts: dict[str, str] = {}
    has_trash = con.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='trash'"
    ).fetchone()
    if has_trash:
        for row in con.execute("SELECT id, tbl, row FROM trash"):
            try:
                trashed_row = json.loads(row["row"] or "{}")
                if not isinstance(trashed_row, dict):
                    continue
                if row["tbl"] == "episodes":
                    trashed_episodes[row["id"]] = trashed_row.get("ns") or "default"
                elif row["tbl"] == "facts":
                    trashed_facts[row["id"]] = trashed_row.get("ns") or "default"
            except (AttributeError, TypeError, ValueError):
                # The ID still exists in trash even if its payload is malformed.
                if row["tbl"] == "episodes":
                    trashed_episodes[row["id"]] = "default"
                elif row["tbl"] == "facts":
                    trashed_facts[row["id"]] = "default"

    selected = [
        row
        for row in facts
        if namespace is None or (row["ns"] or "default") == namespace
    ]
    facts_with_sources = 0
    facts_without_sources = 0
    source_links = 0
    active_episode_refs = 0
    trashed_episode_refs = 0
    missing_episode_refs = 0
    cross_namespace_episode_refs = 0
    malformed_source_lists = 0

    for row in selected:
        try:
            refs = json.loads(row["source_episodes"] or "[]")
        except (TypeError, ValueError):
            malformed_source_lists += 1
            continue
        if not isinstance(refs, list):
            malformed_source_lists += 1
            continue
        valid_refs = [ref for ref in refs if isinstance(ref, str) and ref]
        well_formed = len(valid_refs) == len(refs) and len(set(valid_refs)) == len(
            valid_refs
        )
        if not well_formed:
            malformed_source_lists += 1
        refs = list(dict.fromkeys(valid_refs))
        if refs:
            facts_with_sources += 1
        elif well_formed:
            facts_without_sources += 1
        source_links += len(refs)
        fact_ns = row["ns"] or "default"
        for ref in refs:
            if ref in episodes:
                active_episode_refs += 1
                if episodes[ref] != fact_ns:
                    cross_namespace_episode_refs += 1
            elif ref in trashed_episodes:
                trashed_episode_refs += 1
                if trashed_episodes[ref] != fact_ns:
                    cross_namespace_episode_refs += 1
            else:
                missing_episode_refs += 1

    typed_evidence_edges = 0
    typed_fact_relations = 0
    missing_typed_endpoints = 0
    trashed_typed_edges = 0
    cross_namespace_typed_edges = 0
    for edge in con.execute("SELECT fact_id, episode_id, ns FROM fact_evidence"):
        # Namespace is stored on the edge so orphan links remain attributable.
        if namespace is not None and edge["ns"] != namespace:
            continue
        typed_evidence_edges += 1
        fact_ns = fact_namespaces.get(edge["fact_id"])
        fact_is_trashed = fact_ns is None and edge["fact_id"] in trashed_facts
        if fact_is_trashed:
            fact_ns = trashed_facts[edge["fact_id"]]
        episode_ns = episodes.get(edge["episode_id"])
        episode_is_trashed = (
            episode_ns is None and edge["episode_id"] in trashed_episodes
        )
        if episode_is_trashed:
            episode_ns = trashed_episodes[edge["episode_id"]]
        if fact_ns is None or episode_ns is None:
            missing_typed_endpoints += 1
        else:
            if fact_ns != episode_ns or edge["ns"] != fact_ns:
                cross_namespace_typed_edges += 1
            if fact_is_trashed or episode_is_trashed:
                trashed_typed_edges += 1

    for edge in con.execute("SELECT src_fact_id, dst_fact_id, ns FROM fact_relations"):
        if namespace is not None and edge["ns"] != namespace:
            continue
        typed_fact_relations += 1
        src_ns = fact_namespaces.get(edge["src_fact_id"])
        src_is_trashed = src_ns is None and edge["src_fact_id"] in trashed_facts
        if src_is_trashed:
            src_ns = trashed_facts[edge["src_fact_id"]]
        dst_ns = fact_namespaces.get(edge["dst_fact_id"])
        dst_is_trashed = dst_ns is None and edge["dst_fact_id"] in trashed_facts
        if dst_is_trashed:
            dst_ns = trashed_facts[edge["dst_fact_id"]]
        if src_ns is None or dst_ns is None:
            missing_typed_endpoints += 1
        else:
            if src_ns != dst_ns or edge["ns"] != src_ns:
                cross_namespace_typed_edges += 1
            if src_is_trashed or dst_is_trashed:
                trashed_typed_edges += 1

    # T4.5 assessments: count scoped rows and flag orphans whose endpoint
    # exists neither live nor in trash (purge cleanup should prevent
    # these; doctor reports rather than repairs).
    assessments = 0
    orphan_assessments = 0
    for a in con.execute(
        "SELECT edge_kind, fact_id, other_id, ns FROM fact_assessments"
    ):
        if namespace is not None and (a["ns"] or "default") != namespace:
            continue
        assessments += 1
        fact_alive = a["fact_id"] in fact_namespaces or a["fact_id"] in trashed_facts
        if a["edge_kind"] == "evidence":
            other_alive = (
                a["other_id"] in episodes or a["other_id"] in trashed_episodes
            )
        else:
            other_alive = (
                a["other_id"] in fact_namespaces or a["other_id"] in trashed_facts
            )
        if not (fact_alive and other_alive):
            orphan_assessments += 1

    return {
        "namespace": namespace or "all",
        "facts": len(selected),
        "facts_with_sources": facts_with_sources,
        "facts_without_sources": facts_without_sources,
        "source_links": source_links,
        "active_episode_refs": active_episode_refs,
        "trashed_episode_refs": trashed_episode_refs,
        "missing_episode_refs": missing_episode_refs,
        "cross_namespace_episode_refs": cross_namespace_episode_refs,
        "malformed_source_lists": malformed_source_lists,
        "typed_evidence_edges": typed_evidence_edges,
        "typed_fact_relations": typed_fact_relations,
        "missing_typed_endpoints": missing_typed_endpoints,
        "trashed_typed_edges": trashed_typed_edges,
        "cross_namespace_typed_edges": cross_namespace_typed_edges,
        "assessments": assessments,
        "orphan_assessments": orphan_assessments,
    }


def evidence_audit_report(a: dict) -> str:
    """Human-readable summary for ``evidence_audit``."""
    return (
        f"evidence audit [{a['namespace']}]: facts={a['facts']} "
        f"with_sources={a['facts_with_sources']} "
        f"without_sources={a['facts_without_sources']} links={a['source_links']} "
        f"active_refs={a['active_episode_refs']} "
        f"trashed_refs={a['trashed_episode_refs']} "
        f"missing_refs={a['missing_episode_refs']} "
        f"cross_namespace_refs={a['cross_namespace_episode_refs']} "
        f"malformed_lists={a['malformed_source_lists']} "
        f"typed_evidence={a['typed_evidence_edges']} "
        f"fact_relations={a['typed_fact_relations']} "
        f"missing_edge_endpoints={a['missing_typed_endpoints']} "
        f"trashed_edges={a['trashed_typed_edges']} "
        f"cross_namespace_edges={a['cross_namespace_typed_edges']} "
        f"assessments={a.get('assessments', 0)} "
        f"orphan_assessments={a.get('orphan_assessments', 0)}"
    )
