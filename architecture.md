# AI Memory — Human-Brain-Inspired, Local-First, Pluggable

> General memory layer for any agent harness. Local by default, pluggable via MCP.

## 1. Vision

Human memory is not one vector DB. It is layered, consolidating, forgetting, and reconstructive.
This system adapts that to AI:

- fast, lossy working memory for the current task
- high-fidelity episodic log (hippocampus)
- distilled semantic knowledge (neocortex)
- reusable procedures/skills (striatum/cerebellum)
- salience + reflection to decide what to keep (amygdala + prefrontal)

Non-goals v0.1: cloud sync, multi-user auth, perfect recall. Goals: **single `memory.db` file, zero docker, works offline, plugs into any MCP client.**

## 2. Brain Mapping

| Human system | AI equivalent | Store | Retention | Recall pattern |
|---|---|---|---|---|
| Sensory register | Raw ingest buffer | in-memory queue | seconds | filter by salience |
| Working memory (PFC) | Rolling context window | `working` (RAM + SQLite) | session | recency only |
| Hippocampus | Episodic log | `episodes` append-only | months, decayed | time + similarity |
| Neocortex | Semantic facts | `facts` (entity/key/value + vec + FTS) | years | hybrid search |
| Evidence links | Claim provenance / version relation | `fact_evidence`, `fact_relations` | follows endpoint retention | bounded explanation traversal |
| Striatum | Procedural skills | `procedures` (trigger→steps) | years, reinforced | trigger match |
| Amygdala | Salience scorer | `importance 0-1` on every row | — | rerank boost |
| PFC reflection (sleep) | Consolidator worker | background job | periodic | dedupe, distill, forget |

Mental model: `capture everything cheap → score → consolidate nightly → recall hybrid → forget deliberately.`

## 3. Architecture Overview

```
                +------------------ any harness ------------------+
                | OpenCode / Claude Code / Cursor / custom Python |
                                |  MCP (stdio / http)  |  SDK
                                v                      v
                      +-------------------------------+
                      |          MCP Server           |
                      | memory_store / recall / forget|
                      | consolidate / stats / profile |
                      +---------------+---------------+
                                      |
        +-----------------------------+-----------------------------+
        |                             |                             |
   +----+----+                  +-----+------+               +------+------+
   | Capture |                  |   Recall   |               | Consolidator|
   | +Filter |                  |  (hybrid)  |               | (async job) |
   +----+----+                  +-----+------+               +------+------+
        | write                       | read                        | read/write
        v                             v                             v
+--------------------------------------------------------------------------+
|                              Storage (SQLite)                            |
|  episodes (+FTS) | facts (+FTS +vec) | procedures | embeddings | working  |
|                         single file: memory.db                           |
+--------------------------------------------------------------------------+
        ^
        | optional
+-------+--------+
| Embedding Prov.|
| hash (built-in)|
| s-transformers |
| ollama / openai|
+----------------+
```

### Request flows

**Store:** `harness → mcp.memory_store → salience.score → episodes.insert (+ facts.insert if type=fact) → embeddings.insert (async/best-effort)`

**Recall:** `query → embed(query) → FTS hits ∪ vec hits → [since/until time filter] → recency*importance*frequency rerank → log accesses → return with citations (source_episode_ids)`

**Consolidate (background):** `unprocessed episodes → LLM/local rules → candidate facts/procedures → dedupe/merge → mark episodes.processed → decay low-importance`

## 4. Data Model

```sql
-- raw experience, never updated except processed flag
episodes(id TEXT PK, ts REAL, actor TEXT, text TEXT, harness TEXT,
         importance REAL, processed INT DEFAULT 0);

-- distilled knowledge
facts(id TEXT PK, entity TEXT, key TEXT, value TEXT,
      confidence REAL, importance REAL, updated REAL,
      source_episodes TEXT, ns TEXT DEFAULT 'default',
      status TEXT DEFAULT 'active', superseded_by TEXT);
-- status: 'active' (current) or 'superseded' (corrected by a newer fact with same entity+key)
-- superseded_by: id of the fact that replaced this one; recall returns active facts only

-- reusable skills
procedures(id TEXT PK, trigger TEXT, steps TEXT,
           uses INT, success REAL, updated REAL);

-- working memory (short-lived)
working(session_id TEXT, ts REAL, role TEXT, text TEXT);

-- FTS5 (exact match)
episodes_fts(text, entity) / facts_fts(entity, key, value)

-- vectors (sqlite-vec, best-effort; fallback = FTS only)
vec_episodes(rowid, embedding float[384]) / vec_facts(...)
```

