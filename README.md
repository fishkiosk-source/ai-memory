# ai-memory

[![ci](https://github.com/fishkiosk-source/ai-memory/actions/workflows/ci.yml/badge.svg)](https://github.com/fishkiosk-source/ai-memory/actions/workflows/ci.yml)

Long-term memory for AI agents that you own and can inspect. One SQLite file,
local embeddings, an MCP server, and a CLI. No cloud, no account, no vector
database to run.

Agents forget everything between sessions. This gives them a place to put what
they learned — preferences, decisions, runbooks — and a way to get the relevant
part back on the next prompt instead of re-reading a transcript.

- **Hybrid recall**: sqlite-vec cosine + FTS5 bm25 + importance + recency +
  frequency, fused into one score (`recall@3 = 1.0` on the 11-case fixture eval,
  top-1 11/13 on the padded ranking bench).
- **It forgets on purpose**: same-key writes supersede older values; similar
  cross-key facts stay visible for review instead of silently replacing one
  another; `forget` soft-deletes into a 30-day trash.
- **Consolidation worker**: episodes distill into facts and procedures with
  rules; an LLM hook is opt-in for the cases rules can't parse.
- **Auditable**: `doctor facts` checks conflicts, duplicate keys, and dead index
  slots; `doctor evidence` checks source-episode provenance and typed-edge
  integrity. Both are read-only. Nothing is hidden in a remote service.
- **Portable**: JSONL export/import, timestamped backups with retention,
  namespaces per project.
- **Embedder safety**: a failed embedding model fails closed (text-only rows)
  instead of writing incomparable vectors into an existing index.

Python 3.10+, SQLite, single-user scale (thousands of rows is the comfortable
range). See [`architecture.md`](architecture.md) for the design and
[`docs/plan.md`](docs/plan.md) for the roadmap and open items.

## Install

```bash
git clone https://github.com/fishkiosk-source/ai-memory
cd ai-memory
uv sync
```

`uv sync` installs the package plus `sentence-transformers` and `sqlite-vec`.
Offline or CPU-only box? Set `AI_MEMORY_EMBED=hash` to skip the model download;
recall quality drops (no paraphrase matching) but everything else works.

Embedders (`AI_MEMORY_EMBED`): `st` / `sentence-transformers` (all-MiniLM-L6-v2,
the quality default) | `hash` (built-in, offline, lexical only) | `off`
(text-only writes, no vectors) | `ollama` (nomic-embed-text via `ollama serve`).

## Use it from an MCP client

```json
{ "mcpServers": { "ai-memory": {
  "command": "uv",
  "args": ["--directory", "<path-to>/ai-memory", "run", "ai-memory-mcp"],
  "env": { "AI_MEMORY_EMBED": "st", "AI_MEMORY_DB": "<path-to>/ai-memory/memory.db" }
} } }
```

That is the generic shape (Claude Desktop, Cursor, most clients). OpenCode uses
`{"mcp": {"servers": {...}}}` with `"type": "local"` and a command array; add
`"codemode": true` there if you want the tools callable from Code Mode sessions.

Tools: `memory_store`, `memory_recall`, `memory_recent`, `memory_consolidate`,
`memory_forget`, `memory_restore`, `memory_stats`, `memory_temporal`,
  `memory_export`, `memory_import`, `memory_vacuum`, `memory_maintenance`,
  `memory_backfill_vecs`, `memory_doctor_facts`, `memory_doctor_evidence`,
  `memory_explain_fact`, `memory_supersede`, `memory_assess`,
  `memory_list_assessments`.

## CLI and SDK

```bash
uv run ai-memory store "user prefers dark mode" --kind fact --entity user --key theme
uv run ai-memory recall "what theme does user like?" -k 5
uv run ai-memory recall "plasticity" --since 2026-10-15 --until 2026-10-17
uv run ai-memory stats
```

```python
from ai_memory.sdk import Memory

m = Memory(db_path="memory.db", embed_provider="st")
m.store("user prefers dark mode", kind="fact", entity="user", key="theme")
print(m.recall("what theme does user like?"))
print(m.stats())  # includes vec_episodes / vec_facts counts
```

## How recall scores

Candidates come from FTS5 (bm25-ordered, top 50) and from the vector index
(top 50), then get one fused score:

| signal | weight |
| --- | --- |
| vector similarity | 0.45 |
| lexical (bm25 magnitude, saturating) | 0.30 |
| importance | 0.15 |
| recency (λ = 0.01) | 0.05 |
| access frequency | 0.05 |

Lexical score is `0.8 * m/(m+8) + 0.2 * coverage`, where `m` is the bm25
magnitude of the row's best match (not its rank position) and coverage is the
share of query tokens present in the row. Rank position was used until
2026-12-08, which gave a full 0.3 to whichever row happened to lead its table's
own ordering.

Superseded and trashed rows never surface. Recency is deliberately light — it
does not age out a fact you still rely on.

## Sleep cycle (consolidation)

```bash
uv run ai-memory-consolidate                            # one pass
uv run ai-memory-consolidate --loop --interval 300 --vacuum   # daemon
```

Distills unprocessed episodes into facts (`user.*`, `decisions.*`, `learnings.*`)
and procedures. Session wraps mine up to 6 procedures per episode: numbered
lists, `(1)`-style parenthetical items (`(part N)` triggers), `Fixed X with/by Y`,
`Next:/Remaining:` follow-ups, `gotcha ... so run Y`, and explicit
`proc: trigger -> steps` (also routable via `store(kind="procedure")`).
Near-duplicate procedures (vec sim ≥ 0.90) merge into the existing row and bump
`uses`, so repeated sessions don't pile up junk. `--reprocess` re-extracts
already-processed episodes after a rule change (a real backfill went 12 → 44
procedures over 78 episodes with zero LLM calls).

## Fact conflict policy

Same `(entity, key, ns)` → reinforce (confidence +0.05) or supersede: the new
value wins, the old row becomes `status='superseded'`, and its FTS/vec slots are
dropped immediately. Similar cross-key facts are **not** auto-superseded:
`doctor facts` surfaces them as candidates, and an owner can explicitly decide
with `supersede`. Similarity alone cannot distinguish a correction from two
compatible facts about the same topic.

## Facts doctor + explicit verdicts

```bash
uv run ai-memory --embed st doctor facts                    # read-only audit
uv run ai-memory doctor evidence                            # source-link integrity
uv run ai-memory explain fact_abc --limit 10                 # evidence + versions
uv run ai-memory supersede --old fact_abc --new fact_def     # owner verdict
```

`doctor facts` reports cross-key conflicts (same entity and namespace, sim ≥
threshold, different keys), same-key double-actives, dead FTS/vec slots
(including ghost index rows), and active facts missing vectors. It never mutates.
`supersede` marks the old fact `superseded` with `superseded_by` and drops its
index slots; the value stays in the audit trail. `backfill-vecs` fills missing
vectors for **active** rows only and evicts vec slots of superseded ones.
MCP equivalents: `memory_doctor_facts`, `memory_supersede`.
`doctor evidence` reports fact/source-episode references and typed edge counts,
including missing, trashed, cross-namespace, and malformed references. A
`derived_from` edge records provenance; it is not a support/contradiction
judgment. Same-key supersession writes a directed `supersedes` edge from the new
fact version to the old one. MCP equivalent: `memory_doctor_evidence`.

## Explain a fact

```bash
uv run ai-memory explain fact_abc --namespace myproject --limit 10
```

`explain` returns the fact, its directly linked episodes, and adjacent fact
versions in both edge directions. Each section is capped at 25 items (default 5);
long episode text and fact values are clipped with truncation flags. Soft-deleted
facts and episodes are not exposed, while retained superseded versions remain
explainable. MCP equivalent: `memory_explain_fact`.

## Portability and namespaces

```bash
uv run ai-memory export -o backup.jsonl
uv run ai-memory import -i backup.jsonl    # vectors recomputed with current embedder
uv run ai-memory backup --keep 5           # timestamped copy, prune to newest 5
uv run ai-memory forget --query "oops"     # soft-delete into trash
uv run ai-memory restore --query "oops"    # undo within 30 days
uv run ai-memory recall "what did we decide?" -k 5 --namespace myproject
uv run ai-memory backfill-vecs             # recompute rows missing from vec tables
```

`forget` never hard-deletes: rows move to `trash`, are immediately unrecallable,
restorable for 30 days, then purged by vacuum. Suggested upkeep:
`backup --keep 5` daily, `ai-memory-consolidate` every 30 minutes,
`maintenance` weekly.

Fact source-episode IDs remain attached while an episode is in the restore
window. Permanent purge or age-based episode vacuum removes those IDs from
active and restorable facts. Export includes only source IDs for active episodes
in the same namespace; import prunes unresolved references. Export filtering
does not mutate the live database.

Namespaces isolate projects (`AI_MEMORY_NS=work` or per-call `namespace=`). Facts
merge per namespace, consolidation never leaks across, and old DBs auto-migrate
to `ns='default'`.

## OpenCode plugin (automatic memory)

`integrations/opencode/` is a plugin that removes the "remember to call the tool"
step: a session briefing on the first model call, task-relevant recall on every
prompt, auto-capture on idle/compaction, and `/remember` `/recall` `/forget`
`/stats` `/consolidate` commands.

```bash
integrations/opencode/install.sh
```

It keeps one warm `ai-memory-mcp` child over stdio (`AI_MEMORY_EMBED=st`), so the
model load is paid once at editor start and hooks get semantic recall in ~20ms.
If that child is dead or still warming, hooks fall back to the CLI with
`AI_MEMORY_EMBED=off` (FTS-only recall, text-only writes that the worker
backfills). A broken child degrades recall quality; it never breaks a prompt.
See [`integrations/opencode/README.md`](integrations/opencode/README.md) for
config knobs (`AI_MEMORY_PROJECT`, `AI_MEMORY_DB`, `AI_MEMORY_PLUGIN_MCP=off`,
`AI_MEMORY_HOOK_TRACE`).

## LAN / second PC (HTTP transport)

```bash
python3 -c "import secrets; print(secrets.token_urlsafe(32))"   # -> TOKEN
export AI_MEMORY_TOKEN=<TOKEN> AI_MEMORY_EMBED=st
uv run ai-memory-serve --host 0.0.0.0 --port 8000
# serving LAN without a token is refused; loopback may use --no-auth
```

Allow the port through the firewall and point the other machine at
`http://<LAN-IP>:8000/mcp`:

```json
{ "mcp": { "servers": { "ai-memory-lan": {
  "type": "remote", "url": "http://<LAN-IP>:8000/mcp", "oauth": false,
  "headers": { "Authorization": "Bearer {env:AI_MEMORY_TOKEN}" }
} } } }
```

Plain HTTP is fine on a trusted LAN. Don't expose the port to the internet
without TLS in front — the token is a shared secret, not identity.

## LLM distillation (opt-in) and maintenance

Rules stay the default (offline). For episodes rules can't parse:

```bash
export AI_MEMORY_LLM=ollama AI_MEMORY_LLM_MODEL=llama3.1:8b   # needs ollama serve
# or: export AI_MEMORY_LLM=openai AI_MEMORY_LLM_MODEL=gpt-4o-mini AI_MEMORY_LLM_API_KEY=...
uv run ai-memory-consolidate --llm ollama
```

Only rule-misses with importance ≥ 0.4 cost a call (budget 20/run); malformed
output is ignored and LLM errors degrade to rules-only. Keep the DB fast with
`uv run ai-memory maintenance` (integrity check, orphan purge, FTS optimize,
VACUUM, reclaim report) or the `memory_maintenance` MCP tool.

### Reloading the MCP server (OpenCode)

OpenCode does not retry an MCP server after its stdio child dies: the connection
stays `failed` until something calls the reconnect endpoint. After changing
server code, use the helper instead of a bare `kill`:

```bash
scripts/mcp-reload.sh              # kill ai-memory-mcp children + reconnect
scripts/mcp-reload.sh --no-kill    # reconnect only (child died on its own)
scripts/mcp-reload.sh --dry-run    # show what would be killed
```

It reads `OPENCODE_SERVER_PASSWORD` from the `opencode serve` process env, POSTs
`/api/experimental/mcp/<name>/connect`, and polls until `connected` (a cold ST
load is 10-20s). Only descendants of the HTTP server are killed, so an
`opencode serve --service` instance (no HTTP port) keeps its connection.

## Tests

```bash
AI_MEMORY_EMBED=hash uv run pytest -q    # fast, offline
AI_MEMORY_EMBED=st uv run pytest -q      # same suite with real embeddings
```

The suite covers the write semantics (supersede, reinforce, cross-key conflict),
recall ranking, extraction rules, the consolidation worker, portability,
backfill, fact/provenance doctor audits, bounded fact explanation, and real MCP
stdio/HTTP round trips
(`tests/test_mcp_stdio.py`).

CI runs the same suite with `AI_MEMORY_EMBED=hash` (offline, no model download)
plus a CLI smoke test on a fresh `uv sync --locked`; the `st` path is the same
suite run locally.

## Changelog

- **v0.9.8** *(released 2026-12-23)* — long-text embedding fix +
  `vec_insert` replace fix. all-MiniLM-L6-v2 truncates at 256 wordpieces
  (~850 chars): measured all 9 active prod facts over doctor's 800-char
  flag truncated (265–451 wordpieces), their tails lost to vec recall
  (FTS intact), and 83/302 episodes likewise. `STEmbedder` now
  sentence-packs texts over 512 chars into ≤512-char chunks, batch-encodes
  and mean-pools (one vector per row; short-text vectors unchanged), so
  `doctor` `long_values` is now an advisory multi-topic/split signal rather
  than an embedding defect. New `memory_reembed_long_vecs` (SDK/CLI/MCP)
  recomputes truncated slots; prod reembedded 165 episodes + 70 facts +
  1 procedure — tail-probe sims rose on all 9 long facts (e.g. 0.247→0.662),
  `bench_prod` top-1 10/12 unchanged, MRR 0.875→0.903, dup pairs 0.
  Load-bearing companion fix: `vec_insert`'s `INSERT OR REPLACE` silently
  failed on existing vec0 ids (UNIQUE constraint, swallowed), so same-id
  vector refreshes (reinforce, procedure merge) never landed — now
  delete-then-insert. Commit `7c8c0e2`.
- **v0.9.7.1** *(released 2026-12-18)* — ambient injection tuning (patch).
  Live webui inspection showed the v0.9.7 OR gate (`vec_sim >= 0.30` OR
  `lex >= 0.40`) injecting on most casual prompts — vec 0.30 admits
  nearest neighbors in this single-domain corpus, lex alone admits vec=0
  token noise — and auto-captured `Session … user asked:` episodes
  verbatim self-matching as top hits. The plugin prompt hook now uses a
  combined gate (`min_combined`: `0.6*vec + 0.4*lex >= 0.50`, new
  SDK/MCP/CLI param; briefing keeps the OR gate, explicit `/recall` stays
  ungated): prod sweep keeps 11/12 known-relevant bench hits (loses only
  the fuzzy “how does Sam feel…” paraphrase) at 0/5 novel and 0/10
  should-be-silent ambient fires. Gated recall excludes auto-capture
  episodes. Query cleanup for ambient prompts: segment-max embedding
  (per-sentence/clause vectors, per-hit max vec_sim; head/tail windows for
  long single sentences), content-first FTS tokens (entity/path/code-like
  tokens prioritized, deduped, cap 20), previous-prompt context for
  fragmentary follow-ups in the plugin hook. Injected lines show
  `(vec=… lex=…)`; every gate decision (`injected`/`silent`, with gate
  components) is traced in the hook log for tuning from live use. The
  embed-off CLI fallback can never pass the combined gate by design
  (cold-start prompts stay silent). Commits `d11d7ed`, `e145cb0`.
- **v0.9.7** *(released 2026-12-10)* — relevance gate and hit annotation,
  from `docs/upgrade-plan.md` Steps 9–15. Recall gained an optional
  relevance gate (`min_vec_sim`/`min_lex` on SDK/MCP/CLI): a hit survives
  when `vec_sim >= 0.30` OR `lex >= 0.40` — swept on prod data to keep
  every known relevant hit (including the zero-overlap paraphrase at vec
  0.325) while dropping ~80% of novel-query noise hits. The OpenCode
  plugin applies it on automated paths only (briefing + per-prompt
  injection); explicit `/recall` is ungated. Fact hits now carry
  `meta["assessments"] = {supports, contradicts}` counts when such
  assessments exist, so contested knowledge is visible at read time.
  `doctor facts` also flags `long_values` (>800 chars; 38 on prod) and
  `suspect_keys` (slug-like keys; 23 on prod), read-only. Measured and
  deliberately not built: fact auto-linking to episodes (precision/
  coverage failed on a prod replay) and new consolidator
  entity/version extractors (zero clean net-new facts in replay).
- **v0.9.6** *(released 2026-12-10)* — audit fixes from measured prod data
  (`docs/upgrade-plan.md`). Fact writes normalize the rendered-line forms
  agents actually store (`entity.key = statement` values, entity-prefixed
  keys) onto the clean row, and recall/`explain_fact` clean legacy rows at
  read time — 31 of 116 prod facts carried a repeated prefix. Recall
  selection drops cross-store near-duplicates (trigram ≥0.5, fact-vs-fact
  preserved for review), so a fact and its source episode no longer burn
  two top-k slots on one sentence. `(part N)` session-wrap fragments are
  mined as procedures only when imperative (prod replay: 69 → 1).
  `doctor facts` reports prefixed values/keys. Recall hits gained
  additive meta: temporal (`added`/`last_checked`/`stale` from the clock
  layer, pre-bump) and score components (`vec_sim`/`lex`) for calibration.
  First T4.5 slice: relation-level `fact_assessments` (migration v3) —
  per-evaluator verdicts with confidence separate from evidential weight,
  competing evaluators preserved, surfaced in `explain_fact`, counted by
  `doctor evidence`, carried by export/import; no recall change.
  `scripts/bench_prod.py` grades real questions on a prod copy (baseline:
  top-1 10/12, no cross-store dup pairs in top-5) plus held-out novel
  queries (known top-1 mean 0.647 vs novel 0.375).
- **v0.9.5** *(released 2026-12-08)* — ranking and upkeep honesty. The lexical
  component of recall was `1/(1+rank)`, so whichever row led its table's own
  ordering collected the full 0.30 regardless of match quality; it is now
  `0.8 * bm25 saturation + 0.2 * query-token coverage`, with rank unscored and
  coverage guarding the tiny-corpus case where bm25 IDF collapses to 0
  (`tests/test_rank_bench.py`, `scripts/bench_rank.py` — top-1 is measured
  separately because the 11-case eval saturates at 1.0). Backups no longer leave
  `-wal`/`-shm` siblings behind when a pruned `.bak` is deleted, and the
  30-minute consolidate worker no longer builds the embedding model on cycles
  with no work (idle run 7.9s → 0.22s).
- **v0.9.4** *(released 2026-12-04, after a 2-day local soak)* — provenance and evidence
  relationships. `source_episodes` and `superseded_by` are now also written as
  typed edges in `fact_evidence` / `fact_relations` (migrations v1→v2, legacy
  columns kept and dual-written), and `explain_fact` (`ai-memory explain`,
  `memory_explain_fact`) walks one hop of evidence and version history in both
  directions: namespace-scoped, bounded, trashed endpoints hidden, retained
  superseded versions still explorable, no winner picked between
  support/counterevidence. New read-only `doctor evidence` audit covers
  linked/unlinked facts and missing, trashed, cross-namespace or malformed
  episode references. Forget/restore/vacuum/export/import now define what
  happens to those links. Conflict policy got *more* conservative, not less:
  the cross-key auto-supersede is disabled after measurement (it wrongly
  replaced 1 of 7 coexist cases and missed all 3 real cross-key revisions at
  sim ≥ 0.88, with no good threshold in the sweep — `docs/measurements/`),
  same-key corrections stay automatic, and `doctor facts` now reports
  candidates for an owner `supersede` verdict instead of acting on similarity.
- **v0.9.3** — OpenCode plugin moved in-tree (`integrations/opencode/`) and now
  keeps a warm MCP child instead of shelling out per hook: semantic recall at
  ~17ms and writes with real vectors immediately.
- **v0.9.2** — correctness pass found by exercising the MCP: `doctor facts`
  scoped its missing-vec count to active rows; `AI_MEMORY_EMBED` is read per
  instance and a failed non-hash embedder fails closed; `recall()` orders FTS by
  bm25 (rank used to follow rowid, so an exact new match landed 17th of 18);
  added `AI_MEMORY_EMBED=off`, shared `vecfill.py`, and post-consolidate
  backfill.
- **v0.9.1** — fact conflict policy: same-key supersession, cross-key
  auto-resolution on write, `doctor facts` audit, `supersede` verdicts.
- **v0.9.0** — procedure farming: multi-procedure extraction per episode,
  parenthetical `(1)` bullets, semantic dedupe, `--reprocess` backfill.
- **v0.8** — OpenCode harness v2: briefing, per-prompt recall, auto-capture.

## License

MIT — see [`LICENSE`](LICENSE).
