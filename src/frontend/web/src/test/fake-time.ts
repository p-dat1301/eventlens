import type { Clock, Network, Visibility } from "../lib/poller"

// Deterministic timing for pollers: timers fire only when the test advances
// time; tab visibility and connectivity change only when the test says so.

export const fakeClock = () => {
  let now = 0
  let id = 0
  const timers = new Map<number, { at: number; callback: () => void }>()
  const clock: Clock = {
    now: () => now,
    setTimeout: (callback, ms) => {
      id += 1
      timers.set(id, { at: now + ms, callback })
      return id
    },
    clearTimeout: (handle) => {
      timers.delete(handle as number)
    },
  }
  /** Moves time forward without firing timers (sleep, hidden tab). */
  const jump = (ms: number) => {
    now += ms
  }
  const advance = async (ms: number) => {
    now += ms
    for (const [key, timer] of [...timers]) {
      if (timer.at <= now) {
        timers.delete(key)
        timer.callback()
      }
    }
    await Promise.resolve()
    await Promise.resolve()
  }
  return {
    clock,
    advance,
    jump,
    now: () => now,
    pending: () => [...timers.values()].map((t) => t.at - now),
  }
}

const switchable = () => {
  const listeners = new Set<() => void>()
  return {
    listeners,
    subscribe: (listener: () => void) => {
      listeners.add(listener)
      return () => {
        listeners.delete(listener)
      }
    },
    emit: () => {
      for (const listener of [...listeners]) listener()
    },
  }
}

export const fakeVisibility = () => {
  let hidden = false
  const events = switchable()
  const visibility: Visibility = { hidden: () => hidden, subscribe: events.subscribe }
  const set = (value: boolean) => {
    hidden = value
    events.emit()
  }
  return { visibility, set, listeners: events.listeners }
}

export const fakeNetwork = () => {
  let online = true
  const events = switchable()
  const network: Network = { online: () => online, subscribe: events.subscribe }
  const set = (value: boolean) => {
    online = value
    events.emit()
  }
  return { network, set, listeners: events.listeners }
}
