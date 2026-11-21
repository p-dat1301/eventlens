// Polling loop used for run status and pending summaries:
// - one request in flight at a time (no overlap), each with its own AbortSignal;
// - delays grow with `delays(attempt)` (backoff) up to `maxAttempts`/`maxDurationMs`;
// - paused while the tab is hidden or the browser is offline; coming back
//   (visible and online) always runs one sync tick immediately, even when the
//   budget is spent, so a returning reader sees the current state;
// - `maxDurationMs` counts foreground time only (visible and online): a tab
//   left in the background or a laptop asleep does not use up the budget;
// - `stop()` aborts the in-flight request, clears every timer and listener.

export type PollOutcome = "continue" | "done"

export type Clock = {
  readonly now: () => number
  readonly setTimeout: (callback: () => void, ms: number) => unknown
  readonly clearTimeout: (handle: unknown) => void
}

export type Visibility = {
  readonly hidden: () => boolean
  readonly subscribe: (listener: () => void) => () => void
}

export type Network = {
  readonly online: () => boolean
  readonly subscribe: (listener: () => void) => () => void
}

export type PollerOptions = {
  readonly tick: (signal: AbortSignal) => Promise<PollOutcome>
  readonly delays: (attempt: number) => number
  readonly maxAttempts?: number
  readonly maxDurationMs?: number
  /** Called once when attempts/duration run out without a "done". */
  readonly onExhausted?: () => void
  /** Run the first tick immediately (default) or after delays(0). */
  readonly immediate?: boolean
  readonly clock?: Clock
  readonly visibility?: Visibility
  readonly network?: Network
}

const realClock: Clock = {
  now: () => Date.now(),
  setTimeout: (callback, ms) => window.setTimeout(callback, ms),
  clearTimeout: (handle) => window.clearTimeout(handle as number),
}

export const browserNetwork: Network = {
  online: () => typeof navigator === "undefined" || navigator.onLine !== false,
  subscribe: (listener) => {
    window.addEventListener("online", listener)
    window.addEventListener("offline", listener)
    return () => {
      window.removeEventListener("online", listener)
      window.removeEventListener("offline", listener)
    }
  },
}

export const documentVisibility: Visibility = {
  hidden: () => typeof document !== "undefined" && document.visibilityState === "hidden",
  subscribe: (listener) => {
    document.addEventListener("visibilitychange", listener)
    return () => document.removeEventListener("visibilitychange", listener)
  },
}

/** Backoff: base * factor^attempt, capped. */
export const backoff =
  (baseMs: number, factor: number, capMs: number) =>
  (attempt: number): number =>
    Math.min(capMs, Math.round(baseMs * factor ** attempt))

export const startPoller = (options: PollerOptions): (() => void) => {
  const clock = options.clock ?? realClock
  const visibility = options.visibility ?? documentVisibility
  const network = options.network ?? browserNetwork
  const paused = () => visibility.hidden() || !network.online()
  let attempt = 0
  let timer: unknown = null
  let controller: AbortController | null = null
  let stopped = false
  let inFlight = false
  let pendingWhilePaused = false
  // Foreground budget: time spent visible and online.
  let spentMs = 0
  let activeSince: number | null = paused() ? null : clock.now()

  const elapsed = () => spentMs + (activeSince === null ? 0 : clock.now() - activeSince)

  const exhausted = () =>
    (options.maxAttempts !== undefined && attempt >= options.maxAttempts) ||
    (options.maxDurationMs !== undefined && elapsed() >= options.maxDurationMs)

  const finish = () => {
    stopped = true
    unsubscribeVisibility()
    unsubscribeNetwork()
  }

  const schedule = (ms: number) => {
    if (stopped) return
    timer = clock.setTimeout(() => {
      timer = null
      void run(false)
    }, ms)
  }

  /** `resumed`: the sync tick owed to a reader coming back (skips the budget check). */
  const run = async (resumed: boolean) => {
    if (stopped || inFlight) return
    if (paused()) {
      pendingWhilePaused = true
      return
    }
    if (!resumed && exhausted()) {
      finish()
      options.onExhausted?.()
      return
    }
    inFlight = true
    controller = new AbortController()
    let outcome: PollOutcome = "continue"
    try {
      outcome = await options.tick(controller.signal)
    } catch {
      outcome = "continue"
    } finally {
      inFlight = false
      controller = null
    }
    if (stopped) return
    if (outcome === "done") {
      finish()
      return
    }
    attempt += 1
    schedule(options.delays(attempt))
  }

  const onChange = () => {
    if (stopped) return
    if (paused()) {
      if (activeSince !== null) spentMs += clock.now() - activeSince
      activeSince = null
      return
    }
    if (activeSince === null) activeSince = clock.now()
    // Back in view / online: sync now instead of waiting for the remaining delay.
    if (pendingWhilePaused || timer !== null) {
      pendingWhilePaused = false
      if (timer !== null) {
        clock.clearTimeout(timer)
        timer = null
      }
      void run(true)
    }
  }
  const unsubscribeVisibility = visibility.subscribe(onChange)
  const unsubscribeNetwork = network.subscribe(onChange)

  if (options.immediate === false) schedule(options.delays(0))
  else void run(false)

  return () => {
    if (timer !== null) clock.clearTimeout(timer)
    timer = null
    controller?.abort()
    finish()
  }
}
