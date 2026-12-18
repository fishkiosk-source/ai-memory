import { Plugin } from "@opencode/plugin"
import { execFile, spawn } from "node:child_process"
import { appendFileSync, existsSync } from "node:fs"
import { promisify } from "node:util"

const TRACE = process.env.AI_MEMORY_HOOK_TRACE || "/tmp/ai-memory-hook.log"
function trace(obj: Record<string, unknown>) {
  try {
    appendFileSync(TRACE, JSON.stringify({ t: Date.now(), ...obj }) + "\n")
  } catch {
    // tracing must never break the loop
  }
}

const runFile = promisify(execFile)

// ai-memory lives here. Two paths to it:
//
// 1. HOT PATH (preferred): one long-lived `ai-memory-mcp` child over stdio,
//    spawned by this plugin with AI_MEMORY_EMBED=st. The ST model stays warm
//    (~10s cold load, ~50ms warm), so recall is semantic AND fast, and writes
//    land with real vectors immediately. It is a child of the OpenCode plugin,
//    not a service: it dies with the editor and needs no supervision.
//
// 2. FALLBACK: shell out to the CLI with AI_MEMORY_EMBED=off (~0.22s, FTS +
//    importance only, text-only writes that the worker backfills). Used when the
//    child is dead or still warming, so a broken child can never break prompts.
//
// Never run the CLI with AI_MEMORY_EMBED=hash: hash vectors are not comparable
// with the ST vectors in the shared index (cosine ~0), which silently poisons
// recall (fixed in v0.9.2).
const HOME = process.env.HOME || ""
const UV =
  process.env.AI_MEMORY_UV ||
  ["/usr/local/bin/uv", `${HOME}/.local/bin/uv`, "/usr/bin/uv"].find((p) => existsSync(p)) ||
  "uv"
const PROJECT = process.env.AI_MEMORY_PROJECT || `${HOME}/ai-memory`
const DB = process.env.AI_MEMORY_DB || `${PROJECT}/memory.db`
// Escape hatch: AI_MEMORY_PLUGIN_MCP=off keeps the CLI fallback path only.
const USE_MCP = (process.env.AI_MEMORY_PLUGIN_MCP || "on").toLowerCase() !== "off"

function slugify(s: string): string {
  const slug = s.toLowerCase().replace(/[^a-z0-9]+/g, "-").replace(/^-+|-+$/g, "").slice(0, 32)
  return slug || "default"
}

function nsFromDir(dir?: string): string {
  if (!dir) return "default"
  const clean = dir.replace(/\/+$/, "")
  if (clean === "/home/llm" || clean === "/home" || clean === "/") return "default"
  const parts = clean.split("/").filter(Boolean)
  const base = parts[parts.length - 1] || "default"
  if (["home", "llm", "workspace", "projects", "tmp"].includes(base.toLowerCase())) return "default"
  return slugify(base)
}

async function cli(args: string[], timeoutMs: number, namespace: string): Promise<string> {
  const { stdout } = await runFile(UV, ["--directory", PROJECT, "run", "ai-memory", ...args], {
    timeout: timeoutMs,
    env: {
      ...process.env,
      AI_MEMORY_DB: DB,
      AI_MEMORY_EMBED: "off",
      AI_MEMORY_NS: namespace,
    },
    maxBuffer: 256 * 1024,
  })
  return stdout.trim()
}

function clip(s: string, n: number): string {
  return s.length > n ? s.slice(0, n) + "…" : s
}

type Hit = {
  ref_id?: string
  store?: string
  text?: string
  score?: number
  meta?: { vec_sim?: number; lex?: number }
}

/** One long-lived MCP stdio child, shared by every hook in this plugin. */
class MemoryChild {
  private child: any = null
  private buf = ""
  private nextId = 0
  private pending = new Map<number, { resolve: (v: any) => void; reject: (e: any) => void; timer: any }>()
  private chain: Promise<any> = Promise.resolve()
  private readyP: Promise<boolean> | null = null
  private restarts = 0
  private deadUntil = 0
  private toolCount = 0

  get stats() {
    return { alive: !!this.child, restarts: this.restarts, tools: this.toolCount }
  }

