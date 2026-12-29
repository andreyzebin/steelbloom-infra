import { Plugin } from "@opencode/plugin"
import { createHash } from "node:crypto"
import { setTimeout as sleep } from "node:timers/promises"

const terminal = new Set(["succeeded", "failed", "cancelled"])
const jobID = /^[a-zA-Z0-9_-]{1,64}$/
const leaseMs = 45_000
const inputSchema = {
  type: "object",
  properties: {
    model: { type: "string" },
    input: { type: "object" },
    request_id: { type: "string", pattern: jobID.source },
    seed: { type: "integer", minimum: 0 },
    timeout_seconds: { type: "integer", minimum: 10, maximum: 1800 },
  },
  required: ["model", "input", "request_id"],
  additionalProperties: false,
}

class SchedulerError extends Error {
  constructor(status, detail) {
    super(`Steelbloom HTTP ${status}: ${detail}`)
    this.status = status
  }
}

function jobResult(job) {
  return { content: JSON.stringify(job) }
}

export default Plugin.define({
  id: "steelbloom.continuation",
  async setup(ctx) {
    const { apiUrl, providerID, compactionThinkingBudget } = ctx.options
    if (typeof apiUrl !== "string" || typeof providerID !== "string") {
      throw new Error("Steelbloom continuation requires apiUrl and providerID")
    }
    if (compactionThinkingBudget !== undefined &&
        (!Number.isSafeInteger(compactionThinkingBudget) || compactionThinkingBudget <= 0)) {
      throw new Error("Steelbloom compactionThinkingBudget must be a positive integer")
    }
    const base = new URL(apiUrl)
    const endpoint = (path) => new URL(base.pathname.replace(/\/$/, "") + path, base)
    const lifecycle = new AbortController()
    const active = new Set()
    const registering = new Set()
    const scheduler = createHash("sha256").update(base.href).digest("hex").slice(0, 16)
    const prefix = `watch/${ctx.location.project.id}/${scheduler}/`
    const entry = (sessionID, id) => `${prefix}${sessionID}/${id}`
    const retryKey = (sessionID) => `retry/${ctx.location.project.id}/${scheduler}/${sessionID}`
    const jobPath = (id) => `/jobs/${id}`

    async function read(url, signal, options = {}, timeout = 5_000) {
      const response = await fetch(url, { ...options, signal: AbortSignal.any([signal, AbortSignal.timeout(timeout)]) })
      const data = await response.json().catch(() => undefined)
      if (!response.ok) throw new SchedulerError(response.status, data?.detail ?? response.statusText)
      if (!data) throw new Error("Steelbloom returned no status")
      return data
    }

    async function awaitAdmission(signal) {
      let blocked = false
      let lastStatus = Date.now()
      let readySince
      while (true) {
        signal.throwIfAborted()
        try {
          const status = await read(endpoint("/status"), signal)
          lastStatus = Date.now()
          if (status.draining) return // The gateway supplies the shutdown response.
          if (status.inference.admission_open) {
            if (!blocked) return
            readySince ??= Date.now()
            const health = await read(new URL("/health", base), signal)
            if (health.ready) return
          } else readySince = undefined
          blocked = true
        } catch {
          signal.throwIfAborted()
          if (!blocked || Date.now() - lastStatus > 90_000) return
        }
        if (readySince && Date.now() - readySince > 90_000) return
        await sleep(2500, undefined, { signal })
      }
    }

    async function submit(input, signal) {
      const { request_id, ...payload } = input
      let retried = false
      while (true) {
        try {
          return await read(endpoint("/jobs"), signal, {
            method: "POST",
            headers: { "Content-Type": "application/json", "Idempotency-Key": request_id },
            body: JSON.stringify(payload),
          })
        } catch (error) {
          signal.throwIfAborted()
          if (error instanceof SchedulerError && error.status < 500) throw error
          if (!retried) {
            retried = true
            await sleep(2500, undefined, { signal })
          } else {
            throw error
          }
        }
      }
    }

    async function observe(id, signal) {
      return read(endpoint(jobPath(id) + "?wait=15"), signal, {}, 20_000)
    }

    async function recordOutcome(sessionID, job) {
      if (job.state === "failed" || job.state === "cancelled") {
        await ctx.storage.set(retryKey(sessionID), { jobID: job.id, state: job.state })
      }
    }

    function tool(mode) {
      const detached = mode === "submit_job"
      return {
        name: mode,
        description: detached
          ? "Register a Steelbloom background job. Its terminal state is delivered to this OpenCode session."
          : "Register and await a Steelbloom job. Returns its terminal state and available artifacts.",
        input: inputSchema,
        options: { namespace: "steelbloom", codemode: true },
        async execute(input, context) {
          const id = input.request_id
          if (!jobID.test(id)) throw new Error("Invalid Steelbloom request ID")
          const source = { type: "tool", messageID: context.messageID, id: context.id }
          await ctx.permission.assert({
            sessionID: context.sessionID, agent: context.agent,
            source,
            action: `steelbloom_${mode}`, resources: [input.model], save: ["*"],
          })
          const key = entry(context.sessionID, id)
          const signal = AbortSignal.any([context.signal, lifecycle.signal])
          const record = { sessionID: context.sessionID, jobID: id, lease: Date.now() + leaseMs }
          if (registering.has(context.sessionID)) throw new Error("This session is already registering a job")
          registering.add(context.sessionID)
          let retry
          try {
            if (active.has(key) || await ctx.storage.get(key)) throw new Error("This session is already observing the job")
            const watching = await ctx.storage.scan({ prefix: entry(context.sessionID, ""), limit: 1 })
            retry = await ctx.storage.get(retryKey(context.sessionID))
            if ((retry && retry.jobID !== id) || watching.entries.length > 0) {
              await ctx.permission.assert({
                sessionID: context.sessionID, agent: context.agent, source,
                action: "steelbloom_retry_job", resources: [id], save: [id],
                metadata: { model: input.model, previous: retry ?? undefined },
              })
            }
            signal.throwIfAborted()
            await ctx.storage.set(key, { ...record, lease: Date.now() + leaseMs })
            active.add(key)
          } finally {
            registering.delete(context.sessionID)
          }
          try {
            let job = await submit(input, signal)
            if (retry && retry.jobID !== id) await ctx.storage.remove(retryKey(context.sessionID))
            if (detached) {
              if (terminal.has(job.state)) {
                await recordOutcome(context.sessionID, job)
                await ctx.storage.remove(key)
              } else await ctx.storage.set(key, { ...record, lease: 0 })
              return jobResult(job)
            }
            let reported
            let lastStatus = Date.now()
            while (!terminal.has(job.state)) {
              if (reported !== job.state) {
                reported = job.state
                await context.progress({ status: `Steelbloom · ${job.state} · ${id}` })
              }
              await ctx.storage.set(key, { ...record, lease: Date.now() + leaseMs })
              try {
                job = await observe(id, signal)
                lastStatus = Date.now()
              } catch (error) {
                signal.throwIfAborted()
                if (Date.now() - lastStatus > 90_000) throw error
                await sleep(3500, undefined, { signal })
              }
            }
            await recordOutcome(context.sessionID, job)
            await ctx.storage.remove(key)
            return jobResult(job)
          } catch (error) {
            if (!lifecycle.signal.aborted) {
              if (context.signal.aborted) {
                await ctx.storage.set(key, { ...record, lease: 0, suppressResume: true })
              } else if (error instanceof SchedulerError && error.status < 500) {
                await ctx.storage.remove(key)
              } else {
                await ctx.storage.set(key, { ...record, lease: 0 })
              }
            }
            throw error
          } finally {
            active.delete(key)
          }
        },
      }
    }

    async function deliverPending() {
      if (lifecycle.signal.aborted) return
      let after
      do {
        const batch = await ctx.storage.scan({ prefix, after, limit: 50 })
        for (const { key, value } of batch.entries) {
          if (!value || !jobID.test(value.jobID) || value.lease > Date.now() || active.has(key)) continue
          active.add(key)
          try {
            const job = await read(endpoint(jobPath(value.jobID)), lifecycle.signal).catch(async (error) => {
              if (!(error instanceof SchedulerError && error.status === 404)) throw error
              await ctx.storage.remove(key)
              return undefined
            })
            if (!job) continue
            if (!terminal.has(job.state)) continue
            await recordOutcome(value.sessionID, job)
            const resume = job.state === "succeeded" && !value.suppressResume
            if (resume) {
              const session = await ctx.session.get({ sessionID: value.sessionID })
              if (!session.model || session.model.providerID === providerID) {
                const status = await read(endpoint("/status"), lifecycle.signal)
                if (!status.inference.admission_open) continue
                const health = await read(new URL("/health", base), lifecycle.signal)
                if (!health.ready) continue
              }
            }
            const hash = createHash("sha256").update(key).digest("hex").slice(0, 26)
            await ctx.session.synthetic({
              sessionID: value.sessionID, id: `msg_${hash}`, delivery: "queue", resume,
              description: `Steelbloom · ${job.state}`,
              text: `Событие Steelbloom для фоновой задачи из этой сессии: ${JSON.stringify(job)}`,
            })
            await ctx.storage.remove(key)
          } catch (error) {
            if (!lifecycle.signal.aborted) {
              console.warn("Steelbloom background delivery deferred", error)
            }
          } finally {
            active.delete(key)
          }
        }
        after = batch.next
      } while (after && !lifecycle.signal.aborted)
    }

    await ctx.tool.transform((editor) => {
      editor.namespace({ name: "steelbloom", description: "Steelbloom GPU scheduler" })
      editor.remove("steelbloom_generate_image")
      editor.remove("steelbloom_generate_video")
      editor.add(tool("run_job"))
      editor.add(tool("submit_job"))
    })

    if (compactionThinkingBudget !== undefined) {
      await ctx.session.hook("compaction", (event) => {
        event.options.thinking_budget = compactionThinkingBudget
      }, { providerID })
    }

    await ctx.session.hook("http.request", async (event) => {
      if (event.request.headers.has("X-Steelbloom-Interrupt")) return
      const signal = event.request.signal
        ? AbortSignal.any([event.request.signal, lifecycle.signal]) : lifecycle.signal
      await awaitAdmission(signal)
    }, { providerID })

    let timer
    async function tick() {
      try {
        await deliverPending()
      } catch (error) {
        if (!lifecycle.signal.aborted) console.warn("Steelbloom observer unavailable", error)
      }
      if (!lifecycle.signal.aborted) timer = setTimeout(tick, 5000)
    }
    timer = setTimeout(tick, 1000)
    return () => {
      lifecycle.abort()
      clearTimeout(timer)
    }
  },
})
