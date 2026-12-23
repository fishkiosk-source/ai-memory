"""Prod-shaped ranking bench: does recall answer real questions on the
live corpus, without burning top-k slots on duplicate sentences?

`bench_rank.py` grades clean synthetic facts; prod failures are long
facts, duplicated content (fact + source episode), and wrap fragments.
This bench copies the live DB (sqlite backup API, read-only source),
runs labeled queries Sam actually asks, and grades top-1 / recall@3 /
MRR plus the cross-store near-duplicate pair rate in top-5. It is the
gate for ranking changes (see docs/upgrade-plan.md Step 4), not a test:
exit code 0 always, numbers are the output.

    uv run python scripts/bench_prod.py [db_path] [provider]

Defaults: db = $AI_MEMORY_DB or memory.db; provider = $AI_MEMORY_EMBED
or "st" (the prod vec index is ST — hash vectors are incomparable and
would silently grade FTS-only behavior, like system python3 without
sentence_transformers does).
"""

from __future__ import annotations

import os
import re
import sqlite3
import sys
import tempfile

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from ai_memory.sdk import Memory

# (query, substring that must appear in a hit, kind)
CASES = [
    ("docs vault location", "/home/llm/docs", "exact"),
    ("where is the docs vault", "/home/llm/docs", "paraphrase"),
    ("mcp reload script", "mcp-reload.sh", "exact"),
    (
        "how do i reload the mcp server after editing ai-memory code",
        "mcp-reload.sh",
        "paraphrase",
    ),
    ("release ai-memory bump version order", "pyproject.toml", "procedural"),
    ("ai-memory version latest", "v0.9", "exact"),
    ("temporal clock humanize stale", "humanize", "exact"),
    ("recall scoring weights bm25", "422fc62", "exact"),
    (
        "how does Sam feel about long planning documents",
        "measure the failure mode",
        "fuzzy",
    ),
    ("what is user's name", "sam", "exact"),
    ("harness2 watchdog fixed tg-relay", "watchdog", "fuzzy"),
    ("when do ai-memory backups run daily", "02:00", "fuzzy"),
]

# Held-out queries with NO answer in the corpus (T4.6 calibration):
# recall always returns k hits, so the question is whether score /
# vec_sim / lex separate "known" from "confident noise".
# Expanded 5 -> 16 on 2026-12-23 (v0.9.9 key-hygiene session): the extra
# 11 include Sam-mention hard cases. Gated sweep at min_combined=0.50 on
# prod that day: novel 0/16 fires (max top combined 0.342), ambient
# casual prompts 0/10 (max 0.350), known bench 10/12 fires (min firing
# 0.503) — the 0.50 gate sits in a wide empty band, deliberately unmoved.
NOVEL_CASES = [
    "what is Sam's favorite cryptocurrency wallet seed phrase",
    "quantum chromodynamics lattice gauge coupling constant measured value",
    "hotel booking confirmation code for the Berlin trip in March",
    "turbo encabulator specifications and flux capacitor calibration torque",
    "how many exoplanets orbit Kepler-186f precisely",
    "Sam's blood pressure medication dosage instructions",
    "where did Sam leave his car keys today",
    "how do I bake sourdough bread at high altitude",
    "best fertilizer for tomato plants in clay soil",
    "symphony orchestra tuning oboe reed maintenance tips",
    "penalty kick technique for left footed strikers",
    "mortgage amortization schedule interest calculation formula",
    "toddler toilet training readiness signs at eighteen months",
    "Sam's opinion on quantum gravity string theory debates",
    "legal tender clause in commercial lease agreements",
    "how many moons does Neptune have and their names",
]

DUP_SIM = 0.5  # same threshold as recall cross-store dedupe


def _trigrams(text: str) -> set[str]:
    s = re.sub(r"\s+", " ", (text or "").lower())
    return {s[i : i + 3] for i in range(len(s) - 2)}


