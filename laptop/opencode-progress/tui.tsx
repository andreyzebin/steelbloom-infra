import { Plugin } from "@opencode/plugin/tui"
import { Show, createSignal } from "solid-js"

type Estimate = {
  elapsed_seconds: number
  total_seconds?: number
  remaining_seconds?: number
  samples?: number
  measured_samples?: number
  extrapolated?: boolean
  size_known?: boolean
  exceeded?: boolean
}

type Job = { id: string; model: string; phase: string; kind: string; state: string
  cancellable?: boolean; cancel_requested?: boolean }

type Status = {
  active_job?: Job | null
  active_job_estimate?: Estimate | null
  allocation?: { kind: string; model: string; phase?: string; elapsed_seconds?: number } | null
  inference?: {
    selected_model?: string
    waiting_requests?: number
    automatic_window?: { available: boolean } | null
    activity?: { phase: string; prompt_tokens: number; prefill_done: number; prefill_total: number
      cached_tokens: number | null } | null
  }
}

const phases: Record<string, string> = {
  starting: "подготовка GPU",
  allocating: "загрузка модели",
  rendering: "рендер",
  interactive_handoff: "пауза для чата",
  restoring: "возврат GPU",
  recovering: "восстановление",
}
const kinds: Record<string, string> = { video: "Видео", image: "Изображение" }

function renderStatus(status: Status, sessionModel?: string) {
  const job = status.active_job
  const activity = status.inference?.activity
  const allocation = status.allocation
  const chatModel = allocation?.kind === "inference" ? allocation.model : undefined
  const otherModel = chatModel && sessionModel && chatModel !== sessionModel
  const waiting = status.inference?.waiting_requests ?? 0
  const queue = waiting > 0 ? ` · ждут допуска ${waiting}` : ""
  if (chatModel && allocation?.phase === "switching") {
    const elapsed = allocation.elapsed_seconds === undefined
      ? ""
      : ` · ${Math.floor(allocation.elapsed_seconds)} с`
    return `GPU · переключение на ${chatModel}${elapsed}${queue}`
  }
  if (activity?.phase === "prefill") {
    const owner = otherModel ? `GPU занята · другая LLM · ${chatModel} · ` : ""
    if (!activity.prefill_total) return `${owner}Префилл на сервере · подготовка контекста${queue}`
    const progress = `${activity.prefill_done.toLocaleString("ru-RU")} / ${activity.prefill_total.toLocaleString("ru-RU")} ток.`
    const prefill = activity.cached_tokens === 0
      ? `Префилл с нуля · ${progress}`
      : `Префилл · ${progress} · из кэша ${activity.cached_tokens?.toLocaleString("ru-RU") ?? "—"}`
    return `${owner}${prefill}${queue}`
  }
  if (chatModel && (otherModel || !job)) {
    return `GPU занята · ${otherModel ? "другая LLM · " : "LLM · "}${chatModel}${queue}`
  }
  if (!job) return waiting > 0 ? `GPU · ждут допуска ${waiting}` : ""
  const kind = kinds[job.kind] ?? "Задача"
  if (job.cancel_requested) return `${kind} · отмена · ${job.model}`
  const header = `${kind} · ${phases[job.phase] ?? job.phase} · ${job.model}`
  if (job.phase !== "rendering") return header
  const estimate = status.active_job_estimate
  if (!estimate?.total_seconds || estimate.remaining_seconds === undefined) {
    return `${kind} · мало данных для ETA · ${job.model}`
  }
  if (estimate.exceeded) return `${kind} · дольше оценки · ${job.model}`
  const width = 8
  const filled = Math.min(width - 1, Math.floor(width * estimate.elapsed_seconds / estimate.total_seconds))
  const bar = "█".repeat(filled) + "░".repeat(width - filled)
  const seconds = Math.max(5, Math.ceil(estimate.remaining_seconds / 5) * 5)
  const minutes = Math.floor(seconds / 60)
  const remainder = seconds % 60
  const remaining = minutes ? `${minutes} мин${remainder ? ` ${remainder} с` : ""}` : `${seconds} с`
  const samples = estimate.samples ?? 0
  const uncertain = estimate.extrapolated || estimate.size_known === false
    || samples <= 1 || (estimate.measured_samples ?? 0) < samples / 2
  return `${kind}  ${bar}  ≈ ${remaining} · ${job.model}${uncertain ? " · грубо" : ""}`
}