  private spawnChild() {
    const c = spawn(UV, ["--directory", PROJECT, "run", "ai-memory-mcp"], {
      env: { ...process.env, AI_MEMORY_DB: DB, AI_MEMORY_EMBED: "st" },
      stdio: ["pipe", "pipe", "ignore"],
    })
    c.stdout?.setEncoding("utf8")
    c.stdout?.on("data", (d: string) => this.onData(d))
    c.on("exit", (code: number) => this.onExit(code))
    c.on("error", () => this.onExit(-1))
    this.child = c
    this.buf = ""
  }

  private onExit(code: number) {
    this.child = null
    this.readyP = null
    for (const [, p] of this.pending) {
      clearTimeout(p.timer)
      p.reject(new Error(`memory child exited (${code})`))
    }
    this.pending.clear()
    this.restarts += 1
    if (this.restarts > 3) this.deadUntil = Date.now() + 5 * 60_000
    trace({ hook: "mcp", outcome: "exit", code, restarts: this.restarts })
  }

  private onData(chunk: string) {
    this.buf += chunk
    let idx: number
    while ((idx = this.buf.indexOf("\n")) >= 0) {
      const line = this.buf.slice(0, idx).trim()
      this.buf = this.buf.slice(idx + 1)
      if (!line.startsWith("{")) continue // banners/logs must not break the client
      let msg: any
      try {
        msg = JSON.parse(line)
      } catch {
        continue
      }
      if (typeof msg.id !== "number") continue
      const p = this.pending.get(msg.id)
      if (!p) continue
      this.pending.delete(msg.id)
      clearTimeout(p.timer)
      if (msg.error) p.reject(new Error(String(msg.error.message ?? msg.error)))
      else p.resolve(msg.result)
    }
  }

  private send(payload: any) {
    if (!this.child?.stdin) throw new Error("memory child not running")
    this.child.stdin.write(JSON.stringify(payload) + "\n")
  }

  private request(method: string, params: any, timeoutMs: number): Promise<any> {
    const id = ++this.nextId
    return new Promise((resolve, reject) => {
      const timer = setTimeout(() => {
        this.pending.delete(id)
        reject(new Error(`${method} timeout after ${timeoutMs}ms`))
      }, timeoutMs)
      this.pending.set(id, { resolve, reject, timer })
      try {
        this.send({ jsonrpc: "2.0", id, method, params })
      } catch (e) {
        clearTimeout(timer)
        this.pending.delete(id)
        reject(e)
      }
    })
  }

  /** Spawn + handshake. Resolves true when tools are callable. */
  start(): Promise<boolean> {
    if (!USE_MCP) return Promise.resolve(false)
    if (this.readyP) return this.readyP
    if (Date.now() < this.deadUntil) return Promise.resolve(false)
    this.spawnChild()
    this.readyP = (async () => {
      try {
        await this.request(
          "initialize",
          {
            protocolVersion: "2024-11-05",
            capabilities: {},
            clientInfo: { name: "opencode-ai-memory-plugin", version: "1" },
          },
          90_000,
        )
        this.send({ jsonrpc: "2.0", method: "notifications/initialized", params: {} })
        const list = await this.request("tools/list", {}, 30_000)
        this.toolCount = list?.tools?.length ?? 0
        // A handshake that worked means the child is healthy: reset the crash
        // counter here, NOT on spawn, otherwise a crash loop never trips the
        // dead window and we respawn uv+torch forever.
        this.restarts = 0
        trace({ hook: "mcp", outcome: "ready", tools: this.toolCount })
        return this.toolCount > 0
      } catch (err) {
        trace({ hook: "mcp", outcome: "handshake-failed", err: String(err).slice(0, 200) })
        try {
          this.child?.kill()
        } catch {
          /* ignore */
        }
        this.child = null
        // Clear the cached promise so a later hook can retry (the crash
        // counter above still throttles a broken child).
        this.readyP = null
        return false
      }
    })()
    return this.readyP
  }

  private enqueue<T>(fn: () => Promise<T>): Promise<T> {
    const next = this.chain.then(fn, fn)
    this.chain = next.catch(() => {})
    return next
  }

