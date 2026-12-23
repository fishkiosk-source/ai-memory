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

## Next queue — 2026-12-10 ideas (Steps 9-15)

Sam approved this queue 2026-12-10 ("get to work"). Same ground rules
and verify line as above. Release as v0.9.7 after the queue, if gates
pass. Each step measures on a prod copy before building anything.

### Step 9 — Relevance gate for automated briefing injection

Motivation: the plugin injects top-3 hits into every prompt; novel
queries return confident noise (known top-1 mean 0.647 vs novel 0.375,
worst novel 0.508 on an irrelevant short fact).

- [x] Measured first (2026-12-10, prod copy, ST): known relevant hits
      vec 0.35-0.83 / lex 0.43-0.84; novel top-3 hits mostly vec<0.3
      or lex<0.4. Anchor case found in `test_eval`: true paraphrase
      "what theme does user like?" -> dark mode has vec 0.325, lex 0.0,
      so X must be <=0.32. Chosen rule **vec_sim >= 0.30 OR lex >=
      0.40**: sweep keeps known relevant 11/11, novel survivors 15->3.
- [x] Implemented in Python (`recall`/`SDK.recall` `min_vec_sim`/
      `min_lex`, MCP `memory_recall` params, CLI `--min-vec-sim`/
      `--min-lex`; filtering inside selection so gated hits free slots).
      Plugin passes the gate only on automated paths (briefing +
      prompt hook); explicit `/recall` ungated. TS transpiles (bun
      build); live plugin copy == repo HEAD, deploys via install.sh
      at Step 15.
- Verify: `test_recall_relevance_gate` (lex channel, vec channel with
  zero overlap, impossible thresholds -> empty). Accepted risk:
  ambient-only false rejects (a relevant hit under both thresholds is
  dropped from injection; explicit recall still finds it).

### Step 10 — Assessment annotation on fact hits

- [x] `SDK.recall` fact hits touching supports/contradicts assessments
      gain `meta["assessments"] = {supports: n, contradicts: n}`
      (either-endpoint for relation kind; absent when none).
      Display-only; ranking unchanged; direct `recall.py` callers
      unaffected. Test: `test_recall_annotates_fact_assessment_counts`.

### Step 11 — Auto-link direct facts to the best existing episode

96/116 prod facts have no source; at least 21 contain an episode
verbatim. Variant of the rejected Step 5 idea that creates no rows:

- [x] Measured on a prod copy (2026-12-10, ST): best-episode cosine
      per sourceless fact — >=0.9: 2/96, >=0.85: 3/96, >=0.8: 6/96,
      >=0.7: 27/96. Eyeballs: the top 2 are verbatim duplicates
      (0.993, 0.971); the 0.853 case is a topical sibling episode, NOT
      a source — precision at 0.85 is 2/3 with 3% coverage. Timing
      flaw too: at fact-store time the session episode usually does
      not exist yet (auto-capture happens at idle), so store-time
      linking would mostly miss or mislink.
- [x] Decision: **do not build** auto-link. The measurement gate did
      its job. Revisit only as a one-off backfill for >=0.95 verbatim
      pairs if provenance gaps ever block a real task (2 facts today).

### Step 12 — Doctor flags: long values + suspect keys

- [x] `doctor facts` gains `long_values` (value >800 chars, with char
      counts, longest first) and `suspect_keys` (key >40 chars or >=4
      underscores). Report lines included; read-only.
- Verify: `test_doctor_flags_long_values_and_suspect_keys`. Prod copy
  counts 2026-12-10: long_values=38/116, suspect_keys=23 — samples are
  exactly the expected slug accidents (`stage_1_scarcityselection_...`,
  `recallforgetstatsconsolidate_...`). Guidance only; no rows changed.

### Step 13 — Cleanup pass for wrap-fragment procedures

68 `(part N)` fragment procedures remain from before Step 2.

- [x] Copy first (2026-12-10): 68 targets forgotten, procedures
      88->20 on the copy; `bench_prod` identical (top-1 10/12,
      MRR 0.875, dup 0, same single known miss). No regression.
- [x] Prod (2026-12-10): backup `memory.db.20261210-193802-050143.bak`
      (--keep 14), then batch-forgot 71 wrap procedures (68 + 3 mined
      since the audit) into trash (30d restore window). Procedures
      now 22, wrap remaining 0. `bench_prod` on prod after cleanup:
      unchanged 10/12, MRR 0.875, dup_pairs_top5=0.

