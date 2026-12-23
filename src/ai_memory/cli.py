"""`ai-memory` CLI: export / import / backup / stats."""

from __future__ import annotations
import argparse
import json
import os

from .config import Config
from .db import connect
from .sdk import Memory


def _parse_time(s: str | None) -> float | None:
    """Epoch float or YYYY-MM-DD, else None."""
    if s is None or s == "":
        return None
    try:
        return float(s)
    except (TypeError, ValueError):
        pass
    try:
        from datetime import datetime

        return datetime.strptime(s, "%Y-%m-%d").timestamp()
    except (TypeError, ValueError):
        raise SystemExit(f"bad time {s!r}: use epoch or YYYY-MM-DD")


def main(argv: list[str] | None = None) -> int:
    cfg = Config()
    ap = argparse.ArgumentParser(description="AI memory portable CLI")
    ap.add_argument("--db", default=os.environ.get("AI_MEMORY_DB", cfg.db_path))
    ap.add_argument("--embed", default=os.environ.get("AI_MEMORY_EMBED", "hash"))
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("export", help="dump memory to JSONL")
    p.add_argument("-o", "--out", required=True)

    p = sub.add_parser("import", help="load JSONL export (vectors recomputed)")
    p.add_argument("-i", "--inp", required=True)

    p = sub.add_parser("backup", help="timestamped copy of memory.db")
    p.add_argument("--dest", default=None)
    p.add_argument(
        "--keep", type=int, default=None, help="retain newest N .bak files, prune rest"
    )

    p = sub.add_parser("restore", help="restore trashed rows by id or text")
    p.add_argument("--ref-id", default=None)
    p.add_argument("--query", default=None)

    sub.add_parser("maintenance", help="integrity check, orphan cleanup, VACUUM")

    p = sub.add_parser("recall", help="hybrid recall, one hit per line")
    p.add_argument("query")
    p.add_argument("-k", type=int, default=5)
    p.add_argument("--namespace", default=None)
    p.add_argument(
        "--since",
        default=None,
        help="epoch or YYYY-MM-DD: only rows at/after this time",
    )
    p.add_argument(
        "--until",
        default=None,
        help="epoch or YYYY-MM-DD: only rows at/before this time",
    )
    p.add_argument(
        "--min-vec-sim",
        type=float,
        default=None,
        help="relevance gate: keep hits with vec_sim >= this OR lex >= --min-lex",
    )
    p.add_argument(
        "--min-lex",
        type=float,
        default=None,
        help="relevance gate: keep hits with lex >= this OR vec_sim >= --min-vec-sim",
    )
    p.add_argument(
        "--min-combined",
        type=float,
        default=None,
        help="relevance gate: also require 0.6*vec_sim + 0.4*lex >= this",
    )

    p = sub.add_parser("forget", help="soft-delete rows matching id or text")
    p.add_argument("--ref-id", default=None)
    p.add_argument("--query", default=None)

    p = sub.add_parser("store", help="store an episode/fact/procedure, prints id")
    p.add_argument("text")
    p.add_argument("--kind", default="episode")
    p.add_argument("--entity", default="user")
    p.add_argument("--key", default="note")
    p.add_argument("--namespace", default=None)

    p = sub.add_parser("consolidate", help="distill unprocessed episodes")
    p.add_argument("--limit", type=int, default=50)
    p.add_argument(
        "--reprocess", action="store_true", help="re-extract already-processed episodes"
    )

    p = sub.add_parser("recent", help="last N working-memory notes")
    p.add_argument("-n", "--limit", type=int, default=5)
    p.add_argument("--namespace", default=None)

    p = sub.add_parser("temporal", help="now + today summary + activity")
    p.add_argument("--hours", type=int, default=24)

    sub.add_parser("stats", help="print counts")

    p = sub.add_parser(
        "explain", help="show a fact and its linked evidence/version history"
    )
    p.add_argument("ref_id")
    p.add_argument(
        "--limit",
        type=int,
        choices=range(1, 26),
        default=5,
        help="per-section cap (1-25)",
    )
    p.add_argument("--namespace", default=None)

    p = sub.add_parser("doctor", help="read-only diagnostics")
    sub_doc = p.add_subparsers(dest="doctor_cmd", required=True)
    p_doc = sub_doc.add_parser(
        "facts", help="fact conflicts, dead slots, vec completeness"
    )
    p_doc.add_argument("--namespace", default=None)
    p_doc.add_argument("--sim", type=float, default=0.85)
    p_evidence = sub_doc.add_parser(
        "evidence", help="fact source-episode provenance integrity"
    )
    p_evidence.add_argument("--namespace", default=None)

    p = sub.add_parser("supersede", help="mark old fact superseded by new fact id")
    p.add_argument("--old", required=True)
    p.add_argument("--new", required=True)

    p = sub.add_parser(
        "assess", help="record one evaluator's assessment of a typed link"
    )
    p.add_argument("--kind", dest="edge_kind", required=True, choices=["evidence", "relation"])
    p.add_argument("--fact", required=True, help="fact id (evidence: the fact; relation: src fact)")
    p.add_argument("--other", required=True, help="episode id (evidence) or dst fact id (relation)")
    p.add_argument("--relation", required=True)
    p.add_argument("--evaluator", required=True)
    p.add_argument("--verdict", default=None)
    p.add_argument("--confidence", type=float, default=None)
    p.add_argument("--weight", type=float, default=None)
    p.add_argument("--context", default="")

    p = sub.add_parser("list-assessments", help="list link assessments as JSON")
    p.add_argument("--fact", default=None)
    p.add_argument("--other", default=None)
    p.add_argument("--relation", default=None)
    p.add_argument("--kind", dest="edge_kind", default=None, choices=["evidence", "relation"])
    p.add_argument("--namespace", default=None)
    p.add_argument("-n", "--limit", type=int, default=25)

    sub.add_parser("backfill-vecs", help="recompute missing vec rows")
    sub.add_parser("reembed-long-vecs", help="recompute truncated long-row vectors")

    args = ap.parse_args(argv)
    m = Memory(db_path=args.db, embed_provider=args.embed)
    if args.cmd == "export":
        print(m.export(args.out))
    elif args.cmd == "import":
        print(m.import_(args.inp))
    elif args.cmd == "backup":
        print(m.backup(args.dest, keep=args.keep))
    elif args.cmd == "restore":
        print(m.restore(ref_id=args.ref_id, query=args.query))
    elif args.cmd == "maintenance":
        print(m.maintenance())
    elif args.cmd == "recall":
        for h in m.recall(
            args.query,
            k=args.k,
            namespace=args.namespace,
            since=_parse_time(args.since),
            until=_parse_time(args.until),
            min_vec_sim=args.min_vec_sim,
            min_lex=args.min_lex,
            min_combined=args.min_combined,
        ):
            print(f"{h['score']:.3f} [{h['store']}] {h['text']}")
    elif args.cmd == "forget":
        print(m.forget(ref_id=args.ref_id, query=args.query))
    elif args.cmd == "store":
        print(
            m.store(
                args.text,
                kind=args.kind,
                entity=args.entity,
                key=args.key,
                harness="cli",
                namespace=args.namespace,
            )
        )
    elif args.cmd == "consolidate":
        print(m.consolidate(limit=args.limit, reprocess=args.reprocess))
    elif args.cmd == "recent":
        for r in m.recent(limit=args.limit, namespace=args.namespace):
            print(f"{r['ts']:.0f} [{r['session_id']}] {r['text']}")
    elif args.cmd == "temporal":
        print(m.temporal(hours=args.hours))
    elif args.cmd == "stats":
        print(m.stats())
    elif args.cmd == "explain":
        result = m.explain_fact(args.ref_id, limit=args.limit, namespace=args.namespace)
        if result is None:
            raise SystemExit(
                f"fact {args.ref_id!r} not found in the selected namespace"
            )
        print(json.dumps(result, ensure_ascii=False, indent=2))
    elif args.cmd == "doctor" and args.doctor_cmd == "facts":
        from .doctor import audit_report

        print(
            audit_report(
                m.doctor_facts(namespace=args.namespace, sim_threshold=args.sim)
            )
        )
    elif args.cmd == "doctor" and args.doctor_cmd == "evidence":
        from .doctor import evidence_audit_report

        print(evidence_audit_report(m.doctor_evidence(namespace=args.namespace)))
    elif args.cmd == "supersede":
        print(m.supersede_fact(args.old, args.new))
    elif args.cmd == "assess":
        print(
            m.assess(
                args.edge_kind,
                args.fact,
                args.other,
                args.relation,
                args.evaluator,
                verdict=args.verdict,
                confidence=args.confidence,
                weight=args.weight,
                context=args.context,
            )
        )
    elif args.cmd == "list-assessments":
        print(
            json.dumps(
                m.list_assessments(
                    fact_id=args.fact,
                    other_id=args.other,
                    relation=args.relation,
                    edge_kind=args.edge_kind,
                    namespace=args.namespace,
                    limit=args.limit,
                ),
                ensure_ascii=False,
                indent=2,
            )
        )
    elif args.cmd == "backfill-vecs":
        print(m.backfill_vecs())
    elif args.cmd == "reembed-long-vecs":
        print(m.reembed_long_vecs())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
