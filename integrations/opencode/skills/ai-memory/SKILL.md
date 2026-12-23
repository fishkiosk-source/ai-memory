---
name: AI Memory
description: Persistent cross-session memory via ai-memory MCP (20 tools: store/recall/recent/temporal, forget/restore, supersede, doctor audits, assessments, export/import). Load at session start, whenever the user says remember/recall/forget, asks about preferences/project history/prior decisions, or before coding in a project dir.
---

# AI Memory — how to use it (rewritten 2026-12-17 against live v0.9.4; gate section updated 2026-12-18 for v0.9.7.1; tool list updated 2026-12-23 for v0.9.8)

Tools (prefix `ai-memory_`):
- Core: `memory_store`, `memory_recall`, `memory_recent` (last N working notes),
  `memory_temporal` (now + today + recent activity), `memory_consolidate`,
  `memory_stats`, `memory_explain_fact` (a fact's source episodes + neighbor versions)
- Lifecycle: `memory_forget` (soft-delete, 30d grace), `memory_restore`,
  `memory_supersede(old_ref_id, new_ref_id)`, `memory_doctor_facts`,
  `memory_doctor_evidence`, `memory_backfill_vecs`, `memory_reembed_long_vecs`,
  `memory_maintenance`, `memory_vacuum`
- Links: `memory_assess`, `memory_list_assessments` (typed-link verdicts; competing
  evaluators coexist, confidence ≠ weight)
- Portability: `memory_export(path)`, `memory_import(path)` (vectors recomputed on import)

Deep references when changing the system itself: `/home/llm/ai-memory/README.md`
(tools, ranking, conflict policy, doctor) and `architecture.md`.

## Namespaces — the #1 footgun

The plugin derives the session namespace from the **directory slug**
(`/home/llm` → `default`, `/home/llm/ai-memory` → `ai-memory`,
`~/.config/opencode` → `opencode`), but manual MCP calls default to `default`
unless you pass `namespace=`. **Read the ns from the briefing / injected
`[Relevant memory ns=...]` header and pass it explicitly** in manual
recall/store calls, or you silently read/write a different silo.

## What the plugin already does (don't redo it manually)

- First model call: gated briefing (profile / decisions / procedures recalls,
  gate: `vec_sim >= 0.30 OR lex >= 0.40`).
- Every prompt: gated recall injected as `[Relevant memory ns=...]`
  (gate since v0.9.7.1: combined `0.6·vec + 0.4·lex >= 0.50`, silence-first —
  no match, no injection). Recall embeds per sentence/clause segment and
  takes the per-hit max vec_sim (segment-max), uses content-first FTS tokens
  (entity/path/code tokens prioritized), prepends the previous prompt for
  fragmentary follow-ups, and gated recall excludes auto-captured prompt
  episodes. Injected lines show `(vec=… lex=…)`; every gate decision is
  traced (`injected`/`silent`) in `/tmp/ai-memory-hook.log`. The CLI
  fallback embeds off (vec=0) so it can never pass the combined gate —
  cold-start prompts inject nothing by design.
- Turn end: auto-captures the last user prompt as an episode (90s debounce)
  and auto-consolidates at most once per 10 min per namespace.
- Commands: `/remember`, `/recall`, `/forget`, `/stats`, `/consolidate`.
- Warm ST child: one shared `ai-memory-mcp` (~10s cold load, ~50ms warm
  recall), lazy-spawned; early calls fall back to CLI `AI_MEMORY_EMBED=off`
  (FTS-only, text-only writes the worker backfills). Expect several
  `ai-memory-mcp` processes at ~850–950MB RSS each (plugin child + OpenCode's
  own per-location servers) — normal, do not kill them. The old
  spawn-a-child-per-session bug is fixed (refcounted singleton child): the
  process count should be stable; steady growth would be a regression.
- **Never run anything against the prod DB with `AI_MEMORY_EMBED=hash`**:
  hash vectors are incomparable with the ST vectors in the shared index
  (cosine ~0) and silently poison recall (bit us in v0.9.2). `hash` is for
  temp/test DBs only; the one-provider vec space is ST 384d.

## Session start (if no briefing is present in context)

1. `memory_recall("user profile and preferences", k=5, namespace=<session ns>)`
2. `memory_recall("<current task topic>", k=5, namespace=...)`
3. After a compaction or when context feels thin: `memory_recent(limit=10)`
   and `memory_temporal(hours=24)` reconstruct "what just happened".
4. Project docs / `.opencode` skills win over memory on contradiction —
   and store the discrepancy as an episode so it stops recurring.

## During work — what to store (manual episodes are the valuable ones)

The plugin auto-captures only your raw prompt fragment; a manual episode is
what future sessions actually retrieve well. Store after: decisions with
rationale, nontrivial error→fix, verified measurements/numbers, file paths,
commit hashes, dates — self-contained text a stranger session can use cold.

- `kind="episode"` (default): raw events. Give it a topic `key`
  (e.g. `entity="project", key="litert-shutdown-decision"`) so it's findable.
- `kind="fact"`, `entity` + `key`: distilled durable knowledge
  (`entity="user"` prefs, `"project"` stack/commands/state, `"decisions"`).
  Same `(entity, key, ns)` auto-reinforces or supersedes.
- `kind="procedure"`, `key="<trigger>"`: repeatable runbooks. Shortcut:
  prefix text `proc: trigger -> steps`.
- Correcting an existing fact? Store the new fact, then
  `memory_supersede(old_ref_id, new_ref_id)` — that evicts the old row's
  index slots so recall can't resurrect it. Don't just add a contradicting row.
- `importance`: defaults per kind are fine; 0.8–1.0 only for identity facts
  and explicit "remember this".
- **Never store secrets, tokens, passwords, or `service.json` contents.**
  If the user shares one, acknowledge and deliberately do NOT store it.
- Skip transient noise (one-off command output, intermediate states) —
  auto-capture is already noisy enough.

## Recall — using it well

- Explicit `memory_recall` is ungated; pass `min_vec_sim`/`min_lex`/
  `min_combined` (combined `0.6·vec+0.4·lex`) only for ambient/noise-sensitive
  consumers. `since`/`until` are epoch bounds.
- Ranking is hybrid: `0.45·vec + 0.30·lex + 0.15·importance + 0.05·recency + 0.05·freq`.
  Hits carry `meta.vec_sim` / `meta.lex` (relevance separate from the blended
  score) and freshness (`last_checked`, access counts); fact hits may carry
  supports/contradicts assessments. Read them before trusting a hit.
- Misses: retry with synonyms/shorter query, check you're in the right
  namespace, try `memory_recent`. Exact-symbol lookups belong to grep/docsearch.
- **Verify load-bearing recalled facts live** (system state, files, docs)
  before acting on them — memory can be stale; `memory_doctor_facts` is the
  read-only audit when conflicts/dupes/dead slots are suspected.

## Session end

- Store a 2–3 sentence episode: what was done, decided, measured (with numbers).
- `memory_consolidate(limit=50)` (the plugin throttles its own run every
  10 min; a manual one at the end catches the latest episodes).
- Supersede any facts you corrected along the way.

## Maintenance & safety

- `memory_forget` is soft-delete (30d restore grace); `memory_vacuum` truly
  deletes old low-importance rows — deliberate acts only.
- After any `AI_MEMORY_EMBED=off` writes, vectors backfill via the worker;
  `memory_backfill_vecs` forces it now.
- Long texts (>512 chars) are chunk-mean-pooled by the ST embedder (v0.9.8) —
  no truncation loss. `memory_reembed_long_vecs` repairs any pre-v0.9.8
  truncated slots; doctor `long_values` is now an advisory split signal.
- Working in the ai-memory repo: quick checks = system `python3` +
  `PYTHONPATH=src` (never `uv add` for one-offs — it relocks the project);
  full suite = `AI_MEMORY_EMBED=st uv run pytest -q`.

## If the MCP tools are missing ("server failed")

OpenCode does not retry an MCP server after its stdio child exits; the connection
stays `failed` until reconnected. Never `kill` ai-memory-mcp by hand — run:

```bash
/home/llm/ai-memory/scripts/mcp-reload.sh            # kill children + reconnect
/home/llm/ai-memory/scripts/mcp-reload.sh --no-kill  # reconnect only
```

Check with `curl -s -u "opencode:$OPENCODE_SERVER_PASSWORD" localhost:4096/api/mcp`.
A reconnect is async; `pending` for ~10–20s (ST cold load) is normal.

If the error is `the initialize handshake is not accepted` (protocol 2026-07-28),
the MCP entry in `opencode.json` is missing `"protocol": "legacy"` (present as of
2026-12-17). The ST embedder's ~10s startup can beat OpenCode's discover probe,
leaving the server in modern mode while OpenCode sends a legacy `initialize`.
Fix the config, don't reload in a loop.

## Gotchas worth remembering

- Auto-capture stores prompts, not answers — never rely on it for decisions/numbers.
- `memory_recall` logs an access per hit (freq boost saturates ~20) — repeated
  probing of one topic inflates its ranking slightly; that's by design.
- Facts from consolidation carry source-episode provenance (`memory_explain_fact`);
  source ≠ support — use assessments for verdicts, doctor for audits.