### Step 14 — Consolidator entity/version extractors

Root cause of hand-stored long facts and garbage keys: `ATTR_RE` only
understands "my X is Y", while session text says "Sam prefers...",
"ai-memory is v0.9.6", "harness2 uses...".

- [x] Replay over prod episodes on a copy (2026-12-10), net-new vs
      current `extract()` only: `<name> is vX.Y.Z` = 0 hits;
      bare `<name> vX.Y.Z` = 24 hits / 20 unique but precision fails
      samples (`a_version`, verb-captured names, historical-version
      churn through 11 superseded facts on backfill); release-framed
      variant = 0. Preference patterns (sentence-initial, anywhere
      Sam/User, possessive favorite) = 0 hits across three phrasings —
      prod episodes simply do not contain preference statements;
      preferences already live as directly-stored facts.
- [x] Decision: **build nothing.** No pattern passed the clean-sample
      gate. Version facts that matter are already hand-stored with
      correct keys; a noisy extractor would recreate the garbage-key
      problem Step 12 now flags.

### Step 15 — Release v0.9.7

- [x] Full gates: 106 passed hash and ST; `bench_rank` unchanged
      (ST 11/13, hash 10/13); `bench_prod` 10/12 MRR 0.875 dup 0
      (known/novel top-1 means 0.636/0.375). Version bumped before
      tagging, commit `7eb88e6`, pushed, tagged `v0.9.7`, GitHub
      release published last, CI run 48631087724 green.
- [x] Plugin deployed via `install.sh` (live copy identical to repo);
      MCP reloaded and verified live: gate params serving (docs-vault
      gated recall keeps 3/3; the Sam-mention novel query still passes
      on genuinely high vec_sim — the known hard case from the sweep),
      doctor returns `long_values` (38) / `suspect_keys` (24).
- Done 2026-12-10. Queue complete: built Steps 9, 10, 12, 13;
  measured no-builds Steps 11, 14.

### Postscript — v0.9.7.1 ambient injection tuning (2026-12-18)

- Trigger: OpenCode v2.6 webui made per-prompt injection inspectable;
  the Step 9 OR gate (`vec>=0.30 OR lex>=0.40`) was visibly firing on
  casual prompts (7/10 should-be-silent in a prod-copy sweep; scores
  ~0.48-0.53 of blended noise), and auto-captured
  `Session ses_… user asked:` episodes were the top hit for the very
  prompts that spawned them (vec 0.55-0.61, lex 0.83-0.87).
- Fix (`d11d7ed`): `min_combined` gate (`0.6*vec+0.4*lex`) on
  recall/SDK/MCP/CLI; plugin prompt hook uses `>=0.50`, briefing keeps
  the OR gate, explicit recall ungated; gated recall excludes
  auto-capture episodes (`AUTO_CAPTURE_RE`).
- Tuning (`e145cb0`): segment-max embedding (`query_segments`/`qvecs`;
  head/tail windows for long single sentences), content-first FTS
  tokens (entity/path/code-like prioritized, deduped, cap 20),
  previous-prompt context for fragments in the plugin hook, `(vec=…
  lex=…)` on injected lines, `injected`/`silent` gate tracing.
- Measured on prod copy + session prompts: known bench 11/12 (only the
  fuzzy Sam-feelings paraphrase drops), novel 0/5, ambient 0/10 at
  sweep time (1/10 after a fact auto-consolidated from the tuning
  session itself — genuinely on-topic). Framed prompt ("ok lets try to
  mention something just for test what is ai-memory"): silent before
  segment-max, fires after (tail segment vec=0.665, combined 0.54).
  pytest 106 passed (hash), plugin tests 8/8, live MCP verified.
- Known tradeoff: embed-off CLI fallback (vec=0) can never pass the
  combined gate — cold-start prompts inject nothing by design.
- Release: version bumped to 0.9.7.1 before tagging per procedure
  (uv sync, 106 passed, doctor dead_vec/dead_fts = 0); docs + skill
  updated (Dec-17 installed skill rewrite restored to the repo copy,
  gate section updated); main pushed, tagged `v0.9.7.1` at `806124f`,
  GitHub release published last, CI run 50393071974 green.

### Postscript — v0.9.8 long-text embedding fix (2026-12-23)

- Trigger: doctor `long_values` was down to 9 on prod (from 38 at
  v0.9.7), all dense multi-topic facts. Measured before touching them:
  every one exceeds MiniLM's 256-wordpiece encode cap (265–451
  wordpieces at 848–1263 chars), so each stored vector silently dropped
  its tail — vec recall could not see tail content (FTS could). Same
  truncation on 83/302 episodes (>800 chars, max 2719).