  async call(name: string, args: any, timeoutMs = 3000): Promise<any> {
    const ready = await Promise.race([
      this.start(),
      new Promise<boolean>((r) => setTimeout(() => r(false), Math.min(timeoutMs, 1500))),
    ])
    if (!ready) throw new Error("memory child not ready")
    return this.enqueue(() => this.request("tools/call", { name, arguments: args }, timeoutMs)).then(
      (res: any) => {
        if (res?.isError) throw new Error(`tool ${name} error`)
        const sc = res?.structuredContent ?? {}
        const keys = Object.keys(sc)
        return keys.length === 1 && keys[0] === "result" ? sc.result : sc
      },
    )
  }

  kill() {
    // Clear the cached ready promise too, or a reused child would report
    // "ready" forever while send() throws on the dead stdin.
    this.readyP = null
    try {
      this.child?.kill()
    } catch {
      /* ignore */
    }
    this.child = null
  }
}

// ---- Shared warm child: one per OpenCode server process -------------------
// setup() runs once per location (e.g. /home/llm and ~/.config/opencode in
// the same server), but env/DB are identical, so every instance shares ONE
// MemoryChild keyed by PROJECT|DB on globalThis (survives module
// re-evaluation on plugin reload). Refcounted: the child is killed only
// when the last instance tears down. Spawn is lazy — start() is triggered
// by the first recall/store, so setup-only/ephemeral instances never pay
// the ~10s ST load; early calls fall back to the CLI until warm.
const SHARED_KEY = Symbol.for("ai-memory.sharedChild.v1")
const AUTOSTORE_GUARD = Symbol.for("ai-memory.autostoreGuard.v1")
type SharedChild = { child: MemoryChild; refs: number }
function sharedChildren(): Map<string, SharedChild> {
  const g = globalThis as any
  if (!g[SHARED_KEY]) g[SHARED_KEY] = new Map<string, SharedChild>()
  return g[SHARED_KEY]
}
function acquireChild(): MemoryChild {
  const key = `${PROJECT}|${DB}`
  const map = sharedChildren()
  let entry = map.get(key)
  if (!entry) {
    entry = { child: new MemoryChild(), refs: 0 }
    map.set(key, entry)
  }
  entry.refs++
  trace({ hook: "mcp", outcome: "acquire", refs: entry.refs })
  return entry.child
}
function releaseChild(): void {
  const key = `${PROJECT}|${DB}`
  const entry = sharedChildren().get(key)
  if (!entry) return
  entry.refs = Math.max(0, entry.refs - 1)
  trace({ hook: "mcp", outcome: "release", refs: entry.refs })
  if (entry.refs === 0) entry.child.kill()
}

function fmtHits(hits: Hit[]): string {
  return hits
    .filter((h) => h?.text)
    .map((h) => {
      // Show gate components when present so injection quality is
      // inspectable in the webui (vec/lex are precision signals, the
      // blended score alone conflates relevance with importance/recency).
      const m = h.meta
      const gate =
        typeof m?.vec_sim === "number" && typeof m?.lex === "number"
          ? ` (vec=${m.vec_sim.toFixed(2)} lex=${m.lex.toFixed(2)})`
          : ""
      return `${Number(h.score ?? 0).toFixed(3)} [${h.store ?? "?"}]${gate} ${clip(String(h.text).replace(/\s+/g, " "), 240)}`
    })
    .join("\n")
}

