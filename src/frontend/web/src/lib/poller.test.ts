import { describe, expect, test } from "bun:test"

import { fakeClock, fakeNetwork, fakeVisibility } from "../test/fake-time"
import { backoff, type PollOutcome, startPoller } from "./poller"

const flush = async () => {
  for (let i = 0; i < 4; i += 1) await Promise.resolve()
}

describe("poller", () => {
  test("backs off between ticks and stops on done", async () => {
    const { clock, advance, pending } = fakeClock()
    const { visibility } = fakeVisibility()
    const outcomes: PollOutcome[] = ["continue", "continue", "done"]
    let ticks = 0
    startPoller({
      clock,
      visibility,
      delays: backoff(1000, 2, 5000),
      tick: async () => {
        ticks += 1
        return outcomes.shift() ?? "done"
      },
    })
    await flush()
    expect(ticks).toBe(1)
    expect(pending()).toEqual([2000])
    await advance(2000)
    await flush()
    expect(ticks).toBe(2)
    expect(pending()).toEqual([4000])
    await advance(4000)
    await flush()
    expect(ticks).toBe(3)
    expect(pending()).toEqual([])
  })

  test("never overlaps: a slow tick holds the next one", async () => {
    const { clock, advance, pending } = fakeClock()
    const { visibility, set } = fakeVisibility()
    let release: (value: PollOutcome) => void = () => undefined
    let ticks = 0
    startPoller({
      clock,
      visibility,
      delays: () => 100,
      tick: () => {
        ticks += 1
        return new Promise<PollOutcome>((resolve) => {
          release = resolve
        })
      },
    })
    await flush()
    // Visibility churn while a tick is in flight must not start another one.
    set(true)
    set(false)
    await advance(1000)
    expect(ticks).toBe(1)
    expect(pending()).toEqual([])
    release("continue")
    await flush()
    expect(pending()).toEqual([100])
  })

  test("pauses while hidden and syncs immediately when visible again", async () => {
    const { clock, advance } = fakeClock()
    const { visibility, set } = fakeVisibility()
    let ticks = 0
    startPoller({
      clock,
      visibility,
      delays: () => 1000,
      tick: async () => {
        ticks += 1
        return "continue"
      },
    })
    await flush()
    expect(ticks).toBe(1)
    set(true)
    await advance(5000)
    await flush()
    expect(ticks).toBe(1)
    set(false)
    await flush()
    expect(ticks).toBe(2)
  })

  test("stop aborts the in-flight request, clears timers and unsubscribes", async () => {
    const { clock, pending } = fakeClock()
    const { visibility, listeners } = fakeVisibility()
    let signal: AbortSignal | null = null
    const stop = startPoller({
      clock,
      visibility,
      delays: () => 1000,
      tick: (given) => {
        signal = given
        return new Promise<PollOutcome>(() => undefined)
      },
    })
    await flush()
    stop()
    expect(signal).not.toBeNull()
    expect((signal as AbortSignal | null)?.aborted).toBe(true)
    expect(pending()).toEqual([])
    expect(listeners.size).toBe(0)
  })

  test("reports exhaustion once after the attempt budget", async () => {
    const { clock, advance } = fakeClock()
    const { visibility } = fakeVisibility()
    let exhausted = 0
    let ticks = 0
    startPoller({
      clock,
      visibility,
      delays: () => 10,
      maxAttempts: 3,
      tick: async () => {
        ticks += 1
        return "continue"
      },
      onExhausted: () => {
        exhausted += 1
      },
    })
    for (let i = 0; i < 6; i += 1) {
      await flush()
      await advance(10)
    }
    expect(ticks).toBe(3)
    expect(exhausted).toBe(1)
  })
})

// R2 (docs/review-repo-20261104.md): the monitoring budget is foreground,
// online time; returning to the tab or the network always syncs first.
describe("poller — foreground budget", () => {
  const counting = () => {
    const state = { ticks: 0, exhausted: 0 }
    return {
      state,
      tick: async () => {
        state.ticks += 1
        return "continue" as PollOutcome
      },
      onExhausted: () => {
        state.exhausted += 1
      },
    }
  }

  test("returning after 12 hidden minutes syncs once instead of giving up", async () => {
    const time = fakeClock()
    const tab = fakeVisibility()
    const { state, tick, onExhausted } = counting()
    const stop = startPoller({
      clock: time.clock,
      visibility: tab.visibility,
      network: fakeNetwork().network,
      delays: () => 1000,
      maxDurationMs: 660_000,
      tick,
      onExhausted,
    })
    await flush()
    tab.set(true)
    await time.advance(1000) // due while hidden: deferred
    time.jump(719_000)
    tab.set(false)
    await flush()
    expect(state.ticks).toBe(2)
    expect(state.exhausted).toBe(0)
    expect(tab.listeners.size).toBe(1)
    stop()
  })

  test("only foreground time counts toward the budget", async () => {
    const time = fakeClock()
    const tab = fakeVisibility()
    const { state, tick, onExhausted } = counting()
    startPoller({
      clock: time.clock,
      visibility: tab.visibility,
      network: fakeNetwork().network,
      delays: () => 1000,
      maxDurationMs: 5_000,
      tick,
      onExhausted,
    })
    await flush()
    await time.advance(1000)
    tab.set(true)
    time.jump(60_000)
    tab.set(false)
    await flush()
    // 1 s visible so far: hidden minute ignored, polling continues.
    expect(state.exhausted).toBe(0)
    for (let i = 0; i < 6; i += 1) {
      await time.advance(1000)
      await flush()
    }
    expect(state.exhausted).toBe(1)
    const after = state.ticks
    await time.advance(5000)
    expect(state.ticks).toBe(after)
  })

  test("offline pauses without spending the budget; reconnect syncs immediately", async () => {
    const time = fakeClock()
    const net = fakeNetwork()
    const { state, tick, onExhausted } = counting()
    const stop = startPoller({
      clock: time.clock,
      visibility: fakeVisibility().visibility,
      network: net.network,
      delays: () => 1000,
      maxDurationMs: 5_000,
      tick,
      onExhausted,
    })
    await flush()
    net.set(false)
    await time.advance(1000)
    time.jump(600_000)
    expect(state.ticks).toBe(1)
    net.set(true)
    await flush()
    expect(state.ticks).toBe(2)
    expect(state.exhausted).toBe(0)
    stop()
    expect(net.listeners.size).toBe(0)
  })

  test("coming back while a request is in flight never starts a second one", async () => {
    const time = fakeClock()
    const tab = fakeVisibility()
    let inFlight = 0
    let peak = 0
    let release: (outcome: PollOutcome) => void = () => undefined
    const stop = startPoller({
      clock: time.clock,
      visibility: tab.visibility,
      network: fakeNetwork().network,
      delays: () => 1000,
      tick: () => {
        inFlight += 1
        peak = Math.max(peak, inFlight)
        return new Promise<PollOutcome>((resolve) => {
          release = (outcome) => {
            inFlight -= 1
            resolve(outcome)
          }
        })
      },
    })
    await flush()
    tab.set(true)
    tab.set(false)
    tab.set(true)
    tab.set(false)
    await flush()
    expect(peak).toBe(1)
    release("continue")
    await flush()
    stop()
  })
})
