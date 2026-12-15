// Plugin smoke tests: fake ctx, no ST child, no real DB.
// Env must be set BEFORE importing index.ts (constants read at load).
// Run: node --test test/   (from integrations/opencode, after npm install)
import { test } from "node:test"
import assert from "node:assert/strict"

process.env.AI_MEMORY_PLUGIN_MCP = "off" // never spawn the ST child
process.env.AI_MEMORY_PROJECT = "/nonexistent-ai-memory-test"
process.env.AI_MEMORY_DB = "/tmp/ai-memory-plugin-test.db"
process.env.AI_MEMORY_UV = "/bin/false" // CLI fallback fails fast -> caught -> ""
process.env.AI_MEMORY_HOOK_TRACE = "/tmp/ai-memory-plugin-test-trace.log"

const plugin = (await import("../index.ts")).default

function fakeCtx(dir, events) {
  const hooks = {}
  const storage = new Map()
  const commands = []
  const synthetic = []
  const ctx = {
    options: {},
    location: { directory: dir },
    session: {
      hook: async (name, fn) => {
        ;(hooks[name] ??= []).push(fn)
      },
      synthetic: async (msg) => {
        synthetic.push(msg)
      },
    },
    storage: {
      get: async (k) => storage.get(k),
      set: async (k, v) => {
        storage.set(k, v)
      },
    },
    event: {
      subscribe: async function* () {
        for (const ev of events ?? []) yield ev
        await new Promise(() => {}) // stay open like the real bus
      },
    },
    command: {
      transform: async (fn) => {
        await fn({ add: (c) => commands.push(c) })
      },
    },
  }
  return { ctx, hooks, storage, commands, synthetic }
}

function sharedMap() {
  return globalThis[Symbol.for("ai-memory.sharedChild.v1")]
}

test("plugin shape", () => {
  assert.equal(plugin.id, "ai-memory")
  assert.equal(typeof plugin.setup, "function")
})

test("singleton: two setups share one child, refcounted teardown", async () => {
  const a = fakeCtx("/home/llm")
  const b = fakeCtx("/home/llm/.config/opencode")
  const cleanA = await plugin.setup(a.ctx)
  const cleanB = await plugin.setup(b.ctx)
  const map = sharedMap()
  assert.equal(map.size, 1, "one shared entry per server")
  const [entry] = [...map.values()]
  assert.equal(entry.refs, 2)
  cleanA()
  assert.equal(entry.refs, 1, "first teardown must not kill the shared child")
  cleanB()
  assert.equal(entry.refs, 0)
})

test("briefing: empty recall still marks session briefed (no per-call retry)", async () => {
  const f = fakeCtx("/home/llm")
  const clean = await plugin.setup(f.ctx)
  const event = { sessionID: "ses_test_empty", system: [] }
  await f.hooks.context[0](event)
  assert.equal(event.system.length, 0)
  assert.equal(f.storage.get("briefed/ses_test_empty"), true)
  clean()
})

test("prompt hook: skips synthetic prompts without logging them", async () => {
  const f = fakeCtx("/home/llm")
  const clean = await plugin.setup(f.ctx)
  const before = "please refactor the plugin singleton child handling"
  const ev1 = { sessionID: "ses_test_syn", metadata: { source: "synthetic" }, prompt: { text: before } }
  await f.hooks.prompt[0](ev1)
  assert.equal(ev1.prompt.text, before)
  const ev2 = { sessionID: "ses_test_syn", prompt: { text: before, synthetic: true } }
  await f.hooks.prompt[0](ev2)
  assert.equal(ev2.prompt.text, before)
  assert.equal(f.storage.get("prompts/ses_test_syn"), undefined, "synthetic prompts must not be logged for auto-capture")
  clean()
})

test("prompt hook: skips replays of its own injection", async () => {
  const f = fakeCtx("/home/llm")
  const clean = await plugin.setup(f.ctx)
  const text = "[Relevant memory ns=default]\n0.5 [fact] something\n\noriginal user text here"
  const ev = { sessionID: "ses_test_replay", prompt: { text } }
  await f.hooks.prompt[0](ev)
  assert.equal(ev.prompt.text, text)
  clean()
})

test("prompt hook: no hits -> text unchanged, no crash", async () => {
  const f = fakeCtx("/home/llm")
  const clean = await plugin.setup(f.ctx)
  const before = "a perfectly ordinary long user prompt about databases"
  const ev = { sessionID: "ses_test_plain", prompt: { text: before } }
  await f.hooks.prompt[0](ev)
  assert.equal(ev.prompt.text, before)
  clean()
})

test("autostore captures last prompt on session.execution.succeeded", async () => {
  const sid = "ses_test_autostore"
  const f = fakeCtx("/home/llm", [
    { type: "session.execution.succeeded", data: { sessionID: sid }, location: { directory: "/home/llm" } },
  ])
  await f.ctx.storage.set(`prompts/${sid}`, ["please fix the singleton child handling in the plugin"])
  const clean = await plugin.setup(f.ctx)
  // Event loop is async/void: poll for the debounce stamp it sets after storing.
  const deadline = Date.now() + 5000
  while (Date.now() < deadline && !f.storage.get(`autostore/${sid}`)) {
    await new Promise((r) => setTimeout(r, 25))
  }
  assert.equal(typeof f.storage.get(`autostore/${sid}`), "number")
  clean()
})

test("commands registered: remember/recall/forget/stats/consolidate", async () => {
  const f = fakeCtx("/home/llm")
  const clean = await plugin.setup(f.ctx)
  assert.deepEqual(
    f.commands.map((c) => c.name).sort(),
    ["consolidate", "forget", "recall", "remember", "stats"],
  )
  clean()
})
