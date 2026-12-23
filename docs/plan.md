# ai-memory plan of record — 2026-12-23 (rev 9, after v0.9.8)

Working plan for the agreed priorities. Rev 1 covered Track 1 (fact
conflict/staleness) and Track 2 (procedure farming); both shipped in v0.9 /
v0.9.1. Rev 2 records the v0.9.2 correctness fixes and Track 3 (the hook recall
path). Rev 3 records v0.9.3 and starts Track 4: measured foundations for
provenance-aware, conflict-aware memory. Rev 4 records the v0.9.4 build (Track 4
T4.0–T4.4 implemented, 89 tests), which shipped and is tagged `v0.9.4`. Rev 5
records v0.9.5: the recall lexical score stops using rank position, the
consolidate worker stops loading the embedder on idle cycles, backup pruning
drops journal siblings, and `scripts/bench_rank.py` measures top-1 (93 tests).
Track 4 is exploratory and incremental; each behavior change requires a
measured failure mode and a passing fixture. Rev 6 records v0.9.6: the
2026-12-10 audit fixes (fact prefix normalization, cross-store recall
dedupe, imperative-only paren-wrap mining, doctor prefixed reports,
temporal/component hit meta) and the first T4.5 slice (`fact_assessments`,
migration v3). Working detail and measured numbers live in
`docs/upgrade-plan.md`; T2.2 stands revised — narrative `(part N)` wraps
are episodes, not procedures. Rev 7 records v0.9.7: the measured
relevance gate (ambient paths only), assessment annotation on hits, and
doctor long-value/suspect-key flags, plus two measured no-builds
(fact auto-link, entity/version extractors) detailed in the upgrade plan.
Rev 8 records v0.9.7.1 (2026-12-18): ambient injection tuning from live
webui inspection — combined relevance gate for the prompt hook (briefing
keeps the OR gate), auto-capture exclusion from gated recall,
segment-max embedding, content-first query tokens, fragment context,
and gate-decision tracing. Measured numbers in the upgrade plan
postscript. Rev 9 records v0.9.8 (2026-12-23): long-text embedding fix —
the ST embedder chunk-mean-pools texts over 512 chars instead of silently
truncating at MiniLM's 256-wordpiece cap (all 9 prod facts over doctor's
800-char flag were truncated; 83/302 episodes likewise), a
`memory_reembed_long_vecs` repair path, and a load-bearing `vec_insert`
fix (vec0 rejects `INSERT OR REPLACE` on existing ids, so same-id vector
refreshes had silently never landed). Prod reembedded 165 episodes +
70 facts + 1 procedure; details in the upgrade-plan postscript.

## Ground truth verified (supersedes earlier session claims)

- Supersession EXISTS for same-key: `store_fact()` (store.py) re-indexes
  `status='superseded', superseded_by` when entity+key+ns match and value
  differs. Same value = reinforce in place (confidence +0.05, uses/merged src).
- Superseded facts never surface in recall: `_fetch()` (recall.py) filters
  `status='active'` on every path.
- Cross-key semantic neighbors are review candidates, not automatic corrections
  (T4.4). The original T1.2 write-time auto-supersede shipped, then was disabled
  after the T4.4 challenge eval found a compatible hard-negative that it replaced.
