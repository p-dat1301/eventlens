import { afterEach, describe, expect, test } from "bun:test"
import { act } from "react"

import { fakeClock, fakeNetwork, fakeVisibility } from "../test/fake-time"
import {
  apiError,
  CONVERSATION,
  conversation,
  hold,
  json,
  messages,
  RUN_1,
  run,
  userMessage,
} from "../test/news-fixtures"
import { byText, click, mountApp, settle, text, unmountApp } from "../test/render"

// R1/R2 (docs/review-repo-20261104.md): the client's view of a run is either
// tracking it, unconfirmed (it stopped following: retry offered) or
// unavailable (gone / no access: a way back). A failed request never turns
// the run itself into failed/cancelled.

afterEach(unmountApp)

const path = `/chat/${CONVERSATION}`
const runRoute = `GET /api/v1/runs/${RUN_1}`
const RUNNING_COPY = "Đang tìm nguồn và soạn câu trả lời"
const ANSWER = "Cầu Rồng được nhắc trong bài."

const environment = () => {
  const time = fakeClock()
  const tab = fakeVisibility()
  const net = fakeNetwork()
  return {
    time,
    tab,
    net,
    poll: { clock: time.clock, visibility: tab.visibility, network: net.network },
  }
}

/** Advances the poll clock inside act, then lets responses render. */
const elapse = async (time: ReturnType<typeof fakeClock>, ms: number) => {
  await act(async () => {
    await time.advance(ms)
  })
  await settle()
}

const inAct = async (change: () => void) => {
  await act(async () => change())
  await settle()
}

const submitButton = () =>
  document.querySelector<HTMLButtonElement>(".composer button[type=submit]")

const listRoute = (items: () => unknown[]) => ({
  "GET /api/v1/conversations": () =>
    json({ schema_version: "conversation_list.v1", items: items(), next_cursor: null }),
})

const history = () => json(messages([userMessage(RUN_1, 1, "Cầu Rồng thế nào?")]))

describe("run synchronisation — failures (R1)", () => {
  test("running → 404 after the conversation was deleted in another tab", async () => {
    const env = environment()
    let deleted = false
    const observed = mountApp(
      path,
      {
        ...listRoute(() => (deleted ? [] : [conversation()])),
        [`GET /api/v1/conversations/${CONVERSATION}/messages`]: () =>
          deleted ? json(apiError("conversation_not_found"), 404) : history(),
        [runRoute]: ({ call }) => {
          if (call === 1) return json(run("running"))
          deleted = true
          return json(apiError("run_not_found"), 404)
        },
      },
      { poll: env.poll },
    )
    await settle()
    expect(text()).toContain(RUNNING_COPY)
    await elapse(env.time, 1_000)
    expect(observed.count(runRoute)).toBe(2)
    expect(text()).not.toContain(RUNNING_COPY)
    expect(text()).toContain("Không mở được hội thoại")
    expect(byText("a", "Bắt đầu hội thoại mới").getAttribute("href")).toBe("/chat")
    // The sidebar no longer offers the deleted conversation.
    expect(document.querySelector(".conversation-link")).toBeNull()
    await elapse(env.time, 60_000)
    expect(observed.count(runRoute)).toBe(2)
  })

  test("a run that is gone while the conversation remains unlocks the composer", async () => {
    const env = environment()
    mountApp(
      path,
      {
        ...listRoute(() => [conversation()]),
        [`GET /api/v1/conversations/${CONVERSATION}/messages`]: history,
        [runRoute]: ({ call }) =>
          call === 1 ? json(run("running")) : json(apiError("run_not_found"), 404),
      },
      { poll: env.poll },
    )
    await settle()
    expect(submitButton()?.disabled).toBe(true)
    await elapse(env.time, 1_000)
    expect(text()).not.toContain(RUNNING_COPY)
    expect(text()).toContain("Không tìm thấy lượt hỏi")
    expect(text()).toContain("Quay lại danh sách hội thoại")
    expect(text()).not.toContain("Chưa trả lời được")
    expect(submitButton()?.disabled).toBe(false)
  })

  test("running → 503 / network error keeps the snapshot, says so, and recovers", async () => {
    const env = environment()
    const observed = mountApp(
      path,
      {
        ...listRoute(() => [conversation()]),
        [`GET /api/v1/conversations/${CONVERSATION}/messages`]: history,
        [runRoute]: ({ call }) => {
          if (call === 1) return json(run("running"))
          if (call === 2) return json(apiError("service_unavailable"), 503)
          if (call === 3) throw new TypeError("Failed to fetch")
          return json(run("completed"))
        },
      },
      { poll: env.poll },
    )
    await settle()
    await elapse(env.time, 1_000)
    expect(observed.count(runRoute)).toBe(2)
    expect(text()).toContain(RUNNING_COPY)
    expect(text()).toContain("Chưa cập nhật được trạng thái")
    expect(text()).not.toContain("Chưa trả lời được")
    await elapse(env.time, 5_000)
    expect(observed.count(runRoute)).toBe(3)
    expect(text()).toContain("Chưa cập nhật được trạng thái")
    await elapse(env.time, 5_000)
    expect(observed.count(runRoute)).toBe(4)
    expect(text()).toContain(ANSWER)
    expect(text()).not.toContain("Chưa cập nhật được trạng thái")
    expect(submitButton()?.disabled).toBe(false)
  })

  test("an expired session ends at the not-accessible screen, not a spinner", async () => {
    const env = environment()
    window.localStorage.setItem("eventlens.session.marker", "2026-10-01T00:00:00Z")
    let expired = false
    let renewed = false
    const gate = (ok: () => Response, gone: string) =>
      !expired ? ok() : renewed ? json(apiError(gone), 404) : json(apiError("unauthenticated"), 401)
    mountApp(
      path,
      {
        ...listRoute(() => (renewed ? [] : [conversation()])),
        "POST /api/v1/sessions": () => {
          renewed = true
          return json(
            {
              schema_version: "session.v1",
              session_token: "t",
              token_type: "bearer",
              cookie_name: "eventlens_session",
              expires_at: "2026-11-10T00:00:00Z",
            },
            201,
          )
        },
        [`GET /api/v1/conversations/${CONVERSATION}/messages`]: () =>
          gate(history, "conversation_not_found"),
        [runRoute]: ({ call }) => {
          if (call === 1) return json(run("running"))
          expired = true
          return gate(() => json(run("running")), "run_not_found")
        },
      },
      { poll: env.poll },
    )
    await settle()
    await elapse(env.time, 1_000)
    expect(text()).not.toContain(RUNNING_COPY)
    expect(text()).toContain("Không mở được hội thoại")
    expect(text()).toContain("Phiên cũ đã hết hạn")
  })

  test("guard (existing): a late poll response never moves a cancelled run back", async () => {
    const env = environment()
    const late = hold()
    mountApp(
      path,
      {
        ...listRoute(() => [conversation()]),
        [`GET /api/v1/conversations/${CONVERSATION}/messages`]: history,
        [runRoute]: ({ call }) => (call === 1 ? json(run("running")) : late.promise),
        [`POST /api/v1/runs/${RUN_1}/cancel`]: () => json(run("cancelled")),
      },
      { poll: env.poll },
    )
    await settle()
    await elapse(env.time, 1_000)
    await click(byText("button", "Hủy"))
    expect(text()).toContain("Đã hủy theo yêu cầu.")
    late.release(json(run("running")))
    await settle()
    expect(text()).toContain("Đã hủy theo yêu cầu.")
    expect(text()).not.toContain(RUNNING_COPY)
  })
})

