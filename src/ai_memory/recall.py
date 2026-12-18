"""Read path: hybrid FTS + sqlite-vec, recency*importance rerank.

Final per architecture.md (v0.9):
  score = 0.45*vec_sim + 0.3*lex + 0.15*importance + 0.05*recency + 0.05*freq
  vec_sim = 1 - cosine_distance (sqlite-vec), clipped to [0,1]
  lex = bm25 magnitude saturation, m/(m+BM25_SAT) where m=-bm25(); 0 when no
        FTS hit. Rank position is NOT used: 1/(1+rank) gave a full 0.3 to
        whichever row happened to be first in the table's own ranking, so a
        weak exact-token hit could outrank a semantically correct row.
  freq = log1p(access_count)/log1p(20), capped at 1 (access_log reads only)
"""

from __future__ import annotations
import json
import math
import re
import sqlite3
import time

from .db import vec_search
from .models import RecallHit
from .store import clean_fact_value, normalize_fact_key

W_VEC, W_FTS, W_IMP, W_REC, W_FREQ = 0.45, 0.3, 0.15, 0.05, 0.05
FREQ_SAT = 20  # accesses at which the frequency boost saturates
BM25_SAT = 8.0  # bm25 magnitude that earns half of W_FTS (bench: plateau 8-16)
# Combined relevance gate (ambient consumers): 0.6*vec + 0.4*lex. Neither
# channel alone may pass: vec-only admits dense-domain nearest neighbors at
# vec~0.3-0.5, lex-only admits vec=0 token-overlap noise (measured 2026-12-18
# on prod: OR gate vec>=0.30/lex>=0.40 fired on 7/10 should-be-silent ambient
# prompts; combined >=0.50 keeps 11/12 known-relevant bench hits, 0/5 novel,
# 0/10 ambient). See docs/upgrade-plan.md Step 9 for the earlier OR sweep.
GATE_VEC_W, GATE_LEX_W = 0.6, 0.4
# Plugin auto-capture writes raw prompts as episodes with this envelope
# ("Session ses_... in <ns>: user asked: ..." / "... compaction summary:").
# They verbatim self-match the prompt that spawned them and pollute every
# gated recall; ambient paths must never inject them (explicit ungated
# recall still finds them).
AUTO_CAPTURE_RE = re.compile(r"^Session ses_\S+ (?:in \S+: user asked:|compaction summary:)")
# Cross-store near-duplicate suppression at selection time: the same statement
# often exists as a fact AND as the episode it was derived from (or stored
# again in fact format). Showing both burns top-k slots on one sentence.
# Fact-vs-fact pairs are deliberately NOT suppressed: competing facts stay
# visible for review (T4.4); doctor facts is the tool that flags those.
DEDUPE_SIM = 0.5  # char-trigram Jaccard at/above which a cross-store dup drops


def _recency(ts: float, lam: float = 0.01) -> float:
    age_days = max(0.0, (time.time() - ts) / 86400)
    return math.exp(-lam * age_days)


def _lex_norm(bm25: float | None) -> float:
    """BM25 is negative-is-better in FTS5; use its magnitude, saturated."""
    m = max(0.0, -(bm25 or 0.0))
    return m / (m + BM25_SAT)


def _query_tokens(query: str) -> list[str]:
    # FTS5 MATCH chokes on punctuation; keep alnum/space/*/" only.
    # Drop stopwords: "user"/"like"/"what" otherwise match every user fact.
    # Content-first ordering (2026-12-18 tuning): entity/path/code-like raw
    # tokens (/, _, ., digits, camelCase, hyphenated) carry the topic and go
    # first; fillers and common verbs follow. Deduped, capped at 20 — the old
    # "first 10 tokens" cap dropped keywords late in long/fragmented prompts.
    prio: list[str] = []
    rest: list[str] = []
    seen: set[str] = set()
    for tok in query.split():
        is_prio = (
            "/" in tok
            or "_" in tok
            or "." in tok
            or "-" in tok.strip("-")
            or any(c.isdigit() for c in tok)
            or any(c.isupper() for c in tok[1:])
        )
        clean = "".join(c if c.isalnum() else " " for c in tok)
        for t in clean.lower().split():
            if len(t) <= 1 or t in STOP or t in seen:
                continue
            seen.add(t)
            (prio if is_prio else rest).append(t)
    return (prio + rest)[:20]


