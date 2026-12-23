# OpenCode plugin for ai-memory

Gives OpenCode automatic long-term memory without the model remembering to call
tools: a session briefing on the first model call, task-relevant recall on every
prompt, auto-capture on idle/compaction, and `/remember` `/recall` `/forget`
`/stats` `/consolidate` commands.

## How it talks to ai-memory

Two paths, in order of preference:

1. **Hot path** — one long-lived `ai-memory-mcp` child over stdio with
   `AI_MEMORY_EMBED=st`, shared by every plugin instance in the OpenCode
   server process (setup runs per location; a refcounted module-level
   singleton keyed by project/DB means one embedder per server, not one per
   location). Spawn is lazy: the child starts on first recall/store and
   early calls race it against the CLI fallback, so setup-only/ephemeral
   instances never pay the ~10s model load. Once warm, hooks get semantic
   recall in ~17ms and writes land with real vectors immediately. The child
   is owned by the plugin: it dies with OpenCode, and there is no service,
   port, or secret to manage.
2. **Fallback** — if the child is dead or still warming, hooks shell out to the
   `ai-memory` CLI with `AI_MEMORY_EMBED=off` (FTS + importance only, text-only
   writes that the consolidation worker backfills later). A broken child
   degrades recall quality; it never breaks prompts. Long texts (>512 chars)
   are chunk-mean-pooled by the ST embedder (v0.9.8) so their tails stay in
   the vector instead of hitting MiniLM's 256-wordpiece truncation;
   `memory_reembed_long_vecs` repairs pre-v0.9.8 slots.

Do not run this path with `AI_MEMORY_EMBED=hash`: hash vectors are not
comparable with the `st` vectors in the index (cosine ~0) and silently poison
recall.

## Install

```bash
./install.sh          # copies index.ts + skills/ai-memory/SKILL.md into place
```

The skill's repo copy (`skills/ai-memory/SKILL.md`) is the source of truth;
`install.sh` syncs it to `~/.config/opencode/skills/ai-memory/`.

`install.sh` installs `@opencode/plugin` into the plugin directory if needed.
OpenCode reloads plugins on file change; no restart required.

## Configuration (environment)

| Variable | Default | Meaning |
| --- | --- | --- |
| `AI_MEMORY_PROJECT` | `~/ai-memory` | checkout used for `uv run ai-memory-mcp` |
| `AI_MEMORY_DB` | `$AI_MEMORY_PROJECT/memory.db` | database file |
| `AI_MEMORY_UV` | first `uv` found on disk | uv binary |
| `AI_MEMORY_EMBED` | `st` (hot path) / `off` (fallback) | embedder, forced per path |
| `AI_MEMORY_PLUGIN_MCP` | `on` | `off` = never spawn the child, CLI fallback only |
| `AI_MEMORY_HOOK_TRACE` | `/tmp/ai-memory-hook.log` | JSONL hook trace (latency, source, errors) |

Set these in the environment OpenCode inherits (shell profile or the `environment`
block of your `opencode.json`).

## Injection gates

Briefing (once per session) and the per-prompt hook are gated in Python
(`memory_recall` relevance params); explicit `/recall` is ungated and the
model's own tool calls are unaffected.

- **Briefing:** `vec_sim >= 0.30 OR lex >= 0.40` (Step 9 sweep).
- **Per-prompt hook (v0.9.7.1):** combined `0.6*vec + 0.4*lex >= 0.50`
  (`min_combined`). The OR gate fired on most casual prompts live (vec
  0.30 admits nearest neighbors in a single-domain corpus; lex alone
  admits vec=0 token noise) — silence beats confident noise. Prod sweep:
  known bench 11/12 kept, novel 0/5, should-be-silent ambient 0/10.
- Gated recall excludes auto-capture episodes (`Session ses_… user
  asked:` / compaction summaries), which verbatim self-match; ungated
  recall still finds them.
- Query cleanup lives in the SDK: segment-max embedding (per
  sentence/clause vectors, per-hit max vec_sim, head/tail windows for
  long single sentences), content-first FTS tokens, and — in this
  plugin — previous-prompt context prepended for fragmentary follow-ups
  ("explain this", "do it"). No special user syntax (arrows etc.) is
  needed or used.
- Injected lines carry `(vec=… lex=…)`; the trace logs `silent` outcomes
  as well as `injected` (with per-hit vec/lex/combined), so gate quality
  is tunable from live prompts.
- CLI fallback embeds off (vec=0), so it can never pass the combined
  prompt gate: cold-start prompts inject nothing rather than lex-only
  noise. The warm MCP child is the norm within seconds.

## Namespaces

The namespace is derived from the working directory (`/home/llm` → `default`,
`/home/llm/work/foo` → `foo`), overridable with the `namespace` plugin option.
Briefing, recall, writes, and auto-capture all use it.

## Trace

Every hook appends one JSON line to the trace file:

```json
{"t":1792949070314,"hook":"prompt","outcome":"injected","chars":3639,"ms":1792,"src":"mcp","frag":false,"gate":[{"store":"fact","vec":0.63,"lex":0.43,"comb":0.55}]}
{"t":1792949071000,"hook":"prompt","outcome":"silent","src":"mcp","frag":false,"chars":42}
{"t":1792948838142,"hook":"mcp","outcome":"ready","tools":15}
```

`src` tells you which path served the hook. `mcp ready` after a reload means the
warm child handshook successfully.

## Tests

```bash
npm install   # once, for @opencode/plugin types/runtime
npm test      # node --test test/plugin.test.mjs (fake ctx, no ST child, no DB)
```

Covers: plugin shape, singleton child sharing/refcounting across setups,
briefing marks session briefed even on empty recall, prompt hook skips
synthetic prompts and replays of its own injection, command registration.

## Caveats

- The plugin targets the OpenCode plugin API v2 (`@opencode/plugin` ^2.0.22):
  `ctx.session.hook`, `ctx.command.transform`, `ctx.storage`, `ctx.event`.
  Hook names are not part of ai-memory, so a major OpenCode plugin API change
  breaks this file, not the server.
- One plugin child per OpenCode server process (~850MB RSS with the ST model),
  shared across location instances via a refcounted singleton. Running several
  OpenCode servers means several children; that is expected. (The MCP server
  in `opencode.json` spawns its own per-location children — that duplication
  is OpenCode-side and not something the plugin can reclaim.)
- Session-idle auto-capture depends on the host event-bus delivery shape,
  which the plugin unwraps defensively and traces (`autostore:loop-started`,
  `event:seen` with type/keys in the hook trace). If auto-capture ever goes
  silent again, the trace shows the delivered shape instead of nothing.
- The child is restarted at most 3 times, then the plugin waits 5 minutes before
  trying again (a crash loop must not respawn a model loader forever).
- Writes from the hot path and the MCP server configured in `opencode.json` both
  go to the same SQLite file (WAL); keep both on the same `AI_MEMORY_EMBED`.
- When registering the MCP server directly in `opencode.json`, set
  `"protocol": "legacy"` on that server entry. The ST embedder takes ~10s to
  load, and OpenCode's 2026-07-28 `server/discover` probe can time out first;
  the server is left in modern mode while OpenCode falls back to `initialize`,
  and the connection fails with "the initialize handshake is not accepted".
  `legacy` skips the probe.