Track 4 adds two normalized, indexed relationship tables:

```sql
fact_evidence(fact_id, episode_id, relation, context, asserted_by, created_at, ns)
fact_relations(src_fact_id, dst_fact_id, relation, context, asserted_by, created_at, ns)
```

`fact_evidence.relation` is `derived_from`, `supports`, or `contradicts`;
`fact_relations.relation` is `supersedes`, `contradicts`, or `derived_from`.
The legacy `facts.source_episodes` and `facts.superseded_by` fields remain for
compatibility. Existing source IDs migrate only to `derived_from`, never to
`supports`; supersession edges point from the newer fact to the older version.
Only provenance and supersession edges are currently written automatically.
Support/contradiction assessment, confidence, and traversal are later work.

These relationship tables intentionally do not use foreign-key cascades:
soft-deleted endpoints must retain links through the restore window. Restore
keeps those links; permanent purge and age-based vacuum explicitly remove edges
to deleted endpoints. `doctor evidence` audits unresolved and trashed endpoints.

IDs: `mem_<ulid-ish>` via `time + random`. Timestamps: unix float UTC.

## 5. Storage Choice: Why SQLite + sqlite-vec + FTS5

- **Local-first:** one file, survives restarts, `scp` to backup.
- **Zero ops:** no Postgres/Redis/Docker for v0.1.
- **Hybrid recall without a server:** FTS5 for exact (names, IDs), `sqlite-vec` for fuzzy.
- **Graceful degradation:** if `sqlite-vec` or embedding model missing → FTS-only still works. Core has **zero required deps** (stdlib only).
- **Scale:** fine to ~1M episodes/facts on laptop. Migrate to Postgres pgvector later without API change.

## 6. Recall Ranking (v0.9)

```
candidates = fts_top_50 (bm25) ∪ vec_top_50 (sqlite-vec cosine distance)
vec_sim = clip(1 - cosine_distance, 0, 1)
lex = 0.8 * m/(m+8) + 0.2 * coverage
      m = max(0, -bm25()) for the row's best FTS match (magnitude, not rank)
      coverage = share of query tokens present in the row text
score = 0.45*vec_sim + 0.3*lex + 0.15*importance + 0.05*recency_decay + 0.05*freq
recency_decay = exp(-0.01 * age_days)
freq = log1p(access_count)/log1p(20), capped at 1 (saturates ~20 accesses)
```

Rank position was used until 2026-12-08 (`1/(1+rank)`), which handed a full
0.3 to whichever row happened to lead its table's own ordering. Coverage is the
guard for tiny corpora, where bm25 IDF collapses to 0 for terms that appear in
half the docs. Measured on `scripts/bench_rank.py` (30-row corpus padded with
short generic facts): top-1 10→11/13 and MRR 0.846→0.910 on ST; 5→10/13 and
0.526→0.833 on hash.

- `vec0` tables `vec_episodes` / `vec_facts` / `vec_procedures`, 384-dim, `serialize_float32`, indexed at store time.
- FTS5 query sanitized (`OR` of alnum tokens, LIKE fallback).
- Time-range filters: `recall(since, until)` (epoch) bounds row time
  (`episodes.ts`, `facts/procedures.updated`); CLI accepts epoch or `YYYY-MM-DD`.
- Frequency: `SDK.recall` logs one `access_log` row per returned hit, so
  re-needed rows drift up over time. `maintenance` prunes access rows older
  than 90d + orphans, so the log stays bounded (~k rows/recall).
- Eval: `tests/test_eval.py`, 11 cases (exact + paraphrase + procedural),
  `recall@3 = 1.0` on **both** `hash` and `st` providers; `tests/test_recall_v09.py`
  covers range filters, frequency boost, namespace isolation.
  FTS MATCH drops stopwords (`user/like/what/...`) so lexical noise can't outvote vector signal.

## 7. Salience, Consolidation, Forgetting

**Salience (amygdala): rule-based; consolidation has an opt-in LLM hook (`AI_MEMORY_LLM`):**
- 0.9-1.0: user says "remember", "always", "never", profile facts
- 0.6-0.9: decisions, prefs, errors + fixes
- 0.3-0.6: normal task context
- 0.0-0.3: greetings, noise → dropped on consolidation