def query_segments(query: str) -> list[str]:
    """Sentence/clause segments (>=3 words) for segment-max embedding.

    A whole-prompt embedding dilutes the topic with conversational framing
    ("lets try to mention something just for test what is ai-memory" scored
    genuine hits at combined 0.39-0.42 vs 0.52-0.55 for the bare question).
    Callers embed each segment and recall takes the per-hit max vec_sim
    across segments, so framing segments cannot drag the topic segment down.
    Returns [] when there is at most one usable segment.
    """
    parts = [p.strip() for p in re.split(r"(?<=[.!?])\s+|[;\n]+", query or "")]
    segs = [p for p in parts if len(p.split()) >= 3]
    if len(segs) <= 1:
        parts = [p.strip() for p in re.split(r",\s+", query or "")]
        segs = [p for p in parts if len(p.split()) >= 3]
    if len(segs) > 1:
        return segs[:4]
    # Single long sentence, no punctuation: topic usually sits at an end
    # ("... just for test what is ai-memory", "harness2 watchdog ...").
    words = (query or "").split()
    if len(words) >= 9:
        head = " ".join(words[:6])
        tail = " ".join(words[-6:])
        if head != tail:
            return [head, tail]
    return []


def _sanitize_match(query: str) -> str | None:
    toks = _query_tokens(query)
    if not toks:
        return None
    return " OR ".join(toks)


def _coverage(tokens: list[str], text: str) -> float:
    """Share of query tokens present in the row.

    BM25 collapses to ~0 when a term appears in half the corpus (IDF=0), which
    happens in tiny DBs and exactly at the point where exact-name lookup has to
    work. Coverage still separates the rows there. Deliberately a small share of
    the lexical weight: paraphrase queries have zero coverage by definition.
    """
    if not tokens:
        return 0.0
    low = text.lower()
    return sum(1 for t in tokens if t in low) / len(tokens)


STOP = {
    "what",
    "does",
    "user",
    "like",
    "likes",
    "the",
    "a",
    "an",
    "is",
    "are",
    "do",
    "how",
    "why",
    "when",
    "where",
    "which",
    "who",
    "whom",
    "can",
    "could",
    "would",
    "should",
    "my",
    "your",
    "their",
    "them",
    "they",
    "our",
    "with",
    "for",
    "and",
    "all",
    "we",
    "you",
    "that",
    "this",
}


def _freq_norm(count: int) -> float:
    try:
        return min(1.0, math.log1p(max(0, count)) / math.log1p(FREQ_SAT))
    except Exception:
        return 0.0


def _access_counts(con: sqlite3.Connection, ref_ids: set[str]) -> dict[str, int]:
    """Batched access_log reads (pure read — logging happens in SDK.recall)."""
    if not ref_ids:
        return {}
    try:
        qs = ",".join("?" for _ in ref_ids)
        rows = con.execute(
            f"SELECT ref_id, COUNT(*) AS n FROM access_log "
            f"WHERE ref_id IN ({qs}) GROUP BY ref_id",
            tuple(ref_ids),
        ).fetchall()
        return {r["ref_id"]: int(r["n"]) for r in rows}
    except Exception:
        return {}


def _trigrams(text: str) -> set[str]:
    s = re.sub(r"\s+", " ", (text or "").lower())
    return {s[i : i + 3] for i in range(len(s) - 2)}


def _select_distinct(hits: list[RecallHit], k: int) -> list[RecallHit]:
    """Greedy top-k over score-sorted hits, dropping cross-store near-dups.

    A candidate is skipped only when its trigram Jaccard against an
    already-picked hit from a *different* store reaches DEDUPE_SIM. Picking
    continues down the ranked list, so a suppressed duplicate frees its slot
    for the next distinct row instead of shortening the result.
    """
    picked: list[RecallHit] = []
    picked_grams: list[set[str]] = []
    for hit in hits:
        if len(picked) >= k:
            break
        grams = _trigrams(hit.text)
        duplicate = False
        if grams:
            for other, other_grams in zip(picked, picked_grams):
                if other.store == hit.store or not other_grams:
                    continue
                inter = len(grams & other_grams)
                union = len(grams | other_grams)
                if union and inter / union >= DEDUPE_SIM:
                    duplicate = True
                    break
        if not duplicate:
            picked.append(hit)
            picked_grams.append(grams)
    return picked