describe("run synchronisation — monitoring window (R2)", () => {
  const routes = (status: (call: number) => string) => ({
    ...listRoute(() => [conversation()]),
    [`GET /api/v1/conversations/${CONVERSATION}/messages`]: history,
    [runRoute]: ({ call }: { call: number }) => json(run(status(call))),
  })

  test("hidden for 12 minutes, completed meanwhile: the answer appears on return", async () => {
    const env = environment()
    const observed = mountApp(
      path,
      routes((call) => (call === 1 ? "running" : "completed")),
      { poll: env.poll },
    )
    await settle()
    await inAct(() => env.tab.set(true))
    await elapse(env.time, 1_000)
    expect(observed.count(runRoute)).toBe(1)
    env.time.jump(720_000)
    await inAct(() => env.tab.set(false))
    expect(observed.count(runRoute)).toBe(2)
    expect(text()).toContain(ANSWER)
  })

  test("hidden for 12 minutes, still running: tracking simply continues", async () => {
    const env = environment()
    const observed = mountApp(
      path,
      routes(() => "running"),
      { poll: env.poll },
    )
    await settle()
    await inAct(() => env.tab.set(true))
    env.time.jump(720_000)
    await inAct(() => env.tab.set(false))
    expect(observed.count(runRoute)).toBe(2)
    expect(text()).toContain(RUNNING_COPY)
    expect(text()).not.toContain("Chưa xác nhận trạng thái mới nhất")
    await elapse(env.time, 5_000)
    expect(observed.count(runRoute)).toBe(3)
  })

  test("offline → reconnect: no requests while offline, one sync on reconnect", async () => {
    const env = environment()
    const observed = mountApp(
      path,
      routes((call) => (call === 1 ? "running" : "completed")),
      { poll: env.poll },
    )
    await settle()
    await inAct(() => env.net.set(false))
    await elapse(env.time, 1_000)
    env.time.jump(720_000)
    expect(observed.count(runRoute)).toBe(1)
    await inAct(() => env.net.set(true))
    expect(observed.count(runRoute)).toBe(2)
    expect(text()).toContain(ANSWER)
  })

  test("after the monitoring window the state is unconfirmed; retry re-reads it", async () => {
    const env = environment()
    let finished = false
    const observed = mountApp(
      path,
      routes(() => (finished ? "completed" : "running")),
      { poll: env.poll },
    )
    await settle()
    await elapse(env.time, 1_000)
    env.time.jump(661_000)
    await elapse(env.time, 5_000)
    expect(text()).not.toContain(RUNNING_COPY)
    expect(text()).toContain("Chưa xác nhận trạng thái mới nhất")
    expect(text()).toContain("đang xử lý")
    expect(text()).toContain("Kiểm tra lại")
    const before = observed.count(runRoute)
    await elapse(env.time, 60_000)
    expect(observed.count(runRoute)).toBe(before)
    finished = true
    await click(byText("button", "Kiểm tra lại"))
    expect(observed.count(runRoute)).toBe(before + 1)
    expect(text()).toContain(ANSWER)
    expect(observed.calls.filter((call) => call.method === "POST")).toHaveLength(0)
  })

  test("StrictMode and unmount leave no poller, timer or listener behind", async () => {
    const env = environment()
    const observed = mountApp(
      path,
      routes(() => "running"),
      { poll: env.poll, strict: true },
    )
    await settle()
    const hydrated = observed.count(runRoute)
    await elapse(env.time, 1_000)
    expect(observed.count(runRoute)).toBe(hydrated + 1)
    unmountApp()
    await elapse(env.time, 60_000)
    expect(observed.count(runRoute)).toBe(hydrated + 1)
    expect(env.time.pending()).toEqual([])
    expect(env.tab.listeners.size).toBe(0)
    expect(env.net.listeners.size).toBe(0)
  })
})
