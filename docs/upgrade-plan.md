# ai-memory upgrade plan — bit by bit

Started 2026-12-10, after v0.9.5. Companion to `docs/plan.md` (plan of
record, rev 5) — this file is the working queue distilled from the
2026-12-10 audit. Work one step at a time; tick the box and date it when
the step's verify line passes. Mark `DECISION` steps for Sam before
starting them.

## Ground rules (every step)

- One step per session. Small diff. No step bundles a data change with a
  code change.
- Probe prod data on a copy first (`cp memory.db /tmp/opencode/...`).
  Never experiment against the live DB. Backup before any prod write.
- ST measurements run in the venv: `/home/llm/.local/bin/uv run python`.
  System `python3` has no `sentence_transformers` and the SDK silently
  fails closed to text-only — results look plausible and are wrong.
- Verify line per step: `AI_MEMORY_EMBED=hash uv run pytest -q` and
  `AI_MEMORY_EMBED=st uv run pytest -q`, `scripts/bench_rank.py` not
  worse, `doctor facts` clean or explained. Baseline at plan start:
  97 passed both providers, bench ST top-1 11/13 MRR 0.910.
- Conservative conflict policy stays (T4.4): similarity never
  auto-supersedes across keys. Owner verdict via `supersede` only.
- Never bare-kill `ai-memory-mcp`; reload with `scripts/mcp-reload.sh`.
- No new services, no new ports (existing constraint).

## Step 0 — Land the audit fixes (built, uncommitted)

Measured motivation (prod copy, true ST): 31/116 active facts repeat an
`entity.key =` prefix in the value, 5 keys repeat the entity
(`user.user.name`, `project.project.bot-status`); cross-store duplicate
sentences (fact + its episode) burn top-k slots.

- [x] Built 2026-12-10: `store.py` (fact key/value normalization at
      write), `recall.py` (clean rendering of legacy rows + cross-store
      trigram dedupe at selection, fact-vs-fact preserved), `doctor.py`
      (`prefixed_values`/`prefixed_keys` report), `explain.py` (clean
      display), 4 new tests. 97 passed on hash and ST.
- [ ] Release deferred to Step 8 (Sam, 2026-12-10: do the fixes and the
      rest of the steps first, then update to v0.9.6 and release).
      Note: MCP children restarted 2026-12-10 19:11 already import the
      new src code; older session-bound children still run old code
      until the Step 8 reload.
- Verify: before/after on 12 prod queries under ST — cross-store dup
  pairs ≥0.5 went 3 → 0. Done when CI green and live recall renders
  `user.name = Sam...` clean.

## Step 1 — SKIPPED 2026-12-10 (Sam: Otto is retired, not in use)

The bot-status duplicate (`project.bot-status` vs
`project.project.bot-status`, sim 0.9682) stays as-is: harmless,
doctor-flagged, and the content is retired history. No supersede
verdict, no cleanup.
- Note: the other 30 prefixed DB rows stay as-is on purpose — read-time
  cleaning handles them, and rewriting values in place would fork the
  FTS/vec indexes. Revisit only if doctor noise ever matters.

## Step 2 — DECISION: rework `(part N)` procedure mining

Measured: 68/88 procedures are session-wrap fragments ("(part N)"
items) with mid-sentence triggers; 0/68 were ever reused (`uses` stuck
at 1), vs 13/20 non-wrap procedures reused. They are episode shards
mislabeled as procedures and they surface in recall.

- [x] Picked (B) mine only imperative-looking items (Sam delegated the
      choice 2026-12-10 with "do the rest of steps"). Rationale: A
      loses genuinely imperative parenthetical lists; C keeps the
      pollution with prettier triggers.
- [x] Replay over a prod copy before any code change (2026-12-10):
      20 episodes carry paren wraps, 69 items; A=69 rows, B=1 row
      (a false positive, "Added the missing reaper..."), C=69 rows.