def _dup_pairs(hits: list[dict]) -> int:
    n = 0
    for i in range(len(hits)):
        gi = _trigrams(hits[i]["text"])
        for j in range(i + 1, len(hits)):
            if hits[i]["store"] == hits[j]["store"]:
                continue
            gj = _trigrams(hits[j]["text"])
            union = len(gi | gj)
            if union and len(gi & gj) / union >= DUP_SIM:
                n += 1
    return n


def _copy_db(src: str, dst: str) -> None:
    source = sqlite3.connect(f"file:{src}?mode=ro", uri=True)
    try:
        dest = sqlite3.connect(dst)
        try:
            source.backup(dest)
        finally:
            dest.close()
    finally:
        source.close()


def evaluate(m: Memory) -> dict:
    top1 = at3 = dups = 0
    rr = 0.0
    rows = []
    for q, want, kind in CASES:
        hits = m.recall(q, k=3)
        where = next(
            (i for i, h in enumerate(hits) if want.lower() in h["text"].lower()),
            None,
        )
        top1 += where == 0
        at3 += where is not None
        rr += 1.0 / (where + 1) if where is not None else 0.0
        dups += _dup_pairs(m.recall(q, k=5))
        rows.append(
            {
                "kind": kind,
                "q": q,
                "want": want,
                "where": where,
                "top": (hits[0]["text"][:60].replace("\n", " ") if hits else "<none>"),
                "top_score": hits[0]["score"] if hits else 0.0,
            }
        )
    n = len(CASES)
    mean_top = round(sum(r["top_score"] for r in rows) / n, 3) if n else 0.0
    return {
        "top1": top1,
        "at3": at3,
        "mrr": round(rr / n, 3),
        "dup_pairs_top5": dups,
        "top1_score_mean": mean_top,
        "total": n,
        "rows": rows,
    }


def evaluate_novel(m: Memory) -> dict:
    rows = []
    for q in NOVEL_CASES:
        hits = m.recall(q, k=1)
        if hits:
            h = hits[0]
            rows.append(
                {
                    "q": q,
                    "score": h["score"],
                    "vec_sim": h["meta"].get("vec_sim", 0.0),
                    "lex": h["meta"].get("lex", 0.0),
                    "top": h["text"][:45].replace("\n", " "),
                }
            )
        else:
            rows.append({"q": q, "score": 0.0, "vec_sim": 0.0, "lex": 0.0, "top": "<none>"})
    mean_top = round(sum(r["score"] for r in rows) / len(rows), 3) if rows else 0.0
    return {"top1_score_mean": mean_top, "rows": rows}


def main(argv: list[str]) -> int:
    db_path = argv[1] if len(argv) > 1 else os.environ.get("AI_MEMORY_DB", "memory.db")
    provider = (
        argv[2] if len(argv) > 2 else os.environ.get("AI_MEMORY_EMBED", "st")
    )
    tmp = tempfile.mktemp(suffix=".db")
    _copy_db(db_path, tmp)
    m = Memory(db_path=tmp, embed_provider=provider)
    if m.embedder is None:
        print(
            f"WARNING: embedder failed to load ({m.embed_error}); grading "
            "text-only behavior, not the prod ST index. Run via `uv run`."
        )
    r = evaluate(m)
    for row in r["rows"]:
        where = row["where"]
        mark = "ok " if where == 0 else ("3rd" if where else "MISS")
        print(
            f"{mark} [{row['kind']:10}] {row['q']!r:52} "
            f"want={row['want']!r:16} top={row['top']!r}"
        )
    n = r["total"]
    print(
        f"provider={provider} top1={r['top1']}/{n} recall@3={r['at3']}/{n} "
        f"mrr={r['mrr']:.3f} dup_pairs_top5={r['dup_pairs_top5']} "
        f"known_top1_score_mean={r['top1_score_mean']}"
    )
    novel = evaluate_novel(m)
    for row in novel["rows"]:
        print(
            f"NOVEL score={row['score']:.3f} vec_sim={row['vec_sim']:.3f} "
            f"lex={row['lex']:.3f} q={row['q']!r} top={row['top']!r}"
        )
    print(f"novel_top1_score_mean={novel['top1_score_mean']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
