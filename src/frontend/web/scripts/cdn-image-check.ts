// Real-browser check of publisher lead images on the running news web.
//   bun scripts/cdn-image-check.ts http://127.0.0.1:18180 OUT.json
// Loads /news, clicks "load more" until the feed ends, scrolls every story into
// view (images are lazy), then records per card: frame present, loaded
// (naturalWidth > 0), failed (fallback frame), still pending. Also opens one
// article page and checks the hero image. Output: counts and hosts only.
import { writeFileSync } from "node:fs"
import { chromium } from "playwright-core"

const [base = "http://127.0.0.1:18180", out = "cdn-image-check.json"] = process.argv.slice(2)
const browser = await chromium.launch({ headless: true })
const page = await browser.newPage({ viewport: { width: 1280, height: 900 } })
const imageProblems: { host: string; status: number | string }[] = []
page.on("requestfailed", (request) => {
  if (request.resourceType() === "image")
    imageProblems.push({
      host: new URL(request.url()).hostname,
      status: request.failure()?.errorText ?? "failed",
    })
})
page.on("response", (response) => {
  if (response.request().resourceType() === "image" && response.status() >= 400)
    imageProblems.push({ host: new URL(response.url()).hostname, status: response.status() })
})
await page.goto(`${base}/news`, { waitUntil: "networkidle" })
for (let i = 0; i < 40; i++) {
  const more = page.locator(".feed-more button.btn")
  if ((await more.count()) === 0) break
  const before = await page.locator("article.story").count()
  await more.first().click()
  await page.waitForFunction(
    (prev) =>
      document.querySelectorAll("article.story").length > prev ||
      !document.querySelector(".feed-more button.btn"),
    before,
    { timeout: 20_000 },
  )
}
const stories = page.locator("article.story")
const total = await stories.count()
for (let i = 0; i < total; i += 4) {
  await stories.nth(i).scrollIntoViewIfNeeded()
  await page.waitForTimeout(120)
}
await page
  .waitForFunction(
    () =>
      [...document.querySelectorAll<HTMLImageElement>(".lead-image img")].every(
        (img) => img.complete,
      ),
    undefined,
    { timeout: 60_000 },
  )
  .catch(() => undefined)
await page.waitForTimeout(500)
const feed = await page.evaluate(() => {
  const frames = [...document.querySelectorAll<HTMLElement>(".lead-image")]
  const rows = frames.map((frame) => {
    const img = frame.querySelector("img")
    const src = img?.getAttribute("src") ?? ""
    return {
      host: src ? new URL(src).hostname : "(fallback)",
      state: frame.dataset["state"],
      loaded: !!img && img.complete && img.naturalWidth > 0,
      width: frame.getBoundingClientRect().width,
      height: frame.getBoundingClientRect().height,
    }
  })
  return rows
})
const byHost: Record<string, { loaded: number; failed: number; pending: number }> = {}
for (const row of feed) {
  const key = row.host
  byHost[key] ??= { loaded: 0, failed: 0, pending: 0 }
  if (row.state === "failed") byHost[key].failed++
  else if (row.loaded) byHost[key].loaded++
  else byHost[key].pending++
}
const ratios = feed.map((r) => (r.height ? +(r.width / r.height).toFixed(3) : 0))
const firstWithImage = page.locator("article.story.has-image a.story-link").first()
let hero: Record<string, unknown> = { checked: false }
if ((await firstWithImage.count()) > 0) {
  await firstWithImage.click()
  await page.waitForLoadState("networkidle")
  await page.waitForTimeout(1500)
  hero = await page.evaluate(() => {
    const img = document.querySelector<HTMLImageElement>(".lead-image-hero img")
    return {
      checked: true,
      present: !!img,
      loaded: !!img && img.complete && img.naturalWidth > 0,
      referrerpolicy: img?.getAttribute("referrerpolicy"),
      credit: !!document.querySelector(".lead-credit"),
    }
  })
}
const report = {
  stories: total,
  frames: feed.length,
  loaded: feed.filter((r) => r.loaded && r.state !== "failed").length,
  failed: feed.filter((r) => r.state === "failed").length,
  pending: feed.filter((r) => !r.loaded && r.state !== "failed").length,
  frame_aspect_ratios: [...new Set(ratios)],
  by_host: byHost,
  hero,
  image_problems: imageProblems,
  browser: browser.version(),
}
writeFileSync(out, `${JSON.stringify(report, null, 1)}\n`)
console.log(
  JSON.stringify({
    stories: report.stories,
    frames: report.frames,
    loaded: report.loaded,
    failed: report.failed,
    pending: report.pending,
  }),
)
await browser.close()