- Fix: `STEmbedder.embed` sentence-packs texts over `CHUNK_CHARS`
  (512) into ≤512-char chunks (word-packing fallback for unpunctuated
  text), batch-encodes, mean-pools + renormalizes. One vector per row
  (a multi-vector scheme would break supersede/doctor/maintenance
  invariants in ≥6 files); short-text vectors byte-identical to before.
  Hash/Ollama embedders untouched (no truncation there).
- Repair path: `vecfill.reembed_long_vecs` + SDK
  `Memory.reembed_long_vecs()` + CLI `reembed-long-vecs` + MCP
  `memory_reembed_long_vecs`. Prod (backup
  `memory.db.20261223-133900-650850.bak` first): 165 episodes +
  70 facts + 1 procedure refreshed, 0 failed.
- Load-bearing companion bug, caught by verification (before/after
  tail sims identical on a prod copy): `db.vec_insert` used
  `INSERT OR REPLACE`, which vec0 rejects on existing ids (UNIQUE
  constraint on the PK) — swallowed by the bare except, so every
  same-id re-insert silently no-opped (fact reinforce vec refresh,
  procedure merge update, and the new reembed). Now delete-then-insert.
  Regression test asserts a poisoned slot actually gets replaced.
- Measured on prod copy (ST): tail-probe cosine up on all 9 long facts
  (agent-vis 0.247→0.662, needle-verified 0.604→0.761, …);
  `bench_prod` top-1 10/12 unchanged, recall@3 12/12, MRR
  0.875→0.903, dup_pairs_top5=0, novel mean 0.375→0.384. Hash suite
  112 passed. Doctor `long_values` wording updated: chunk-pooled
  multi-topic advisory (consider splitting), no longer "embeds weakly".
  The 9 facts were deliberately NOT split/truncated — content is dense
  and valuable; chunk-pooling keeps it fully retrievable.
- Release: version bumped to 0.9.8 before tagging (uv sync); MCP
  reloaded live and the new tool verified in-session; main pushed,
  tagged `v0.9.8`, GitHub release published last.

### Postscript — key hygiene + novel-query sweep (2026-12-23, unreleased)

- Suspect keys root-caused in `consolidator._slug`: punctuation stripped
  with `""` (merged tokens: `scarcity-selection`→`scarcityselection`,
  `/recall/forget`→one token), 6 words joined, then `[:40]` hard cut
  mid-word. Fix: `_fact_key()` — punctuation separates words, ≤4 whole
  words, ≤40 chars, never mid-word (ATTR/REMEMBER/DECIDED/FIX branches);
  `_slug` separator fixed for trigger fallbacks.
- Prod data: 43 slug keys renamed to short chosen keys (42 default ns
  + 1 opencode ns) via store-identical-value + supersede (values
  byte-identical, confidence/importance/sources preserved, old rows in
  supersede history). Doctor suspect_keys: 42→0 (default). Backup
  `memory.db.20261223-135933-916171.bak`. `bench_prod` identical
  before/after (top-1 10/12, MRR 0.903).
- Novel-query sweep (expanded set, ST, prod): 16 novel queries (incl.
  Sam-mention hard cases) at the prompt-hook gate `min_combined=0.50`:
  0/16 fire, max top combined 0.342. Ambient casual prompts: 0/10 fire
  at gates 0.50/0.45/0.40, max 0.350. Known bench: 10/12 fire, min
  firing 0.503; known misses are the documented fuzzy paraphrase
  (0.42) and a short fragment (0.484). Decision: gate stays at 0.50 —
  it sits in a wide empty band (negatives ≤0.35); lowering it to catch
  the 0.484 fragment would be tuning on 38 hand-made prompts.
  `scripts/bench_prod.py` NOVEL_CASES expanded 5→16 as regression guard.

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
