import { appendFileSync } from "node:fs"
import { createHash } from "node:crypto"
import { test, expect, type Page } from "@playwright/test"

/** TEST-ONLY. Records the NOT-focused appearance of the Home shelf header controls (geometry, computed styles, pixels of the control row) so a before/after
 * comparison can prove a change touched only the keyboard-focus state. Same fail-closed browser isolation as f37-validation.spec.ts. Output: E2E_BASELINE_OUT. */
const DEV = "http://localhost:5198"
const API = "http://127.0.0.1:8795"
type Loc = "en" | "zh-TW" | "ja"
const TOGGLE: Record<Loc, string> = { en: "On this day: Show videos from this date in earlier years", "zh-TW": "歷年今日: 顯示往年同一天的影片", ja: "過去の今日: 過去の年の同じ日の動画を表示" }

async function openHome(page: Page, locale: Loc) {
  await page.context().route("**/*", async (route) => {
    const url = new URL(route.request().url())
    if (url.origin === DEV) return route.continue()
    if (url.origin === API) {
      if (url.pathname === "/live-streams") return route.fulfill({ status: 200, headers: { "access-control-allow-origin": "*" }, contentType: "application/json", body: '{"streams":[]}' })
      if (url.pathname === "/milestones") return route.fulfill({ status: 200, headers: { "access-control-allow-origin": "*" }, contentType: "application/json", body: '{"milestones":[]}' })
      try { return await route.fulfill({ response: await route.fetch() }) } catch { return }
    }
    if (/(^|\.)(ytimg\.com|ggpht\.com|youtube\.com)$/.test(url.hostname)) return route.fulfill({ status: 200, contentType: "image/svg+xml", body: '<svg xmlns="http://www.w3.org/2000/svg" width="320" height="180"><rect width="320" height="180" fill="#9aa5b8"/></svg>' })
    return route.abort()
  })
  await page.addInitScript((l) => window.localStorage.setItem("yobi.locale", l), locale)
  await page.goto("/?creator=aizawa_ema", { waitUntil: "domcontentloaded", timeout: 150_000 })
  await expect(page.locator(".oshi-video-card").first()).toBeVisible({ timeout: 60_000 })
}

const PROPS = ["color", "backgroundColor", "borderTopColor", "borderTopWidth", "borderTopStyle", "borderRadius", "fontFamily", "fontSize", "fontWeight", "lineHeight", "paddingTop", "paddingRight", "paddingBottom", "paddingLeft", "marginLeft", "marginRight", "outlineStyle", "outlineOffset", "boxShadow", "opacity"] as const

async function snapshot(page: Page, selectors: Record<string, string>) {
  const out: Record<string, unknown> = {}
  for (const [name, selector] of Object.entries(selectors)) {
    const handle = page.locator(selector).first()
    if ((await handle.count()) === 0) { out[name] = null; continue }
    const box = await handle.boundingBox()
    const style = await handle.evaluate((el, props) => { const s = getComputedStyle(el); return Object.fromEntries(props.map((p) => [p, (s as unknown as Record<string, string>)[p]])) }, PROPS as unknown as string[])
    out[name] = { box: box && { x: Math.round(box.x * 10) / 10, y: Math.round(box.y * 10) / 10, w: Math.round(box.width * 10) / 10, h: Math.round(box.height * 10) / 10 }, style }
  }
  return out
}

for (const locale of ["en", "zh-TW", "ja"] as Loc[]) {
  test(`unfocused appearance of the shelf header controls (${locale})`, async ({ page }) => {
    await openHome(page, locale)
    await page.mouse.click(2, 2)
    const controls = page.locator(".oshi-videos__controls").first()
    const closed = await snapshot(page, { toggle: "button.oshi-videos__memories-toggle", contentType: 'select[aria-label="Content type"]', sort: '[aria-label="Sort videos"]', tag: ".oshi-videos__tags button" })
    const closedShot = createHash("sha256").update(await controls.screenshot({ animations: "disabled" })).digest("hex")
    await page.getByRole("button", { name: TOGGLE[locale] }).click()
    await expect(page.locator(".oshi-memories__year").first()).toBeVisible()
    await page.mouse.click(2, 2)
    const open = await snapshot(page, { toggle: "button.oshi-videos__memories-toggle", prev: "button.oshi-videos__memories-step >> nth=0", next: "button.oshi-videos__memories-step >> nth=1", month: "select.oshi-videos__memories-select >> nth=0", day: "select.oshi-videos__memories-select >> nth=1", contentType: 'select[aria-label="Content type"]', tag: ".oshi-videos__tags button", card: ".oshi-memories__card", note: ".oshi-memories__note" })
    const openShot = createHash("sha256").update(await controls.screenshot({ animations: "disabled" })).digest("hex")
    const pageOverflow = await page.evaluate(() => document.documentElement.scrollWidth > window.innerWidth + 1)
    const line = JSON.stringify({ project: test.info().project.name, locale, closed, closedShot, open, openShot, pageOverflow })
    if (process.env.E2E_BASELINE_OUT) appendFileSync(process.env.E2E_BASELINE_OUT, line + "\n")
  })
}
