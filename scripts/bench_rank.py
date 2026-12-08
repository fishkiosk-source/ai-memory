"""Ranking bench: does the ranker put the *right* row first?

The 11-case eval saturates (8 docs, recall@3 = 1.0), so it cannot see ordering
defects. This bench pads the corpus with short generic facts — the observed
failure mode — and grades top-1 separately from top-3.

    PYTHONPATH=src python3 scripts/bench_rank.py [hash|st]

Prints one line per  query and a summary; exit code 0 always (it is a
measurement, not a test).
"""

from __future__ import annotations

import os
import sys
import tempfile

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from ai_memory.sdk import Memory

# (kind, text, extra) — long, specific rows that a query should find.
ANSWERS = [
    (
        "fact",
        "all-MiniLM-L6-v2 384-dim vectors stored in sqlite-vec, hash fallback in CI",
        {"entity": "project", "key": "embedder"},
    ),
    (
        "fact",
        "0.45 vec + 0.30 fts + 0.15 importance + 0.05 recency + 0.05 access frequency",
        {"entity": "project", "key": "recall_weights"},
    ),
    (
        "fact",
        "daily 02:00 via the sqlite backup API, keep 5, prune also drops wal siblings",
        {"entity": "project", "key": "backup_policy"},
    ),
    (
        "fact",
        "fishkiosk-source over HTTPS with a fine-grained PAT in gh hosts.yml",
        {"entity": "user", "key": "github_account"},
    ),
    (
        "fact",
        "every 30 minutes, rules-only extraction, reprocess backfills old episodes",
        {"entity": "project", "key": "consolidate_cron"},
    ),
    (
        "fact",
        "superseded facts are evicted from vec_facts so recall cannot resurrect them",
        {"entity": "project", "key": "vec_eviction"},
    ),
    (
        "episode",
        "Built Track 4 provenance: fact_evidence rows link every fact to the episode it "
        "was extracted from",
        {},
    ),
    (
        "episode",
        "Fixed recall ordering: FTS5 without ORDER BY bm25 rewarded the oldest row, so "
        "new exact matches ranked 17/18",
        {},
    ),
    (
        "procedure",
        "logrotate -f then systemctl reload observer",
        {"key": "rotate observer logs"},
    ),
    (
        "procedure",
        "run onboard.sh, copy .env.example to .env, then uv sync",
        {"key": "onboard new contributor"},
    ),
]

# Short generic rows: high cosine with short queries, low information.
DISTRACTORS = [
    "user.name = Sam",
    "user.timezone = UTC",
    "user.shell = zsh",
    "user.editor = helix",
    "project.language = python",
    "project.version = 0.9.4",
    "project.database = sqlite",
    "user.coffee = black",
    "user.os = linux",
    "project.license = MIT",
    "user.locale = en_US",
    "project.test_runner = pytest",
    "user.git_provider = github",
    "project.embed_provider = st",
    "user.home = /home/llm",
    "project.queue = none",
    "user.python = 3.13",
    "project.api = fastmcp",
    "user.notifications = telegram",
    "project.storage = single-file",
]

# (query, substring that must be in the hit, kind)
CASES = [
    ("which embedder and how many dimensions?", "384-dim", "specific"),
    ("how are recall results scored?", "0.45 vec", "specific"),
    ("when do backups run and how many are kept?", "keep 5", "specific"),
    ("which github account does the user push with?", "fishkiosk-source", "hard"),
    ("how often does consolidation run?", "30 minutes", "specific"),
    ("why can superseded facts not appear in recall?", "evicted", "specific"),
    ("where does a fact record its source episode?", "fact_evidence", "specific"),
    ("why did older rows rank too high in search?", "bm25", "specific"),
    ("how do i rotate the observer logs?", "logrotate", "procedural"),
    ("steps to onboard a contributor", "onboard.sh", "procedural"),
    ("what timezone is the user in?", "utc", "generic"),
    ("what editor does the user use?", "helix", "generic"),
    ("how is the database stored?", "single-file", "generic"),
]


def build(provider: str) -> Memory:
    m = Memory(db_path=tempfile.mktemp(suffix=".db"), embed_provider=provider)
    for row in DISTRACTORS:
        lhs, val = row.split(" = ", 1)
        ent, key = lhs.split(".", 1)
        m.store(val, kind="fact", entity=ent, key=key, importance=0.5)
    for kind, text, extra in ANSWERS:
        if kind == "episode":
            m.store(text, importance=0.8)
        elif kind == "fact":
            m.store(text, kind="fact", importance=0.8, **extra)
        else:
            m.store(text, kind="procedure", importance=0.8, **extra)
    return m


def evaluate(m: Memory, k: int = 3) -> dict:
    """top-1 and recall@k over CASES, plus per-case rows for printing."""
    top1 = at3 = 0
    rr = 0.0
    rows = []
    for q, want, kind in CASES:
        hits = m.recall(q, k=k)
        where = next(
            (i for i, h in enumerate(hits) if want.lower() in h["text"].lower()), None
        )
        top1 += where == 0
        at3 += where is not None
        rr += 1.0 / (where + 1) if where is not None else 0.0
        rows.append(
            {
                "kind": kind,
                "q": q,
                "want": want,
                "where": where,
                "top": (hits[0]["text"][:60].replace("\n", " ") if hits else "<none>"),
            }
        )
    n = len(CASES)
    return {
        "top1": top1,
        "at3": at3,
        "mrr": round(rr / n, 3),
        "total": n,
        "rows": rows,
    }


def main(argv: list[str]) -> int:
    provider = argv[1] if len(argv) > 1 else os.environ.get("AI_MEMORY_EMBED", "hash")
    m = build(provider)
    r = evaluate(m)
    for row in r["rows"]:
        where = row["where"]
        mark = "ok " if where == 0 else ("3rd" if where else "MISS")
        print(
            f"{mark} [{row['kind']:10}] {row['q']!r:48} "
            f"want={row['want']!r:14} top={row['top']!r}"
        )
    n = r["total"]
    print(
        f"provider={provider} top1={r['top1']}/{n} recall@3={r['at3']}/{n} "
        f"mrr={r['mrr']:.3f}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
