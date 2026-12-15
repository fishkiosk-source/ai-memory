---
name: AI Memory
description: Persistent cross-session memory via ai-memory MCP. Load at session start to recall user/project context, store durable facts during work, consolidate at session end.
---

# AI Memory (`ai-memory` MCP server, always configured globally)

Tools (prefix `ai-memory_`): `memory_store`, `memory_recall`, `memory_consolidate`,
`memory_forget`, `memory_restore` (30d undo), `memory_stats`, `memory_export`, `memory_import`, `memory_vacuum`,
`memory_maintenance`.

A global OpenCode plugin automates the lifecycle: the first model call of each
session gets a profile briefing injected into system instructions, and
`/remember <text>` saves + consolidates on demand. The manual protocol below is
backup for when the plugin is unavailable.

The plugin keeps **one warm `ai-memory-mcp` child per OpenCode server**
(`AI_MEMORY_EMBED=st`, shared across location instances via a refcounted
singleton, spawned lazily on first recall/store — early calls use the CLI
fallback until warm, ~850MB RSS, ~17ms recall). Those extra
`ai-memory-mcp` processes in `pgrep` are expected (plugin child + the MCP
server OpenCode spawns from `opencode.json`, per location) — do not kill
them, and do not confuse the two.
Fallback when the child dies: the plugin shells out to the CLI with
`AI_MEMORY_EMBED=off` (FTS-only recall, text-only writes).

## Session start (do this first if no briefing is present in context)

1. `memory_recall("user profile and preferences", k=5)`
2. `memory_recall("<current task topic>", k=5)` for task-relevant context.
3. If a `.opencode/skills` or project doc contradicts memory, project docs win for
   that session — store the discrepancy as an episode.

## During work — store what future sessions need

- `memory_store(text, kind="episode")` for raw events (decisions, errors+fixes).
- `memory_store(text, kind="fact", entity, key)` for distilled knowledge
  (`entity="user"` for prefs, `"project"` for stack/commands, `"decisions"`).
- `memory_store(text, kind="procedure", key="<trigger>")` for repeatable runbooks.
- High `importance` (0.8-1.0) only for explicit "remember this" / identity facts.
- **Never store secrets, tokens, or passwords.** If the user shares one, acknowledge
  and deliberately do NOT store it.

## Session end

- Store a 2-3 sentence episode summarizing what was done and decided.
- Call `memory_consolidate(limit=50)` so episodes distill into facts.

## Namespaces

Default namespace covers general memory. Use `namespace="work"` / `"personal"` /
`"<project>"` to isolate project context. Recall is namespace-scoped.

## If the MCP tools are missing ("server failed")

OpenCode does not retry an MCP server after its stdio child exits; the connection
stays `failed` until reconnected. Never `kill` ai-memory-mcp by hand — run:

```bash
/home/llm/ai-memory/scripts/mcp-reload.sh            # kill children + reconnect
/home/llm/ai-memory/scripts/mcp-reload.sh --no-kill  # reconnect only
```

Check with `curl -s -u "opencode:$OPENCODE_SERVER_PASSWORD" localhost:4096/api/mcp`.
A reconnect is async; `pending` for ~10-20s (ST cold load) is normal.

If the error is `the initialize handshake is not accepted` (protocol 2026-07-28),
the MCP entry in `opencode.json` is missing `"protocol": "legacy"`. The ST
embedder's ~10s startup can beat OpenCode's discover probe, leaving the server in
modern mode while OpenCode sends a legacy `initialize`. Fix the config, don't
reload in a loop.