- [x] Implemented `_is_imperative_item` in `consolidator.extract`;
      narrative wraps fall through to the other patterns. Replay with
      the new code: paren-part procs 69 → 1, other procs unchanged (19).
      `test_extract_multi` updated (narrative wrap mines none,
      imperative wrap mines parts). 98 passed hash.
- Existing 68 rows stay untouched (no deletes); recall dedupe from
  Step 0 already cuts some of their noise.

## Step 3 — Wire clock temporal meta into recall hits

`clock.summarize_hit` / `_is_stale` / `last_accessed_before` exist and
are only exercised by tests. Recall hits carry no sense of age, so
staleness (old T1.4) is invisible even though the data is there.

- [x] Added additive meta per hit in `SDK.recall`: `added`,
      `last_checked`, `access_count`, `stale` — computed from the
      access log *before* this call logs its own accesses (2026-12-10).
- [x] Plugin verified safe: `integrations/opencode/index.ts` Hit type
      is `{ref_id, store, text, score}`, `fmtHits` reads text only;
      CLI recall prints score/store/text only.
- Verify: new `test_recall_hits_carry_temporal_meta` (backdated row:
  first recall stale=True/access_count=0, second recall
  access_count=1, last_checked from the first call, stale=False).
  Spot latency on a temp DB: ~4ms p50 hash recall — the two extra
  indexed lookups per hit are noise next to embedding.
- Rollback: additive fields only — revert is dropping the meta keys.

## Step 4 — Prod-shaped recall bench (measurement, not test-chasing)

`bench_rank.py` uses clean short synthetic facts; prod failures are
long facts, duplicated content, and wrap fragments. Ranking changes
need a bench that looks like prod.

- [x] Built `scripts/bench_prod.py` (2026-12-10): 12 labeled real
      queries, sqlite-backup copy of prod, grades top-1/recall@3/MRR
      plus cross-store dup pairs in top-5. Defaults to ST and warns
      loudly if the embedder failed to load (the system-python trap).
- [x] Baseline recorded 2026-12-10 (with Step 0+2 code, ST):
      top-1 10/12, recall@3 11/12, MRR 0.875, dup_pairs_top5=0.
      Known miss: "when do ai-memory backups run daily" wants "02:00"
      — the answer exists deep in episodes but not in top-3; content
      gap, not a ranking change to chase. This bench is the gate for
      any future ranking/weight change (including T1.4 if it returns).

## Step 5 — Investigate only: provenance for direct fact stores

96/116 active facts have no source episodes; `explain_fact` is empty
for them. Consolidator-mined facts have sources; direct MCP/CLI fact
stores do not.

- [x] Decision 2026-12-10: **(A) do nothing.** Direct facts are
      statements asserted by the caller, not derivations from an
      episode; manufacturing a source episode (B) doubles rows and
      reopens the duplicate problem Step 0 fixed, and an optional
      param (C) has no caller — the plugin's `/remember` stores text
      with no episode id in hand. Consolidator-derived facts already
      carry provenance, which is where `explain_fact` earns its keep.
- Revisit trigger: a real task blocked by "why do we believe X?" on a
  direct fact. Until then this stays closed.

## Step 6 — T4.5 evidence assessments and competing hypotheses

From `docs/plan.md` rev 5, only after Steps 0–4. Represent link
classification confidence separately from evidence weight, preserve
evaluator disagreement, defer unresolved claims.

- [x] Smallest slice implemented 2026-12-10: new `fact_assessments`
      table (migration v3) keyed by (edge_kind, fact, other, relation,
      evaluator, context) — competing evaluators coexist, same
      evaluator+context replaces their own row. `confidence`
      (classification) and `weight` (evidential) are separate columns,
      validated [0,1]. API: `relations.add_assessment/list_assessments`,
      SDK `assess/list_assessments`, MCP `memory_assess` /
      `memory_list_assessments`, CLI `assess` / `list-assessments`.
      Surfaced read-only in `explain_fact` as a bounded `assessments`
      section (soft-deleted endpoints hidden); `doctor evidence`
      counts rows + orphans; purge paths delete assessments with
      their edges; export/import carry the table with endpoint
      pruning. No recall behavior change.