export default Plugin.define({
  id: "ai-memory",
  async setup(ctx) {
    // Namespace for this plugin instance (per project/location).
    const optNs = (ctx.options as any)?.namespace as string | undefined
    const defaultNs = optNs || nsFromDir((ctx.location as any)?.directory || (ctx.location as any)?.project?.canonical)
    trace({ hook: "setup", defaultNs, dir: (ctx.location as any)?.directory })

    // Shared warm child (see acquireChild): one ST process per server, not
    // per location instance. Spawn is lazy — MemoryChild.call() starts the
    // child on first use and races it against the CLI fallback — so
    // setup-only/ephemeral instances never pay the ~10s model load.
    const mem = acquireChild()

    // Relevance gates for automated paths; explicit /recall stays ungated.
    //
    // Briefing (once per session, fixed profile/decisions/procedures
    // queries): vec_sim >= 0.30 OR lex >= 0.40 (upgrade-plan Step 9).
    //
    // Prompt hook (every user prompt): combined 0.6*vec + 0.4*lex >= 0.50,
    // swept on prod 2026-12-18. The OR gate fired on 7/10 should-be-silent
    // ambient prompts (vec 0.30 admits dense single-domain nearest
    // neighbors; lex alone admits vec=0 token noise). Combined keeps
    // 11/12 known-relevant bench hits at 0/5 novel and 0/10 ambient
    // fires — silence beats confident noise. Gated recall in Python also
    // excludes auto-captured prompt episodes, which verbatim self-match.
    // Note: the CLI fallback embeds off (vec_sim=0), so the prompt gate
    // cannot pass there by design — cold-start prompts inject nothing
    // rather than lex-only noise. The warm MCP child is the norm.
    const BRIEFING_GATE = { min_vec_sim: 0.3, min_lex: 0.4 }
    const PROMPT_GATE = { min_combined: 0.5 }
    type Gate = "briefing" | "prompt" | null

    /** Recall via the warm child, CLI fallback. Returns formatted lines. */
    async function recallText(query: string, k: number, ns: string, budgetMs: number, gate: Gate = null): Promise<{ text: string; src: string; hits?: Hit[] }> {
      const gateArgs = gate === "briefing" ? BRIEFING_GATE : gate === "prompt" ? PROMPT_GATE : {}
      try {
        const args = { query: clip(query, 300), k, namespace: ns, ...gateArgs }
        const hits = (await mem.call("memory_recall", args, budgetMs)) as Hit[]
        return { text: fmtHits(hits ?? []), src: "mcp", hits: hits ?? [] }
      } catch (err) {
        trace({ hook: "recall", outcome: "fallback", err: String(err).slice(0, 120) })
        const cliArgs = ["recall", clip(query, 300), "-k", String(k), "--namespace", ns]
        if (gate === "briefing") cliArgs.push("--min-vec-sim", String(BRIEFING_GATE.min_vec_sim), "--min-lex", String(BRIEFING_GATE.min_lex))
        else if (gate === "prompt") cliArgs.push("--min-combined", String(PROMPT_GATE.min_combined))
        const text = await cli(cliArgs, budgetMs, ns).catch(() => "")
        return { text, src: "cli" }
      }
    }

    /** Store via the warm child (real vectors now), CLI off fallback. */
    async function storeText(text: string, ns: string, budgetMs = 5000): Promise<string> {
      try {
        const id = await mem.call("memory_store", { text, kind: "episode", namespace: ns }, budgetMs)
        return String(id ?? "")
      } catch (err) {
        trace({ hook: "store", outcome: "fallback", err: String(err).slice(0, 120) })
        return await cli(["store", text, "--kind", "episode", "--namespace", ns], budgetMs, ns).catch(() => "")
      }
    }

    // ---- 1+6. Project-scoped briefing + usage instruction (first model call) ----
    await ctx.session.hook("context", async (event: any) => {
      try {
        const sid: string | undefined = event.sessionID
        if (!sid) return
        if (await ctx.storage.get(`briefed/${sid}`)) return
        const t0 = Date.now()
        // 3 parallel recalls: profile, decisions, procedures — all namespaced.
        const [profile, decisions, procs] = await Promise.all([
          recallText("user profile and preferences", 3, defaultNs, 6000, "briefing"),
          recallText("decisions made in this project", 3, defaultNs, 6000, "briefing"),
          recallText("project procedures runbooks how to", 3, defaultNs, 6000, "briefing"),
        ])
        const briefing = [profile.text, decisions.text, procs.text].map((s) => s.trim()).filter(Boolean).join("\n").slice(0, 4000)
        if (!briefing) {
          // Mark briefed even when empty, or every model call in this
          // (memory-less) namespace re-runs the 3 recalls. Per-prompt
          // gated recall still injects later hits if memories appear.
          await ctx.storage.set(`briefed/${sid}`, true).catch(() => {})
          trace({ hook: "context", outcome: "empty-recall", sid })
          return
        }
        event.system.push({
          type: "text",
          text:
            `Long-term memory briefing (ai-memory, ns=${defaultNs}, session ${sid}):\n${briefing}\n` +
            `Rules: call memory_recall before coding (project facts first, ns=${defaultNs}); ` +
            `call memory_store after decisions, prefs, or error→fix (kind=episode, never secrets); ` +
            `run memory_consolidate at session end. Manual: /remember, /recall, /forget, /stats.`,
        })
        await ctx.storage.set(`briefed/${sid}`, true)
        trace({
          hook: "context",
          outcome: "briefed",
          sid,
          ns: defaultNs,
          chars: briefing.length,
          ms: Date.now() - t0,
          src: `${profile.src}/${decisions.src}/${procs.src}`,
        })
      } catch (err) {
        trace({ hook: "context", outcome: "error", err: String(err).slice(0, 200) })
      }
    })

    // ---- 2. Task-aware recall on every prompt (best-effort, fast) ----
    let promptShapeTraced = false
    await ctx.session.hook("prompt", async (event: any) => {
      try {
        const text: string = event.prompt?.text ?? ""
        const sid: string | undefined = event.sessionID
        if (!text || text.length < 12 || text.startsWith("/")) return
        if (!promptShapeTraced) {
          promptShapeTraced = true
          trace({
            hook: "prompt",
            outcome: "shape",
            keys: Object.keys(event ?? {}),
            promptKeys: Object.keys(event?.prompt ?? {}),
            metaKeys: Object.keys(event?.metadata ?? {}),
          })
        }
        // Skip synthetic/harness prompts (command results, synthetic
        // messages) — they are not user intent and re-paying recall
        // context for them is pure waste.
        const pm: any = event.prompt ?? {}
        const em: any = event.metadata ?? {}
        if (pm.synthetic || em.synthetic || em.source === "synthetic") return
        // Skip replays of our own injection (retry / redelivery).
        if (text.startsWith("[Relevant memory")) return
        // log prompt for later auto-capture; keep the previous prompt so
        // fragmentary follow-ups ("explain this", "do it") can borrow its
        // topic instead of embedding near-empty text.
        let prevPrompt = ""
        if (sid) {
          try {
            const key = `prompts/${sid}`
            const prev = ((await ctx.storage.get(key)) as string[] | undefined) ?? []
            prevPrompt = prev[prev.length - 1] ?? ""
            prev.push(text.slice(0, 500))
            await ctx.storage.set(key, prev.slice(-10))
          } catch {
            /* ignore */
          }
        }
        const trimmed = text.trim()
        const words = trimmed.split(/\s+/).length
        const isFragment =
          !trimmed.endsWith("?") &&
          (words <= 6 ||
            (words <= 10 && /^(and|but|so|then|it|that|this|do|ok|okay|yes|yep|sounds)\b/i.test(trimmed)))
        const recallQuery = isFragment && prevPrompt ? `${prevPrompt}\n${text}` : text
        const t0 = Date.now()
        const { text: hits, src, hits: hitList } = await recallText(recallQuery, 3, defaultNs, 4000, "prompt")
        if (!hits) {
          // Gate decision logging: silent prompts are the tuning signal
          // (rate + fragment share), not just fires. See /tmp hook trace.
          trace({ hook: "prompt", outcome: "silent", sid, src, frag: isFragment, chars: text.length })
          return
        }
        // Skip re-injecting byte-identical hits already in this session's
        // context (synthetic follow-ups re-ask with near-identical text).
        if (sid) {
          const prevHits = (await ctx.storage.get(`lastInject/${sid}`).catch(() => undefined)) as string | undefined
          if (prevHits === hits) {
            trace({ hook: "prompt", outcome: "deduped", sid })
            return
          }
          await ctx.storage.set(`lastInject/${sid}`, hits).catch(() => {})
        }
        // Prepend compact memory context; keep retry-safe (pure text transform).
        event.prompt.text = `[Relevant memory ns=${defaultNs}]\n${clip(hits, 1500)}\n\n${text}`
        trace({
          hook: "prompt",
          outcome: "injected",
          sid,
          chars: hits.length,
          ms: Date.now() - t0,
          src,
          frag: isFragment,
          gate: (hitList ?? []).filter((h) => h?.meta).map((h) => ({
            store: h.store,
            vec: h.meta?.vec_sim,
            lex: h.meta?.lex,
            comb: +(0.6 * (h.meta?.vec_sim ?? 0) + 0.4 * (h.meta?.lex ?? 0)).toFixed(3),
          })),
        })
      } catch (err) {
        trace({ hook: "prompt", outcome: "error", err: String(err).slice(0, 200) })
      }
    })

    // ---- 3+4. Auto-capture on idle + throttled consolidate ----
    const controller = new AbortController()
    void (async () => {
      trace({ hook: "autostore", outcome: "loop-started", ns: defaultNs })
      const seenTypes = new Set<string>()
      try {
        for await (const rawEv of ctx.event.subscribe({ signal: controller.signal }) as AsyncIterable<any>) {
          try {
            // Delivery shape is host-defined; unwrap defensively (bare
            // event or {event:{...}} wrapper, data or properties). A
            // shape change must degrade to visible traces, never the
            // silent death this loop had (0 captures, 0 errors logged).
            const ev: any = (rawEv as any)?.event ?? rawEv
            const type: string = ev?.type ?? ""
            if (type && !seenTypes.has(type)) {
              seenTypes.add(type)
              trace({
                hook: "event",
                outcome: "seen",
                type,
                keys: Object.keys(ev ?? {}),
                dataKeys: Object.keys(ev?.data ?? ev?.properties ?? {}),
              })
            }
            // session.idle is in the schema but did not fire for
            // server-hosted sessions in practice (2026-12-15 trace:
            // execution.* and viewed arrived, idle never did);
            // session.execution.succeeded is the reliable turn-end
            // signal. The 90s debounce below absorbs double-fires.
            if (type !== "session.idle" && type !== "session.compacted" && type !== "session.execution.succeeded") continue
            const data: any = ev?.data ?? ev?.properties ?? {}
            const sid: string | undefined = data.sessionID || data.sessionId || ev?.sessionID
            if (!sid) {
              trace({ hook: "autostore", outcome: "no-session-id", type, dataKeys: Object.keys(data) })
              continue
            }
            // Every location instance in this server receives the same
            // event; storage is per-instance, so guard process-wide or
            // each instance writes its own duplicate episode.
            const guard: Map<string, number> = ((globalThis as any)[AUTOSTORE_GUARD] ??= new Map())
            if (Date.now() - (guard.get(sid) ?? 0) < 90_000) continue
            guard.set(sid, Date.now())
            // namespace: prefer event location dir, else instance default
            const evDir: string | undefined = ev?.location?.directory || data?.location?.directory
            const ns = evDir ? nsFromDir(evDir) : defaultNs
            // debounce: min 90s between auto-stores per session
            const lastKey = `autostore/${sid}`
            const last = ((await ctx.storage.get(lastKey)) as number | undefined) ?? 0
            if (Date.now() - last < 90_000) continue
            // build episode from logged prompts (robust, no fragile message parsing)
            const prompts = ((await ctx.storage.get(`prompts/${sid}`)) as string[] | undefined) ?? []
            let stored = ""
            if (type === "session.compacted") {
              const summary = clip(String(data.summary ?? prompts.slice(-3).join(" | ") ?? ""), 1000)
              if (summary.length < 20) continue
              stored = await storeText(`Session ${sid} compaction summary: ${summary}`, ns, 8000)
            } else {
              // session.idle: store last user intent (skip trivial)
              const lastPrompt = prompts[prompts.length - 1] ?? ""
              if (lastPrompt.length < 20) continue
              if (/^(hi|hello|hey|thanks|thank you|ok|okay)\.?$/i.test(lastPrompt.trim())) continue
              stored = await storeText(`Session ${sid} in ${ns}: user asked: ${clip(lastPrompt, 800)}`, ns, 8000)
            }
            await ctx.storage.set(lastKey, Date.now())
            trace({ hook: "autostore", outcome: "stored", sid, ns, type, id: stored.slice(0, 32) })
            // throttled consolidate: max once per 10 min per namespace
            const consKey = `consolidated/${ns}`
            const consLast = ((await ctx.storage.get(consKey)) as number | undefined) ?? 0
            if (Date.now() - consLast > 10 * 60_000) {
              await mem
                .call("memory_consolidate", { limit: 20 }, 30_000)
                .catch(() => cli(["consolidate", "--limit", "20"], 30000, ns).catch(() => ""))
              await ctx.storage.set(consKey, Date.now())
              trace({ hook: "autostore", outcome: "consolidated", ns })
            }
          } catch (inner) {
            trace({ hook: "autostore", outcome: "error", err: String(inner).slice(0, 200) })
          }
        }
      } catch (err) {
        trace({ hook: "autostore", outcome: "loop-ended", err: String(err).slice(0, 200) })
      }
    })()

    // ---- 5. Commands: /remember, /recall, /forget, /stats, /consolidate ----
    await ctx.command.transform((editor) => {
      editor.add({
        name: "remember",
        description: "Save text to long-term ai-memory and consolidate (prefix 'proc: trigger -> steps' to save a procedure)",
        execute: async ({ sessionID, prompt }: any) => {
          const text = String(prompt.text ?? "").replace(/^\/?remember\s+/, "").trim()
          if (!text || text === String(prompt.text ?? "").trim()) {
            await ctx.session.synthetic({ sessionID, text: "Usage: /remember <something worth keeping across sessions> | /remember proc: <trigger> -> <steps>" })
            return
          }
          await storeText(text, defaultNs, 8000)
          await mem
            .call("memory_consolidate", { limit: 20 }, 30_000)
            .catch(() => cli(["consolidate", "--limit", "20"], 30000, defaultNs).catch(() => ""))
          await ctx.session.synthetic({ sessionID, text: `Saved to ai-memory (ns=${defaultNs}) and consolidated.` })
        },
      })
      editor.add({
        name: "recall",
        description: "Recall long-term ai-memory for a query",
        execute: async ({ sessionID, prompt }: any) => {
          const q = String(prompt.text ?? "").replace(/^\/?recall\s+/, "").trim()
          if (!q || q === String(prompt.text ?? "").trim()) {
            await ctx.session.synthetic({ sessionID, text: "Usage: /recall <query>" })
            return
          }
          const out = await recallText(q, 5, defaultNs, 6000).catch((e) => ({
            text: `recall failed: ${String(e).slice(0, 200)}`,
            src: "error",
          }))
          await ctx.session.synthetic({ sessionID, text: out.text || "(no memories)" })
        },
      })
      editor.add({
        name: "forget",
        description: "Forget (soft-delete) memories matching text",
        execute: async ({ sessionID, prompt }: any) => {
          const q = String(prompt.text ?? "").replace(/^\/?forget\s+/, "").trim()
          if (!q || q === String(prompt.text ?? "").trim()) {
            await ctx.session.synthetic({ sessionID, text: "Usage: /forget <text to forget>" })
            return
          }
          const out = await cli(["forget", "--query", q], 15000, defaultNs).catch((e) => `forget failed: ${String(e).slice(0, 200)}`)
          await ctx.session.synthetic({ sessionID, text: `Forgot ${out} row(s) in ns=${defaultNs} (restorable 30d).` })
        },
      })
      editor.add({
        name: "stats",
        description: "Show ai-memory stats",
        execute: async ({ sessionID }: any) => {
          const out = await cli(["stats"], 15000, defaultNs).catch((e) => `stats failed: ${String(e).slice(0, 200)}`)
          await ctx.session.synthetic({ sessionID, text: out || "(no stats)" })
        },
      })
      editor.add({
        name: "consolidate",
        description: "Distill unprocessed episodes into facts",
        execute: async ({ sessionID }: any) => {
          const out = await mem
            .call("memory_consolidate", { limit: 50 }, 60_000)
            .then((r: any) => JSON.stringify(r))
            .catch(() => cli(["consolidate", "--limit", "50"], 30000, defaultNs).catch((e) => `consolidate failed: ${String(e).slice(0, 200)}`))
          await ctx.session.synthetic({ sessionID, text: out || "consolidated" })
        },
      })
    })

    return () => {
      controller.abort()
      releaseChild()
    }
  },
})