def recall(
    con: sqlite3.Connection,
    query: str,
    k: int = 5,
    qvec: list[float] | None = None,
    qvecs: list[list[float]] | None = None,
    namespace: str | None = None,
    since: float | None = None,
    until: float | None = None,
    min_vec_sim: float | None = None,
    min_lex: float | None = None,
    min_combined: float | None = None,
) -> list[RecallHit]:
    """Hybrid recall. since/until are epoch bounds on row time
    (episodes.ts, facts/procedures .updated). No DB writes. qvec is the
    whole-query embedding; qvecs are extra segment embeddings merged by
    per-hit max vec_sim (segment-max, see query_segments).

    Optional relevance gate (ambient consumers such as the plugin):
    a hit survives only if vec_sim >= min_vec_sim OR lex >= min_lex
    (a None threshold disables that channel; both None disables the OR
    layer), AND, when min_combined is set, 0.6*vec_sim + 0.4*lex >=
    min_combined. Any active gate also excludes plugin auto-capture
    episodes (AUTO_CAPTURE_RE) — ambient injection must stay silent
    when nothing genuinely matches instead of echoing the prompt back.
    Prod sweep 2026-12-18: combined >= 0.50 keeps 11/12 known bench
    hits (loses only the fuzzy "how does Sam feel..." paraphrase) at
    0/5 novel and 0/10 ambient fires, vs the OR-only gate's 7/10
    ambient fires. Explicit recall stays ungated.
    """
    fts_rank: dict[tuple[str, str], float] = {}  # (store, id) -> bm25 saturation
    vec_sim: dict[tuple[str, str], float] = {}
    tokens = _query_tokens(query)

    # 1. FTS candidates (bm25 magnitude, not rank position)
    mq = " OR ".join(tokens) or None
    if mq:
        for tbl, store in (("episodes_fts", "episode"), ("facts_fts", "fact")):
            try:
                # ORDER BY bm25 only for a deterministic truncation order; the
                # score itself is the magnitude so ties cannot ride rank.
                rows = con.execute(
                    f"SELECT id, bm25({tbl}) AS s FROM {tbl} WHERE {tbl} MATCH ? "
                    f"ORDER BY bm25({tbl}) LIMIT 50",
                    (mq,),
                ).fetchall()
                for r in rows:
                    key = (store, r["id"])
                    fts_rank[key] = max(fts_rank.get(key, 0.0), _lex_norm(r["s"]))
            except Exception:
                pass
    if not fts_rank:  # LIKE fallback for odd queries
        like = f"%{query}%"
        try:
            for r in con.execute(
                "SELECT id FROM episodes WHERE text LIKE ? LIMIT 20", (like,)
            ).fetchall():
                fts_rank.setdefault(("episode", r["id"]), 0.4)
            for r in con.execute(
                "SELECT id FROM facts WHERE (entity LIKE ? OR key LIKE ? OR value LIKE ?) AND status='active' LIMIT 20",
                (like, like, like),
            ).fetchall():
                fts_rank.setdefault(("fact", r["id"]), 0.4)
        except Exception:
            pass

    # 2. vector candidates via sqlite-vec (true cosine distance, not brute force)
    # qvecs (segment embeddings) merge by per-hit max: segment-max recall.
    all_vecs = ([qvec] if qvec is not None else []) + (qvecs or [])
    for qv in all_vecs:
        for tbl, store in (
            ("vec_episodes", "episode"),
            ("vec_facts", "fact"),
            ("vec_procedures", "procedure"),
        ):
            for ref_id, dist in vec_search(con, tbl, qv, limit=50):
                sim = max(0.0, min(1.0, 1.0 - dist))
                if sim > 0.05:
                    key = (store, ref_id)
                    vec_sim[key] = max(vec_sim.get(key, 0.0), sim)

    # 3. procedures by trigger tokens (full-phrase LIKE misses paraphrases)
    try:
        toks = [t.strip("?.,!\"'").lower() for t in query.split()]
        toks = [t for t in toks if len(t) > 3][:6]
        seen: set[str] = set()
        for tok in toks:
            q = "SELECT id, trigger FROM procedures WHERE lower(trigger) LIKE ?"
            args: tuple = (f"%{tok}%",)
            if namespace is not None:
                q += " AND ns=?"
                args += (namespace,)
            q += " LIMIT 10"
            for r in con.execute(q, args).fetchall():
                if r["id"] not in seen:
                    seen.add(r["id"])
                    # more shared tokens -> higher base
                    overlap = sum(1 for t in toks if t in (r["trigger"] or "").lower())
                    fts_rank[("procedure", r["id"])] = max(
                        fts_rank.get(("procedure", r["id"]), 0.0),
                        min(0.8, 0.4 + 0.15 * overlap),
                    )
    except Exception:
        pass

    # 4. rerank union (time-range filter + frequency boost)
    keys = set(fts_rank) | set(vec_sim)
    counts = _access_counts(con, {ref_id for _, ref_id in keys})
    hits: list[RecallHit] = []
    for store, ref_id in keys:
        row = _fetch(con, store, ref_id, namespace)
        if row is None:
            continue
        text, ts, imp, meta = row
        if since is not None and ts < since:
            continue
        if until is not None and ts > until:
            continue
        lex = 0.8 * fts_rank.get((store, ref_id), 0.0) + 0.2 * _coverage(
            tokens, text
        )
        sim = vec_sim.get((store, ref_id), 0.0)
        gated = (
            min_vec_sim is not None or min_lex is not None or min_combined is not None
        )
        if gated and AUTO_CAPTURE_RE.match(text):
            continue
        if min_vec_sim is not None or min_lex is not None:
            if not (
                (min_vec_sim is not None and sim >= min_vec_sim)
                or (min_lex is not None and lex >= min_lex)
            ):
                continue
        if min_combined is not None and GATE_VEC_W * sim + GATE_LEX_W * lex < min_combined:
            continue
        score = (
            W_VEC * sim
            + W_FTS * lex
            + W_IMP * imp
            + W_REC * _recency(ts)
            + W_FREQ * _freq_norm(counts.get(ref_id, 0))
        )
        # Score components in meta (T4.6 calibration slice): the blended
        # score alone cannot distinguish "relevant" from "important and
        # often accessed" — novel queries score up to ~0.50 on prod with
        # irrelevant top hits. vec_sim/lex let consumers abstain or
        # threshold on relevance itself. Additive keys; ranking unchanged.
        meta = {**meta, "vec_sim": round(sim, 4), "lex": round(lex, 4)}
        hits.append(RecallHit(ref_id, store, text, round(score, 4), ts, meta))
    hits.sort(key=lambda h: h.score, reverse=True)
    return _select_distinct(hits, k)