**Consolidator (PFC during sleep):**
1. fetch `episodes WHERE processed=0 LIMIT 50`
2. extract `facts/procedures` (regex rules; LLM hook optional via `AI_MEMORY_LLM`):
   - facts: attribute/remember/decided/fixed patterns
   - procedures: up to 6 per episode (v0.9.0) — runbooks, newline-numbered
     lists, `(1)`-style parenthetical session-wraps (`(part N)` triggers),
     first/then chains, how-tos, fix-X-with-Y, gotcha→action, follow-ups,
     command/shell sequences; deduped by trigger+steps head, capped.
3. merge: same `(entity,key)` + same value → reinforce confidence in place; same `(entity,key)` + new value → old fact marked `superseded`, new fact inserted as `active` (fact invalidation on correction)
 4. conflict handling (revised in T4.4):
    - same key superseded → old row's `facts_fts` + `vec_facts` slots dropped
      immediately (no dead candidates in the recall budget)
    - cross-key semantic neighbors remain active; `doctor facts` reports
      candidates, and only an explicit owner verdict supersedes one. Similarity
      is not a contradiction classifier.
5. procedures: near-duplicate semantically (sim ≥ 0.90) → merge into existing
   row (steps refreshed, `uses += 1`), exact-trigger match unconditionally
6. mark processed, decay: `importance *= 0.99` per run if never recalled

**Forgetting:** explicit `memory_forget(id|query)` always wins. Plus passive
decay + `consolidate --vacuum` drops `importance<0.05 and age>90d`.
`backfill-vecs` fills vector slots for active rows only and evicts slots of
superseded ones (never resurrects dead candidates). Superseded fact rows stay
in the table as audit trail, invisible to recall (`_fetch` filters
`status='active'`).

## 7b. Facts Doctor (read-only audit, T1.1)

`doctor.fact_audit` never mutates. Reports:
- `conflicts`: cross-key near-duplicate pairs (sim ≥ threshold, default 0.85)
- `same_key_dupes`: invariant breaks (two actives for one key)
- `dead_fts_slots` / `dead_vec_slots`: index entries whose base row is gone or
  not active (ghost rows included)
- `missing_vec_rows`: active rows lacking vectors (fix via `backfill-vecs`)

Verdict tool: `sdk.supersede_fact(old, new)` / CLI `ai-memory supersede
--old X --new Y` / MCP `memory_supersede`. Procedure dedupe still uses
`PROC_MERGE_SIM` in `store.py`; `doctor facts` has a separate diagnostic
similarity threshold and never mutates.

## 7c. Provenance/evidence audit (read-only, T4.0/T4.2)

`facts.source_episodes` currently stores episode IDs as JSON. These IDs record
where a fact came from; they do **not** assert that the episode supports or
contradicts the fact. `doctor evidence` reports facts with and without source
IDs, plus active, trashed, missing, cross-namespace, and malformed references.
It also reports typed evidence/fact-relation counts, missing endpoints, and
trashed/cross-namespace edges. It is diagnostic only: it does not repair
references or change retention.

`derived_from` provenance and `supersedes` version links are now backfilled and
maintained. `supports` and `contradicts` are representable but not inferred;
bounded explanation traversal is available via `explain_fact`. Current source-link lifecycle:
soft-delete retains references during the
restore window; restore reactivates them. Permanent trash purge and age-based
episode vacuum remove the IDs from active and restorable fact rows. Export
filters to active, same-namespace sources without changing the live DB; import
prunes unresolved or cross-namespace references. Vacuum remains necessary to
bound database growth; graph links must not make raw episodes permanent, and
`forget` remains authoritative.

## 7d. Fact explanation (bounded, T4.3)

`explain_fact(id, namespace, limit)` returns the retained fact, directly linked
episode evidence, and directly adjacent fact versions. It reads both incoming
and outgoing fact-relation edges, preserving relation context and assertion
source; it does not collapse competing support/contradiction edges into a
winner. Each result section is capped at 25 items, with long episode/fact text
clipped and explicitly flagged. Soft-deleted endpoints are hidden; superseded
fact versions remain explainable while retained. Default recall is unchanged.

## 8. Pluggability (MCP-first)

