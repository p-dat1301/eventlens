import type { Conversation, Message, Run, RunAccepted } from "../api/chat"
import { isTerminal } from "../api/chat"
import type { ApiFailure } from "../api/http"

// Pure state of one conversation thread. A thread is a list of runs (one per
// question) ordered by sequence; each run's live state comes from
// GET /runs/{id}. Nothing here is guessed: a run without a server response
// shows only its question and the status the server reported.
//
// Two separate things are tracked per run:
// - `run`: the last snapshot the server returned (its status is the server's);
// - `sync`: whether the client is still following that run. A failed request
//   changes only `sync`, never the run's status:
//   - tracking: being read/polled (`failure`: last transient error, retrying);
//   - unconfirmed: no longer followed (monitoring window over, or the read
//     failed); the snapshot may be stale and a retry re-reads it;
//   - unavailable: 404/403, the run is gone or not accessible to this session.

export type RunSync =
  | { readonly status: "tracking"; readonly failure: ApiFailure | null }
  | { readonly status: "unconfirmed"; readonly failure: ApiFailure | null }
  | { readonly status: "unavailable"; readonly failure: ApiFailure }

export type RunEntry = {
  readonly runId: string
  readonly sequence: number
  readonly question: string
  readonly run: Run | null
  readonly statusUrl: string
  readonly sync: RunSync
  /** Bumped by an explicit retry: restarts following with an immediate read. */
  readonly syncEpoch: number
}

const TRACKING: RunSync = { status: "tracking", failure: null }

/** 404/403 on a run or conversation: gone, or owned by another session. */
export const isGone = (failure: ApiFailure): boolean =>
  failure.kind === "api" && (failure.status === 404 || failure.status === 403)

export type Submission = {
  readonly key: string
  readonly question: string
  readonly phase: "sending" | "uncertain" | "rejected"
  readonly failure: ApiFailure | null
  readonly attempts: number
}

export type ThreadState = {
  readonly status: "loading" | "ready" | "failed"
  readonly conversation: Conversation | null
  readonly runs: readonly RunEntry[]
  readonly failure: ApiFailure | null
  readonly submission: Submission | null
  /** Notice for actions on a run (cancel failure, conflict, …). */
  readonly notice: ApiFailure | null
}

export type ThreadAction =
  | { readonly type: "loading" }
  | {
      readonly type: "loaded"
      readonly conversation: Conversation
      readonly messages: readonly Message[]
    }
  | { readonly type: "load_failed"; readonly failure: ApiFailure }
  | { readonly type: "run"; readonly run: Run }
  | { readonly type: "run_failed"; readonly runId: string; readonly failure: ApiFailure }
  | { readonly type: "run_sync_issue"; readonly runId: string; readonly failure: ApiFailure }
  | { readonly type: "run_unconfirmed"; readonly runId: string }
  | { readonly type: "run_retry"; readonly runId: string }
  | { readonly type: "submit"; readonly key: string; readonly question: string }
  | { readonly type: "accepted"; readonly accepted: RunAccepted; readonly question: string }
  | { readonly type: "submit_uncertain"; readonly failure: ApiFailure }
  | { readonly type: "submit_rejected"; readonly failure: ApiFailure }
  | { readonly type: "submit_cleared" }
  | { readonly type: "notice"; readonly failure: ApiFailure | null }

export const initialThread: ThreadState = {
  status: "loading",
  conversation: null,
  runs: [],
  failure: null,
  submission: null,
  notice: null,
}

export const runPath = (runId: string) => `/api/v1/runs/${runId}`

/** One entry per user message (= one run), in sequence order. */
export const entriesFromMessages = (messages: readonly Message[]): RunEntry[] => {
  const byRun = new Map<string, RunEntry>()
  for (const message of [...messages].sort((a, b) => a.sequence - b.sequence)) {
    if (message.role !== "user" || byRun.has(message.run_id)) continue
    byRun.set(message.run_id, {
      runId: message.run_id,
      sequence: message.sequence,
      question: message.content,
      run: null,
      statusUrl: runPath(message.run_id),
      sync: TRACKING,
      syncEpoch: 0,
    })
  }
  return [...byRun.values()]
}

const upsert = (runs: readonly RunEntry[], entry: RunEntry): RunEntry[] => {
  const index = runs.findIndex((item) => item.runId === entry.runId)
  const next = index === -1 ? [...runs, entry] : runs.map((item, i) => (i === index ? entry : item))
  return next.sort((a, b) => a.sequence - b.sequence)
}