- Verify: migration on a prod copy → versions [1,2,3], integrity ok,
  assessments=0/orphans=0 before any write, assess→list→explain
  roundtrip on the copy works. Full-suite gate at Step 8.

## Step 7 — T4.6 generalization evaluation

Held-out unfamiliar scenarios, isolated memory-on/off runs. Improvement
means better outcomes and calibrated uncertainty on novel cases, not
consistency with stored rules. Design this only when Step 6 exists to
be measured.

- [x] Calibration slice (2026-12-10): measured known vs novel queries
      on a prod copy under ST — known top-1 scores 0.58-0.69 (bench
      mean 0.647), novel no-answer queries 0.29-0.51 (mean 0.375),
      overlapping at the top end ("Sam's favorite cryptocurrency
      wallet seed phrase" -> `user.name = Sam`, 0.508). Recall never
      abstains. Smallest justified change: hits now carry
      `vec_sim`/`lex` components in meta (ranking unchanged,
      additive), and `bench_prod.py` gained a NOVEL section printing
      score + components per novel query. Nonsense queries separate
      better on components (vec_sim 0.18, lex 0.0) than blended score.
- [ ] Deferred: full memory-on/off LLM outcome runs. That is an agent
      harness experiment (same tasks with/without briefing), not a
      code slice for this repo. Revisit when a task harness exists;
      the calibration data above is its baseline.
- Not built: any abstention threshold in SDK/plugin. Consumers now
  have the components to implement one with bench data; a threshold
  picked without a consumer requirement would be guessing.

## Step 8 — Release v0.9.6 (after Steps 0 and 2–7)

- [x] Version bumped to 0.9.6 in `pyproject.toml` before tagging,
      `uv sync` done (`uv pip show ai-memory` → 0.9.6). Full suite:
      103 passed hash and ST. `bench_rank` unchanged (ST 11/13,
      hash 10/13 top-1); `bench_prod` top-1 10/12, MRR 0.875,
      dup_pairs_top5=0, known/novel top-1 means 0.647/0.375.
      Doctor gate on a prod copy: dead/missing vec 0, conflicts=1
      (bot-status, Step 1 skipped by Sam), prefixed 31 values / 5 keys.
- [x] Committed `489305a`, pushed main, tagged `v0.9.6` (CI run
      48628356392 green), GitHub release published last:
      https://github.com/fishkiosk-source/ai-memory/releases/tag/v0.9.6
- [x] MCP reloaded via `scripts/mcp-reload.sh` (connected; catalog
      gained `memory_assess`/`memory_list_assessments`). Live proof:
      `doctor_facts` returns `prefixed_values` (31) / `prefixed_keys`
      (5); recall renders `user.name = Sam...` clean with
      `vec_sim`/`lex` + temporal meta coexisting; prod DB migrations
      [1,2,3], integrity ok (v3 applied by the reloaded server).
- Done 2026-12-10. Steps 0, 2-7 complete; Step 1 skipped (Sam);
  Step 7 full memory-on/off runs deferred as a harness experiment.

## Deferred (decided, not now)

- T1.4 staleness weighting in ranking — after Steps 3+4 give real data.
- Embedder upgrade — Sam has a candidate in mind; parked.
- Namespace auto-routing by content.
- LLM-assisted extraction — rules yield was sufficient.

## Session loop

1. Pick next unticked step (respect DECISION gates).
2. Copy DB, measure current state, write the number down here.
3. Smallest change that addresses it. Tests with the change.
4. Verify line (hash + ST suite, bench, doctor).
5. Tick + date the box, note the measured result, store an episode
   to memory (`memory_store`), consolidate at session end.