def _ns_ok(row_ns: str | None, namespace: str | None) -> bool:
    if namespace is None:
        return True
    return (row_ns or "default") == namespace


def _fetch(
    con: sqlite3.Connection, store: str, ref_id: str, namespace: str | None = None
):
    if store == "episode":
        r = con.execute("SELECT * FROM episodes WHERE id=?", (ref_id,)).fetchone()
        if not r or not _ns_ok(r["ns"] if "ns" in r.keys() else None, namespace):
            return None
        return (
            r["text"],
            r["ts"],
            float(r["importance"] or 0),
            {"actor": r["actor"], "harness": r["harness"]},
        )
    if store == "fact":
        r = con.execute(
            "SELECT * FROM facts WHERE id=? AND status='active'", (ref_id,)
        ).fetchone()
        if not r or not _ns_ok(r["ns"] if "ns" in r.keys() else None, namespace):
            return None
        try:
            src = json.loads(r["source_episodes"] or "[]")
        except Exception:
            src = []
        # Legacy rows may carry an entity-prefixed key and/or a value that
        # repeats the rendered "entity.key =" prefix; clean at read time so
        # recall text never shows the prefix twice (no DB migration needed).
        display_key = normalize_fact_key(r["entity"], r["key"])
        display_value = clean_fact_value(r["entity"], r["key"], r["value"])
        return (
            f"{r['entity']}.{display_key} = {display_value}",
            r["updated"],
            float(r["importance"] or 0),
            {"entity": r["entity"], "sources": src},
        )
    r = con.execute("SELECT * FROM procedures WHERE id=?", (ref_id,)).fetchone()
    if not r or not _ns_ok(r["ns"] if "ns" in r.keys() else None, namespace):
        return None
    try:
        uses = int(r["uses"] or 1)
    except Exception:
        uses = 1
    boost = min(0.2, 0.02 * max(0, uses - 1))
    return (f"{r['trigger']} → {r['steps']}", r["updated"], 0.5 + boost, {"uses": uses})


def recent_working(
    con: sqlite3.Connection, namespace: str | None = None, limit: int = 5
) -> list[dict]:
    q = "SELECT session_id, ts, role, text, ns FROM working"
    args: tuple = ()
    if namespace is not None:
        q += " WHERE ns=?"
        args = (namespace,)
    q += " ORDER BY ts DESC LIMIT ?"
    rows = con.execute(q, (*args, int(limit))).fetchall()
    return [
        {
            "session_id": r["session_id"],
            "ts": r["ts"],
            "role": r["role"],
            "text": r["text"],
            "ns": r["ns"] if "ns" in r.keys() else "default",
        }
        for r in rows
    ]