export const threadReducer = (state: ThreadState, action: ThreadAction): ThreadState => {
  switch (action.type) {
    case "loading":
      return { ...state, status: "loading", failure: null }
    case "loaded": {
      const fresh = entriesFromMessages(action.messages)
      // Keep run details already fetched for entries that still exist.
      const known = new Map(state.runs.map((entry) => [entry.runId, entry]))
      // An unavailable run stays unavailable (re-reading it would loop).
      const merged = fresh.map((entry) => {
        const previous = known.get(entry.runId)
        if (previous === undefined) return entry
        const kept = previous.run ? { ...entry, run: previous.run } : entry
        return previous.sync.status === "unavailable"
          ? { ...kept, sync: previous.sync, syncEpoch: previous.syncEpoch }
          : kept
      })
      // A just-accepted run may not be in the history page yet: keep it.
      for (const entry of state.runs) {
        if (!merged.some((item) => item.runId === entry.runId)) merged.push(entry)
      }
      return {
        ...state,
        status: "ready",
        conversation: action.conversation,
        runs: merged.sort((a, b) => a.sequence - b.sequence),
        failure: null,
      }
    }
    case "load_failed":
      return { ...state, status: "failed", failure: action.failure }
    case "run": {
      const existing = state.runs.find((entry) => entry.runId === action.run.run_id)
      // Never move a run backwards from a terminal state (late poll response).
      if (existing?.run && isTerminal(existing.run.status) && !isTerminal(action.run.status)) {
        return state
      }
      return {
        ...state,
        runs: upsert(state.runs, {
          runId: action.run.run_id,
          sequence: action.run.sequence,
          question: action.run.question,
          run: action.run,
          statusUrl: existing?.statusUrl ?? runPath(action.run.run_id),
          sync: TRACKING,
          syncEpoch: existing?.syncEpoch ?? 0,
        }),
      }
    }
    case "run_failed":
      // The read failed definitively; the run keeps the status the server last reported.
      return updateSync(state, action.runId, () =>
        isGone(action.failure)
          ? { status: "unavailable", failure: action.failure }
          : { status: "unconfirmed", failure: action.failure },
      )
    case "run_sync_issue":
      return updateSync(state, action.runId, (sync) =>
        sync.status === "tracking" ? { status: "tracking", failure: action.failure } : sync,
      )
    case "run_unconfirmed":
      return updateSync(state, action.runId, (sync) =>
        sync.status === "tracking" ? { status: "unconfirmed", failure: sync.failure } : sync,
      )
    case "run_retry":
      return {
        ...state,
        runs: state.runs.map((entry) =>
          entry.runId === action.runId
            ? { ...entry, sync: TRACKING, syncEpoch: entry.syncEpoch + 1 }
            : entry,
        ),
      }
    case "submit":
      return {
        ...state,
        notice: null,
        submission: {
          key: action.key,
          question: action.question,
          phase: "sending",
          failure: null,
          attempts: (state.submission?.key === action.key ? state.submission.attempts : 0) + 1,
        },
      }
    case "accepted": {
      const existing = state.runs.find((entry) => entry.runId === action.accepted.run_id)
      const lastSequence = state.runs.at(-1)?.sequence ?? 0
      return {
        ...state,
        submission: null,
        runs: existing
          ? state.runs
          : upsert(state.runs, {
              runId: action.accepted.run_id,
              // Placeholder order until the run itself reports its sequence.
              sequence: lastSequence + 1,
              question: action.question,
              run: null,
              statusUrl: action.accepted.status_url,
              sync: TRACKING,
              syncEpoch: 0,
            }),
      }
    }
    case "submit_uncertain":
      return state.submission === null
        ? state
        : {
            ...state,
            submission: { ...state.submission, phase: "uncertain", failure: action.failure },
          }
    case "submit_rejected":
      return state.submission === null
        ? state
        : {
            ...state,
            submission: { ...state.submission, phase: "rejected", failure: action.failure },
          }
    case "submit_cleared":
      return { ...state, submission: null }
    case "notice":
      return { ...state, notice: action.failure }
  }
}

const updateSync = (
  state: ThreadState,
  runId: string,
  next: (sync: RunSync) => RunSync,
): ThreadState => ({
  ...state,
  runs: state.runs.map((entry) =>
    entry.runId === runId ? { ...entry, sync: next(entry.sync) } : entry,
  ),
})

/**
 * The run the server may still be working on (at most one per conversation):
 * its last snapshot is not terminal and it is not known to be gone. It blocks
 * a new question; whether it is still followed is `entry.sync`.
 */
export const openRun = (state: ThreadState): RunEntry | null =>
  state.runs.find(
    (entry) =>
      entry.run !== null && !isTerminal(entry.run.status) && entry.sync.status !== "unavailable",
  ) ?? null

/** The open run the client is following (polled). */
export const activeRun = (state: ThreadState): RunEntry | null => {
  const open = openRun(state)
  return open !== null && open.sync.status === "tracking" ? open : null
}

/** Entries whose run state has not been read yet (history or just accepted). */
export const unhydrated = (state: ThreadState): readonly RunEntry[] =>
  state.runs.filter((entry) => entry.run === null && entry.sync.status === "tracking")

/** A submit outcome where the server may or may not have stored the run. */
export const isUncertain = (failure: ApiFailure): boolean =>
  failure.kind === "timeout" ||
  failure.kind === "network" ||
  failure.kind === "unavailable" ||
  (failure.kind === "api" && failure.status >= 500 && failure.code !== "model_unavailable")