MCP server `ai-memory` (stdio for local, http for shared):

- Tools: `memory_store`, `memory_recall`, `memory_forget`, `memory_consolidate`, `memory_stats`
- Resources: `memory://profile`, `memory://episodic/{date}`, `memory://stats`
- SDK: `sdk.py` wraps same `Memory` class for in-process use (tests, scripts).

Add to any harness (`mcp.json`):
```json
{ "mcpServers": { "ai-memory": { "command": "uv", "args": ["run", "ai-memory-mcp"] } } }
```

Harness-agnostic: `harness` field tags provenance (`opencode`, `cursor`, etc.) so shared DB doesn't collide.

## 9. Privacy & Safety

- local file by default, no telemetry.
- `forget` soft-deletes into `trash` (30d grace, `memory_restore` to undo, `vacuum` purges after grace); row + vec + FTS removed on purge.
- PII: `entity=user` namespace isolated; export/delete per-entity.
- Future: per-harness tokens. (Encryption at rest is out of scope: single local `memory.db`, only the owner can access it.)

## 10. Build Plan

- [x] **v0.1 Core:** `db.py`, `store/recall/forget`, `server.py`, `sdk.py`, FTS + hash-vec fallback, tests pass offline
- [x] **v0.2 Recall quality (done):** real `sqlite-vec` (`vec0`, cosine distance) + `sentence-transformers`/`ollama` embedders, hybrid rerank, `tests/test_eval.py`
- [x] **v0.3 Brain (done):** multi-extractor consolidator (`my X is Y`, remember, decisions, error→fix, runbooks), merge-on-same-key, procedural mining, decay + `vacuum_old` (FTS+vec consistent), `ai-memory-consolidate [--loop]` worker, `tests/test_consolidate.py` (distill/merge/vacuum)
- [x] **v0.4.1 MCP hardening:** thread-safe SDK (`check_same_thread=False` + RLock), OpenCode global plug + `ai-memory` skill + seeded profile
- [x] **v0.5 HTTP transport:** `ai-memory-serve` (streamable HTTP `/mcp`), Bearer-token middleware, LAN-without-token refusal, `tests/test_http.py`
- [x] **v0.6 LLM hook + maintenance:** opt-in `AI_MEMORY_LLM=ollama|openai`, `memory_maintenance` (integrity, orphans, FTS optimize, VACUUM), `tests/test_llm_maint.py`
- [x] **v0.7 OpenCode plugin:** global `ai-memory` plugin — first-turn profile briefing via `context` hook (CLI recall, best-effort, per-session flag), `/remember` command (store + consolidate), `recall/store/consolidate` CLI subcommands, hook trace at `/tmp/ai-memory-hook.log`
- [x] **v0.8 Safety net (done):** `forget` soft-deletes into `trash` (unrecallable immediately, `memory_restore` within 30d, auto-purge in vacuum), `backup --keep N` retention, daily 02:00 cron (`backup --keep 14`), `tests/test_safety.py`
- [x] **v0.8.6 Vec hygiene (done):** root cause — cron worker never passed `embed_fn`, so cron-mined facts/procedures had no vecs; cron also lacked `AI_MEMORY_EMBED=st` (vec-space mix risk). Added `SDK.backfill_vecs` + `ai-memory backfill-vecs` CLI + `memory_backfill_vecs` MCP tool, worker `--embed` wiring, prod backfilled to 100% vecs. Backups pruned to keep-5. Fact-key caps (`[:40]`), `tests/test_backfill.py`
- [x] **v0.9 Recall quality (done):** rerank `0.45*vec + 0.3*fts + 0.15*imp + 0.05*recency + 0.05*freq` (`freq=log1p(n)/log1p(20)`); `recall(since, until)` time-range filters (epoch; CLI takes epoch/`YYYY-MM-DD`); `SDK.recall` logs one `access_log` row per hit (ends pure-read contract — tests updated); `maintenance` prunes access rows >90d + orphans. Eval expanded 8→11 cases, `recall@3 = 1.0` on hash+st; `tests/test_recall_v09.py` (range, frequency, namespace, prune)
- [x] **v0.9.1 Fact conflict policy (done):** same-key supersession on write, cross-key neighbors as review candidates (write-time auto-supersede disabled after the T4.4 challenge eval), `doctor facts` audit, `supersede` verdicts
- [x] **v0.9.2 Correctness pass (done):** `AI_MEMORY_EMBED` honored per instance and non-hash failure fails closed, FTS ordered by `bm25()` (rank followed rowid), `AI_MEMORY_EMBED=off`, shared `vecfill.py`, post-consolidate backfill, `scripts/mcp-reload.sh`
- [x] **v0.9.3 Plugin hot path (done):** OpenCode plugin in-tree (`integrations/opencode/`), one warm `ai-memory-mcp` child over stdio instead of per-hook CLI calls
- [x] **v0.9.4 Provenance (done):** `source_episodes`/`superseded_by` dual-written as typed edges (`fact_evidence`/`fact_relations`, migrations v1→v2), bounded `explain_fact` in both directions, read-only `doctor evidence`, forget/restore/vacuum/export define link lifecycle
- [x] **v0.9.5 Ranking + upkeep (done):** lexical score is `0.8*bm25_saturation + 0.2*coverage` with rank unscored (top-1 ST 10→11/13, hash 5→10/13), `scripts/bench_rank.py` grades top-1 separately, `prune_backups` drops `-wal`/`-shm` siblings, consolidate worker loads the embedder only when there is work (idle 7.9s→0.22s)
- [x] **v0.9.6 Audit fixes + T4.5 slice (done):** fact write normalization + read-time legacy cleaning (31/116 prod facts prefixed), cross-store trigram dedupe at recall selection (fact-vs-fact preserved), imperative-only `(part N)` procedure mining (replay 69→1), `doctor facts` prefixed reports, temporal + `vec_sim`/`lex` hit meta, `fact_assessments` table (migration v3) with per-evaluator confidence/weight, `explain_fact` assessments section, `doctor evidence` counts, portability carry. `scripts/bench_prod.py` = prod-shaped + novel-query calibration bench. Detail: `docs/upgrade-plan.md`
- [x] **v0.9.7 Relevance gate + annotation (done):** optional recall gate (`vec_sim>=0.30` OR `lex>=0.40`, swept on prod known/novel sets; plugin applies it to automated briefing/prompt paths only), `meta["assessments"]` verdict counts on fact hits, `doctor facts` `long_values`/`suspect_keys` flags. Measured no-builds: fact auto-link (2/3 precision at 3% coverage) and entity/version extractors (0 clean net-new in replay)
- [x] **v0.9.7.1 Ambient injection tuning (done):** live webui inspection showed the OR gate firing on 7/10 should-be-silent prompts and auto-capture episodes self-matching. Prompt hook → combined gate `0.6*vec+0.4*lex >= 0.50` (`min_combined` on recall/SDK/MCP/CLI; briefing keeps OR gate; explicit recall ungated), gated recall excludes `AUTO_CAPTURE_RE` episodes; segment-max embedding (`query_segments` + `qvecs`, head/tail windows for long single sentences), content-first FTS tokens (entity/path/code prioritized, cap 20), previous-prompt context for fragments, `(vec=… lex=…)` on injected lines, `injected`/`silent` gate trace. Sweep: known 11/12, novel 0/5, ambient 0/10. Commits `d11d7ed`, `e145cb0`
- [x] **v0.9.8 Long-text embedding (done):** ST chunk-mean-pooling for texts >512 chars (MiniLM 256-wordpiece truncation had hit all 9 prod facts >800 chars and 83/302 episodes; tails lost to vec recall, FTS intact), `memory_reembed_long_vecs` repair path (SDK `reembed_long_vecs` + CLI `reembed-long-vecs` + MCP tool), `vec_insert` delete-then-insert (vec0 rejects `INSERT OR REPLACE` on existing ids — same-id refreshes had silently no-opped), doctor `long_values` downgraded to advisory multi-topic signal. Prod reembedded 165 episodes + 70 facts + 1 procedure; tail-probe sims up on all 9 long facts (0.247→0.662 exemplar); `bench_prod` top-1 10/12, MRR 0.875→0.903, dup 0. Commit `7c8c0e2`

## 11. Repo Layout

```
ai-memory/
  architecture.md
  README.md
  pyproject.toml
  src/ai_memory/
    __init__.py  config.py  db.py  models.py
    embeddings.py  salience.py  store.py  recall.py
    consolidator.py  server.py  sdk.py
  tests/test_basic.py
```

See `README.md` for quickstart.