- Ollama: NOT installed. Any LLM hook must target llamacpp.service
  (http://127.0.0.1:8082/v1, model gemma4, 0.929-strict extraction champion).
  **No new services allowed.** Regex extraction is the hard path; LLM is opt-in.
- OpenCode does NOT retry an MCP server after its stdio child dies: the
  connection stays `failed` until `/api/experimental/mcp/<name>/connect` is
  called. Never bare-kill ai-memory-mcp — use `scripts/mcp-reload.sh`.
- Hash and ST embeddings are NOT interchangeable (cosine ~0). Any writer that
  embeds must use the embedder the index was built with. `AI_MEMORY_EMBED=off`
  is the honest way to skip vectors.
- ST cold load costs ~10s per CLI invocation; hash/off costs ~0.22s. Per-prompt
  hooks (8s budget) therefore cannot use ST through the CLI.

## Shipped (v0.9 / v0.9.1 / v0.9.2)

Track 1 — fact conflict + staleness:
- [x] T1.1 `doctor facts` read-only audit (`doctor.fact_audit`, CLI + MCP tool).
- [x] T1.2 Original write-time semantic conflict resolution shipped at vec sim
      ≥ 0.88/confidence window -0.10; cross-key auto-supersede later disabled in
      T4.4 after measured false-positive evidence.
- [x] T1.3 Supersede slot hygiene (`_supersede_row` drops facts_fts + vec_facts;
      `backfill_vecs` evicts superseded slots, fills active rows only).
- [ ] T1.4 Staleness pressure — deferred; recency weight 0.05 is cosmetic.
- [x] T1.5 Recall eval at 11 cases (`tests/test_eval.py`, recall@3 = 1.0 ST).
      Expanded 2026-12-08 with a padded ranking bench (`scripts/bench_rank.py`,
      floor pinned by `tests/test_rank_bench.py`) because recall@3 on 8 docs
      cannot see an ordering defect. Growing the fixture eval to ~20 cases
      (stale + conflict) is still open.

Track 2 — procedure farming:
- [x] T2.1 Multi-procedure extraction (`extract_multi` tests).
- [x] T2.2 Parenthetical `(1)`-style bullet widening.
- [x] T2.3 Reprocess backfill on prod (12 → 44 procedures, llm_calls 0).
- [x] T2.4 Semantic procedure dedupe (PROC_MERGE_SIM 0.90, bumps uses).
- [ ] T2.5 LLM assist — not needed (rules yield was sufficient).
- [ ] T2.6 Procedure precision eval — open.

v0.9.2 correctness fixes (found by exercising the MCP, not by reading code):
- [x] `doctor facts` counted superseded facts as "missing vec rows" forever
      (backfill only fills active) → scoped to active rows.
- [x] `Memory(embed_provider="hash")` hard default ignored `AI_MEMORY_EMBED`;
      a failed ST load silently became hash → env honored per instance, non-hash
      failure fails closed (text-only). 7 prod rows re-embedded with ST.
- [x] `recall()` ran FTS without `ORDER BY bm25()`, so rank followed rowid and
      fts_norm rewarded age (new exact match ranked 17/18) → bm25 ordering.
- [x] `AI_MEMORY_EMBED=off` mode + `vecfill.py` shared backfill + worker
      backfills after each consolidate run.
- [x] OpenCode: `ai-memory` MCP now `codemode: true` (15 tools in the Code Mode
      catalog); `scripts/mcp-reload.sh` for kill + reconnect; reconnect procedure
      documented in README and the ai-memory skill.

v0.9.5 ranking + upkeep (2026-12-08):
- [x] Lexical score no longer uses rank position. `1/(1+rank)` gave the full
      0.30 to whichever row led its table's ordering, so weak exact-token hits
      beat semantically correct long rows. Now `0.8*m/(m+8) + 0.2*coverage`
      (bm25 magnitude + query-token coverage). Measured: ST top-1 10→11/13,
      MRR .846→.910; hash top-1 5→10/13, MRR .526→.833. Coverage added because
      bm25 IDF collapses to 0 in tiny corpora (term in half the docs), where
      exact-name lookup must still work.
- [x] `scripts/bench_rank.py` + `tests/test_rank_bench.py`: 30-row padded corpus,
      top-1 graded separately from recall@3 (the 11-case eval saturates).
- [x] `prune_backups()` deletes `-wal`/`-shm` siblings of pruned `.bak` files
      (a WAL-inherited backup left them behind forever).
- [x] `ai-memory-consolidate` probes for pending work before building the ST
      embedder: idle cron 7.9s → 0.22s, 48 runs/day.

## Track 3 — hook recall path (the plugin, i.e. what runs on every prompt)

Problem: the plugin shells out to the CLI, so it must run with
`AI_MEMORY_EMBED=off` (ST would cost 10s per call). Hook recall is therefore
FTS/importance only, and hook writes are text-only until the worker backfills
(≤30 min). Measured cost on `tests/test_eval.py`: off = recall@3 0.909, st = 1.0.
The single failure is a pure paraphrase ("what theme does user like?" vs "dark
mode"), which is exactly the class hooks exist for.

Constraint: **no new services.** So no systemd unit, no extra port, no auth.
The warm process must be something OpenCode already starts or the plugin owns.

Design: the plugin spawns ONE long-lived `ai-memory-mcp` child over stdio
(JSON-RPC, newline-delimited) with `AI_MEMORY_EMBED=st`, and talks to it for
both recall and store. It is a child of the OpenCode plugin, dies with OpenCode,
and needs no supervision beyond the plugin's own restart logic. The CLI `off`
path stays as the fallback so a dead child degrades to today's behavior.

- [x] T3.1 `tests/test_mcp_stdio.py`: spawn `ai-memory-mcp`, `initialize`,
      `notifications/initialized`, `tools/call memory_store` + `memory_recall`,
      assert round trip and that the stored row has a vector. Found the real
      result shape on the way: FastMCP spreads dict returns into
      `structuredContent` but wraps scalars/lists as `{"result": X}` — the
      client must handle both (test helper and plugin both do).
- [x] T3.2 Plugin client (`index.ts`): spawn on setup, handshake once, serialize
      calls through a promise chain, per-call timeout (recall 2-4s, store 5-8s),
      restart on child exit (max 3, then 5min dead window), `ready` promise that
      hooks await with a 1.5s cap; any failure → CLI fallback. Cold handshake
      measured at 9.8s, so the spawn happens in `setup()` (editor start), never
      inside a prompt hook.
- [x] T3.3 Wire hooks: briefing (3 recalls), per-prompt recall, autostore,
      throttled consolidate, and `/remember` go through the child;
      `AI_MEMORY_EMBED=off` remains only for the fallback path. Namespace passed
      per call (`namespace` arg).
- [x] T3.4 Verified by execution: warm recall p50 **17ms** (first call 237ms
      while the encoder warms), store 19ms, and a row stored through the child is
      the top hit on the very next recall — vectors exist at write time.
      Paraphrase probe ("how does he feel about long planning documents?")
      returns `user.collab_style` (0.687) through the child while the FTS-only
      path does not. Prod `doctor facts`: 0 conflicts, 0 dead fts/vec rows.
      Suite: 69 passed on both hash and ST.
- [x] T3.5 Docs: README plugin section, skill note (extra `ai-memory-mcp`
      children are expected), this plan updated with measured numbers.
      Rollback = flip the plugin back to `cli()` only.

Cost note: one child per OpenCode server means 4 ST processes on this box (2
MCP servers + 2 plugin children), ~3.4GB RSS nominal, ~9GB still available.
Accepted: recall quality on the hot path is worth it, and nothing new to
supervise.

Acceptance criteria:
1. [x] `tests/test_mcp_stdio.py` green in the normal suite (hash + ST gate).
2. [x] Hook recall for a paraphrase query returns the semantic match.
3. [x] Hook writes have vec rows at write time; worker backfill reports 0 missing.
4. [ ] Child death (kill -9) does not break prompts: fallback injection still
       fires. (Fallback path is the old, already-verified CLI code; still wants a
       deliberate kill test in a live session.)
5. [x] No new service, no new port, no new secret.

## Track 4 — provenance and evidence relationships (exploratory, incremental)

Goal: move from source IDs embedded in fact rows toward inspectable,
versioned evidence relationships, without turning semantic similarity into
automatic truth and without retaining raw episodes indefinitely.

### T4.0 Baseline (measured before behavior changes)

- [x] Hash full suite: **69 passed** before Track 4 changes.
- [x] ST retrieval fixture: **11/11 at recall@3** before Track 4 changes.
- [x] Production snapshot, read-only: 117 episodes, 107 facts (101 active, 6
      superseded), 72 procedures; `doctor facts` found 0 cross-key pairs at
      sim ≥ 0.85, 0 same-key dupes, 0 dead FTS/vec slots, and 0 missing active
      vectors. This is a snapshot, not proof that no semantic conflicts exist.
- [x] Provenance snapshot: 18/107 facts had `source_episodes` (19 source IDs);
      all 19 resolved to active episodes. `source_episodes` currently means
      provenance only—not that a source supports or contradicts the fact.
- [x] Database file was 5,668,864 bytes at measurement. WAL size is transient;
      future growth comparisons must use a consistent checkpoint/measurement
      procedure and include sidecars where applicable.
- [x] Added read-only `doctor evidence` audit for linked/unlinked facts, active,
      trashed, missing and cross-namespace episode references, and malformed
      source lists. No write-path, recall, or vacuum behavior changed.
- [x] Full suite after T4.0 addition: **72 passed** with both `hash` and `st`.
- [x] CLI, MCP stdio, and HTTP paths exercised; production audit remained
      read-only and reported 18/107 facts with provenance, 19 active source
      references, 0 missing, 0 trashed, 0 cross-namespace, 0 malformed.

### Sequence and gates

1. **T4.1 Lifecycle invariants and measurements** — [x] implemented.
   Soft-delete retains source IDs in the 30-day restore window; restore makes
   them active again. Episode vacuum and permanent trash purge remove source IDs
   from active and trashed fact snapshots. Export writes only references to
   active same-namespace episodes without mutating the live DB; import prunes
   unresolved or cross-namespace IDs from imported facts. Malformed source lists
   remain visible to `doctor evidence`. Tests cover these cases.
- [x] T4.1 full suite: **78 passed** with both `hash` and `st`.
2. **T4.2 Typed evidence links** — [x] implemented.
   Added normalized `fact_evidence` and `fact_relations` tables with explicit
   relation types, context, assertion source, timestamp, namespace, and endpoint
   indexes. Migration v1 backfills `source_episodes` only as `derived_from` and
   `superseded_by` as directed new→old `supersedes`; v2 adds/backfills namespace
   for existing v1 edge tables. Legacy columns remain. Store paths dual-write
   provenance/supersession edges; owner supersede rejects cross-namespace facts.
   Lifecycle cleanup, export/import filtering, and `doctor evidence` cover typed
   endpoints. No confidence scores, evaluator judgments, or default-recall
   traversal yet.
   Production-copy gate: 119 episodes, 109 facts, and 72 procedures unchanged;
   vector counts unchanged; expected/actual backfill both 19 `derived_from` and
   8 `supersedes` edges; migration versions `[1, 2]`; zero missing endpoints;
   SQLite integrity check `ok`.
   Gate: migration idempotence, legacy import, namespace/lifecycle handling,
   and fixtures pass under both embedders.
- [x] T4.2 full suite: **86 passed** with both `hash` and `st`.
- [x] v2 deployed after online-copy validation; MCP reconnected. Live audit:
      migration versions `[1, 2]`, 19 typed provenance edges, 8 supersession
      edges, 0 missing endpoints, 0 cross-namespace edges; SQLite integrity `ok`.
3. **T4.3 Explain and reverse traversal** — [x] implemented.
   Added SDK/CLI/MCP `explain_fact`: namespace-scoped, one-hop evidence and
   version links in both directions, preserving relation/context/asserted_by.
   Per-section limit is 1–25 (default 5); large text/value fields are clipped
   and flagged. Soft-deleted endpoints stay hidden; retained superseded facts
   remain explainable. Evaluator disagreement stays visible; no winner is
   selected. Default recall is unchanged. Gate: seeded support/counterexample,
   version-direction, namespace, soft-delete, truncation, CLI/MCP/HTTP, and
   existing recall fixtures pass.
   Full suite after T4.3: **89 passed** with both `hash` and `st`.
4. **T4.4 Conflict-aware consolidation** — [x] measured and policy made
    conservative. Added hand-labeled challenge fixture and replay harness; see
    `scripts/conflict_eval.py` and `docs/measurements/cross-key-supersede.md`.
    The ST challenge set found 1 false supersede among 7 coexist cases and missed
    all 3 explicit cross-key revisions at the old 0.88 threshold. The threshold
    sweep has no good operating point: lowering it recovers revisions but sharply
    increases false supersedes. At the diagnostic threshold 0.85, candidate
    review had 2/3 positive recall and 2/7 false candidates. Cross-key writes now
    preserve both facts; `doctor facts` reports candidates and `supersede` is the
    owner verdict. Same-key corrections remain automatic. Hash fallback found
    none of the positive candidates. The 10-case synthetic challenge set is a
    safety fixture, not a population estimate; expand it with reviewed real
    examples before claiming general precision/recall. After reload, production
    `doctor facts` still found 0 active candidates at sim ≥ 0.85. Full suite:
    **89 passed** with both `hash` and `st`.
5. **T4.5 Evidence assessments and competing hypotheses** — only after typed
   links work, represent classification confidence separately from evidence
   weight, preserve evaluator disagreement and context, and defer unresolved
   claims rather than forcing consensus.
6. **T4.6 Generalization evaluation** — test held-out unfamiliar scenarios
   with isolated memory-on/off runs. Improvement means better outcomes and
   calibrated uncertainty on novel cases, not merely greater consistency with
   stored rules.

### Retention constraint

Vacuum remains necessary to bound database growth. Track 4 does not make raw
episodes append-only forever. Every relationship feature must define how it
behaves when source data is soft-deleted, restored, permanently forgotten, or
vacuumed. Retention should be bounded and measured; `forget` remains
authoritative. Soft-delete preserves links during the restore window; restore
reactivates them. Permanent purge and age-based episode vacuum remove links from
both active facts and restorable fact snapshots. Export omits links to trashed
or cross-namespace episodes; import prunes unresolved links. Do not retain a
source episode solely to keep a graph edge alive.

## Deferred (decided, not now)

- Embedder upgrade: user has a candidate in mind; park until Track 3 lands.
- Namespace auto-routing by content.
- LLM hook provider rename: keep `openai` provider + document base-URL knob
  pointing at llamacpp; do not implement `ollama` provider theory on this box.
- T1.4 staleness weighting and T2.6 procedure eval (both need bigger fixtures).

## Test & verification protocol

- Fast loop: `AI_MEMORY_EMBED=hash uv run pytest -q`; final gate: ST embedder.
- Every behavior change gets a fixture test; backfills verified on a COPY of
  memory.db first (backup --keep exists; daily 02:00 cron live).
- Never run destructive phases against prod before the copy run diff looks right.
- MCP changes: reload with `scripts/mcp-reload.sh`, then verify
  `GET /api/mcp` says `connected` and the tool catalog still lists ai-memory.
