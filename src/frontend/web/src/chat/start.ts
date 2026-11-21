import { useCallback, useEffect, useRef, useState } from "react"

import type { ApiFailure } from "../api/http"
import { useServices } from "../app/services"
import { newUuid } from "../lib/hooks"
import { navigate } from "../lib/router"
import { type DraftScope, toScopeRequest } from "./draft"
import { writePending } from "./pending"
import { isUncertain } from "./thread"

/**
 * First question of a new conversation, sent from the /chat composer:
 * 1. `POST /conversations` with the draft scope — only now, never on render,
 *    focus or typing, and at most once per send intent (a ref blocks a double
 *    click before React re-renders);
 * 2. the new conversation id and a fresh Idempotency-Key are stored with the
 *    question *before* the run is submitted;
 * 3. the thread page submits it (same key on every retry, reload included).
 *
 * A failed create is never retried automatically and the question stays in
 * the box. Each create *intent* (draft scope + title) carries one
 * Idempotency-Key, kept while its outcome is uncertain (timeout, network,
 * 5xx): sending the same question again replays the conversation the server
 * may already have created instead of making a second one. A changed question
 * or scope, a definitive answer, or a success starts a new intent (new key).
 * The key lives in memory only: a reload starts a new intent.
 */
export const useFirstQuestion = (onSettled: () => void) => {
  const { chat } = useServices()
  const [pending, setPending] = useState(false)
  const [failure, setFailure] = useState<ApiFailure | null>(null)
  const inFlight = useRef(false)
  const abort = useRef<AbortController | null>(null)
  const intent = useRef<{ readonly fingerprint: string; readonly key: string } | null>(null)

  useEffect(() => () => abort.current?.abort(), [])

  /** Resolves true once the question has been handed to its new conversation. */
  const send = useCallback(
    async (scope: DraftScope, question: string): Promise<boolean> => {
      if (inFlight.current) return false
      inFlight.current = true
      const controller = new AbortController()
      abort.current = controller
      setPending(true)
      setFailure(null)
      const request = toScopeRequest(scope)
      const title = conversationTitle(question)
      const fingerprint = JSON.stringify({ scope: request, title })
      const key = intent.current?.fingerprint === fingerprint ? intent.current.key : newUuid()
      intent.current = { fingerprint, key }
      const result = await chat.createConversation(request, title, key, controller.signal)
      inFlight.current = false
      if (controller.signal.aborted) return false
      setPending(false)
      if (!result.ok) {
        // Uncertain: keep the key so "Gửi" again replays; definitive: new intent.
        if (!isUncertain(result.failure)) intent.current = null
        if (result.failure.kind !== "cancelled") setFailure(result.failure)
        // A lost response may hide a created conversation: show the real list.
        onSettled()
        return false
      }
      intent.current = null
      const id = result.data.conversation_id
      writePending(id, { key: newUuid(), question, auto: true })
      onSettled()
      navigate(`/chat/${id}`)
      return true
    },
    [chat, onSettled],
  )

  return { send, pending, failure, dismiss: () => setFailure(null) }
}

/** Conversation title: trimmed, bounded, never empty. */
export const conversationTitle = (text: string): string => {
  const clean = text.replace(/\s+/g, " ").trim()
  const points = Array.from(clean)
  return points.length > 120 ? `${points.slice(0, 119).join("")}…` : clean
}