export default Plugin.define({
  id: "steelbloom.progress",
  setup(context) {
    const endpoint = context.options.statusUrl
    if (typeof endpoint !== "string") return
    const [status, setStatus] = createSignal<Status>({})
    const [cancelling, setCancelling] = createSignal(false)
    const [asking, setAsking] = createSignal(false)
    const [waitingForAnswer, setWaitingForAnswer] = createSignal(false)
    const jobsURL = new URL("./jobs/", endpoint)
    const chatURL = new URL("../../v1/chat/completions", endpoint)
    const lifecycle = new AbortController()
    let stopped = false
    let timer: ReturnType<typeof setTimeout>
    async function poll() {
      try {
        const response = await fetch(endpoint, { signal: AbortSignal.timeout(1500) })
        if (!response.ok) throw new Error("Status unavailable")
        const snapshot: Status = await response.json()
        if (!stopped) setStatus(snapshot)
      } catch {
        if (!stopped) setStatus({})
      }
      const current = status()
      if (!stopped) timer = setTimeout(
        poll, current.active_job || current.allocation || current.inference?.waiting_requests ? 2000 : 5000,
      )
    }
    void poll()
    async function cancel(job: Job) {
      if (cancelling() || stopped) return
      setCancelling(true)
      try {
        const confirmed = await context.ui.dialog.confirm({
          title: "Прервать задачу на сервере?",
          message: `${job.model} · ${job.id}. Текущий результат не будет опубликован.`,
          label: { confirm: "Прервать задачу", cancel: "Продолжить" },
        })
        if (!confirmed || stopped) return
        const response = await fetch(new URL(`${encodeURIComponent(job.id)}/cancel`, jobsURL), {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ allow_running: true }),
          signal: AbortSignal.any([lifecycle.signal, AbortSignal.timeout(5000)]),
        })
        if (!response.ok) {
          const problem = await response.json().catch(() => undefined)
          throw new Error(problem?.detail ?? `HTTP ${response.status}`)
        }
        const result: Job = await response.json()
        setStatus((current) => current.active_job?.id === job.id ? {
          ...current, active_job: result.state === "cancelled" ? null : result,
        } : current)
        context.ui.toast.show({
          message: result.state === "cancelled" ? "Задача отменена" : "Планировщик принял запрос на отмену",
          variant: "success",
        })
      } catch (error) {
        if (!stopped) context.ui.toast.show({ message: `Не удалось подтвердить отмену: ${error}`, variant: "error" })
      } finally {
        setCancelling(false)
      }
    }

    async function ask(input?: string) {
      const { active_job: job, inference } = status()
      if (!job || !inference?.selected_model || !inference.automatic_window?.available || asking()) return
      setAsking(true)
      try {
        const question = input?.trim() || (await context.ui.dialog.prompt({
          title: "Короткий вопрос во время рендера",
          placeholder: "Вопрос к модели или просьба отменить рендер",
        }))?.trim()
        if (!question || stopped) return
        setWaitingForAnswer(true)
        const response = await fetch(chatURL, {
          method: "POST",
          headers: {
            "Content-Type": "application/json",
            "X-Steelbloom-Window": job.id,
            "Idempotency-Key": crypto.randomUUID(),
          },
          body: JSON.stringify({
            model: inference.selected_model,
            messages: [
              { role: "system", content: `Это отдельный короткий вопрос во время рендера. Текущая задача ${job.id}, модель рендера ${job.model}. Вызови cancel_current_render только при явной просьбе пользователя отменить эту задачу. Иначе просто кратко ответь на вопрос.` },
              { role: "user", content: question },
            ],
            tools: [{
              type: "function",
              function: {
                name: "cancel_current_render",
                description: "Предложить отменить именно текущий рендер после явной просьбы пользователя.",
                parameters: { type: "object", properties: {}, additionalProperties: false },
              },
            }],
            max_tokens: 256,
            reasoning_effort: "off",
          }),
          signal: AbortSignal.any([lifecycle.signal, AbortSignal.timeout(190_000)]),
        })
        const result = await response.json().catch(() => undefined)
        setWaitingForAnswer(false)
        if (!response.ok) throw new Error(result?.error?.message ?? `HTTP ${response.status}`)
        const message = result?.choices?.[0]?.message
        if (stopped) return
        if (message?.tool_calls?.some((tool: {function?: {name?: string}}) => tool.function?.name === "cancel_current_render")) {
          await cancel(job)
        } else if (typeof message?.content === "string" && message.content.trim()) {
          await context.ui.dialog.alert({ title: "Ответ из окна GPU", message: message.content })
        } else {
          throw new Error("Сервер не вернул ответ")
        }
      } catch (error) {
        if (!stopped) context.ui.toast.show({ message: `Вопрос не выполнен: ${error}`, variant: "error" })
      } finally {
        setWaitingForAnswer(false)
        setAsking(false)
      }
    }

    context.keymap.layer(() => ({
      mode: "global",
      commands: [{
        id: "steelbloom.cancelActiveJob",
        title: "Отменить текущую задачу Steelbloom",
        group: "Steelbloom",
        palette: true,
        enabled: () => !cancelling() && status().active_job?.cancellable === true,
        async run() {
          const job = status().active_job
          if (job?.cancellable) await cancel(job)
        },
      }, {
        id: "steelbloom.askDuringRender",
        title: "Короткий вопрос во время рендера",
        group: "Steelbloom",
        palette: true,
        slash: { name: "gpu", arguments: true },
        enabled: () => !asking() && status().inference?.automatic_window?.available === true,
        run: ask,
      }],
    }))
    const unregister = context.ui.slot({
      prepend: "session.composer.top",
      render: ({ sessionID }) => {
        const label = () => renderStatus(status(), context.data.session.get(sessionID)?.model?.id)
        return (
          <Show when={label()}>
            <box flexDirection="row" gap={1}>
              <text fg={context.theme.text.base} flexShrink={1} wrapMode="none" truncate>{label()}
                {waitingForAnswer() && !status().inference?.activity ? " · чат ждёт ответа" : ""}
              </text>
              <Show when={status().active_job?.cancellable && !cancelling() ? status().active_job : undefined} keyed>
                {(job) => (
                  <text fg="#f87171" flexShrink={0} onMouseUp={(event) => {
                    if (event.button !== 0) return
                    event.stopPropagation()
                    void cancel(job)
                  }}>[Отменить]</text>
                )}
              </Show>
            </box>
          </Show>
        )
      },
    })
    return () => {
      stopped = true
      lifecycle.abort()
      clearTimeout(timer)
      unregister()
    }
  },
})
