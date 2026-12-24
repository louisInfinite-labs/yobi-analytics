import { appendFileSync } from "node:fs"
import { test, expect, type Page } from "@playwright/test"

/** F37 validation (TEST-ONLY, not in CI): the Home "On this day" view in a real Chromium-based browser against the REAL API handler over FAKE AWS
 * (tests/f37_validation/local_f37_api_server.py, synthetic data, loopback only), on desktop / phone / narrow phone, in English, Traditional Chinese and
 * Japanese. Isolation is fail-closed at the browser context: only the throwaway dev server and the harness origin pass; YouTube image hosts get a
 * synthetic image; everything else (AWS, Firebase, Google, fonts, analytics) is aborted and reported. */

const DEV = "http://localhost:5198"
const API = "http://127.0.0.1:8795"
const SMALL = "aizawa_ema"
const UNAVAILABLE = "uruha_rushia" // a creator whose historical source is flagged unavailable (HISTORICAL_DATA_UNAVAILABLE_CREATOR_IDS)
const NOT_COMPUTED = "usada_pekora" // a roster creator with no persisted result on the harness (RANKING_NOT_READY)
const LARGE = "hoshimachi_suisei"

type Loc = "en" | "zh-TW" | "ja"
const LOCALES: Loc[] = ["en", "zh-TW", "ja"]
const TEXT: Record<Loc, { toggle: string; prev: string; next: string; pick: string; empty: string; unavailable: string; streamed: string; published: string; truncated: (n: number) => string }> = {
  en: { toggle: "On this day: Show videos from this date in earlier years", prev: "Previous day", next: "Next day", pick: "Choose date", empty: "No matching videos on this date in earlier years", unavailable: "Historical data is not available for this creator yet", streamed: "Streamed", published: "Published", truncated: (n) => `Showing the newest ${n} results` },
  "zh-TW": { toggle: "歷年今日: 顯示往年同一天的影片", prev: "前一天", next: "後一天", pick: "選擇日期", empty: "往年的這一天沒有符合的影片", unavailable: "此創作者尚無可用的歷史資料", streamed: "開播", published: "發布", truncated: (n) => `僅顯示最新的 ${n} 筆` },
  ja: { toggle: "過去の今日: 過去の年の同じ日の動画を表示", prev: "前の日", next: "次の日", pick: "日付を選択", empty: "過去の年の同じ日に該当する動画はありません", unavailable: "このクリエイターの過去データはまだ利用できません", streamed: "配信開始", published: "公開", truncated: (n) => `新しい順に${n}件を表示中` },
}

const tokyoToday = () => {
  const [y, m, d] = new Date().toLocaleDateString("en-CA", { timeZone: "Asia/Tokyo" }).split("-").map(Number)
  return { y, m, d }
}

interface Recorder { api: string[]; nonGet: string[]; harness404: string[]; blocked: string[]; images: Set<string> }

const SHELF_STUBS = (path: string) => {
  // The two Home endpoints the harness does not serve (they need Holodex / other tables) are answered here with valid empty data.
  if (path === "/live-streams") return { streams: [] }
  if (path === "/milestones") return { milestones: [] }
  return null
}

async function openHome(page: Page, creatorId: string, locale: Loc): Promise<Recorder> {
  const rec: Recorder = { api: [], nonGet: [], harness404: [], blocked: [], images: new Set() }
  await page.context().route("**/*", async (route) => {
    const request = route.request()
    const url = new URL(request.url())
    if (url.origin === DEV) return route.continue()
    if (url.origin === API) {
      rec.api.push(`${request.method()} ${url.pathname}`)
      if (request.method() === "OPTIONS") return route.continue()
      if (request.method() !== "GET") rec.nonGet.push(`${request.method()} ${url.pathname}`)
      const stub = SHELF_STUBS(url.pathname)
      if (stub) return route.fulfill({ status: 200, headers: { "access-control-allow-origin": "*" }, contentType: "application/json", body: JSON.stringify(stub) })
      try {
        const response = await route.fetch()
        if (response.status() === 404 && !url.pathname.includes("on-this-day") && !url.pathname.includes("oshi-status") && !url.pathname.includes("/videos/recent")) rec.harness404.push(url.pathname)
        return await route.fulfill({ response })
      } catch {
        return // the page/test was torn down while this request was in flight
      }
    }
    if (/(^|\.)(ytimg\.com|ggpht\.com|youtube\.com)$/.test(url.hostname)) {
      if (url.pathname.startsWith("/vi/")) rec.images.add(url.pathname)
      return route.fulfill({ status: 200, contentType: "image/svg+xml", body: '<svg xmlns="http://www.w3.org/2000/svg" width="320" height="180"><rect width="320" height="180" fill="#9aa5b8"/></svg>' })
    }
    rec.blocked.push(`${request.method()} ${url.origin}${url.pathname}`)
    return route.abort()
  })
  await page.addInitScript((l) => window.localStorage.setItem("yobi.locale", l), locale)
  await page.goto(`/?creator=${creatorId}`, { waitUntil: "domcontentloaded", timeout: 150_000 })
  await expect(page.locator(".oshi-video-card").first()).toBeVisible({ timeout: 60_000 })
  return rec
}

const toggle = (page: Page, l: Loc) => page.getByRole("button", { name: TEXT[l].toggle })
const years = (page: Page) => page.locator(".oshi-memories__year-label").allTextContents()
const titles = (page: Page) => page.locator(".oshi-memories__card .oshi-video-card__title").allTextContents()
const metric = (name: string, data: Record<string, unknown>) => {
  const line = JSON.stringify({ test: name, project: test.info().project.name, ...data })
  const out = process.env.E2E_METRICS_OUT
  if (out) appendFileSync(out, line + "\n")
  test.info().annotations.push({ type: "metric", description: line })
}
const shot = (page: Page, name: string) => page.screenshot({ path: test.info().outputPath(`${name}-${test.info().project.name}.png`) })

/** The one date control: a native date input on touch projects, a button with a calendar popup otherwise. */
const nativeDate = (page: Page) => page.locator("input.oshi-memories__date-native")
const dateButton = (page: Page) => page.locator("button.oshi-memories__date-button")

/** Picks a month/day; the year (a leap year) only helps browsing and never reaches the query. */
async function pickDate(page: Page, month: number, day: number) {
  if (await nativeDate(page).count()) return nativeDate(page).fill(`2024-${String(month).padStart(2, "0")}-${String(day).padStart(2, "0")}`)
  await dateButton(page).click()
  const calendar = page.locator(".oshi-memories__calendar")
  await calendar.locator("select").selectOption(String(month))
  await calendar.locator('input[type="number"]').fill("2024")
  await calendar.locator(`button[data-day="${day}"]`).click()
}

/** The selected date as "M/D", read from whichever control this project has. */
async function shownDate(page: Page): Promise<string> {
  if (await nativeDate(page).count()) return (await nativeDate(page).inputValue()).split("-").slice(1).map(Number).join("/")
  return `${await dateButton(page).getAttribute("data-month")}/${await dateButton(page).getAttribute("data-day")}`
}

function expectIsolated(rec: Recorder) {
  expect(rec.nonGet, "the app never wrote to the API").toEqual([])
  expect(rec.harness404, "unexpected API paths").toEqual([])
  expect(rec.blocked.filter((e) => /amazonaws\.com|execute-api|firebase|googleapis\.com\/(v1|identitytoolkit)/i.test(e)), "attempts at a real backend").toEqual([])
}

test.describe("F37 On this day against the real handler on fake AWS", () => {
  test("data flows from the pipeline to the screen with the right dates and kinds (en)", async ({ page }) => {
    const rec = await openHome(page, SMALL, "en")
    const { y, m, d } = tokyoToday()
    await toggle(page, "en").click()
    await expect(page.locator(".oshi-memories__year").first()).toBeVisible()
    expect(await years(page)).toEqual([String(y - 1), String(y - 2), String(y - 3)])
    const t = await titles(page)
    expect(t).toEqual(expect.arrayContaining(["Memory stream: night Minecraft", "Memory upload: original song MV", "Memory stream: two years ago", "Memory upload: cover MV"]))
    expect(t, "Shorts stay out of ALL").not.toContain("Memory Short")
    expect(t, "a stream that started 23:50 JST the day before belongs to the day before").not.toContain("Memory stream: started before midnight")
    expect(t, "a stream with no recorded start is never placed by publishedAt").not.toContain("Stream with no recorded start")
    const pad = (n: number) => String(n).padStart(2, "0")
    await expect(page.locator(".oshi-memories__card", { hasText: "Memory stream: night Minecraft" }).locator(".oshi-video-card__meta")).toHaveText(`${y - 1}-${pad(m)}-${pad(d)} · Streamed · Minecraft`)
    await expect(page.locator(".oshi-memories__card", { hasText: "Memory upload: original song MV" }).locator(".oshi-video-card__meta")).toHaveText(`${y - 1}-${pad(m)}-${pad(d)} · Published · MV`)
    const note = (await page.locator(".oshi-memories__note").first().innerText()).trim()
    metric("undated-note-wording", { note })
    expect(note, "exactly one undated livestream: singular wording (D2)").toContain("1 livestream has no recorded start date yet and cannot appear here")
    expect(note).not.toContain("1 livestreams")
    await shot(page, "h1-open")

    // The day before: the boundary stream (started 23:50 JST) is there, dated by its start, not by its archive's publishedAt (01:10 JST next day).
    await page.getByRole("button", { name: "Previous day" }).click()
    await expect(page.locator(".oshi-memories__card", { hasText: "Memory stream: started before midnight" })).toBeVisible()
    const prev = new Date(Date.UTC(y, m - 1, d) - 86400000)
    await expect(page.locator(".oshi-memories__card", { hasText: "Memory stream: started before midnight" }).locator(".oshi-video-card__meta")).toContainText(`${y - 1}-${pad(prev.getUTCMonth() + 1)}-${pad(prev.getUTCDate())} · Streamed`)

    // Shorts are reachable from the Short tag on today's date.
    await page.getByRole("button", { name: "Next day" }).click()
    await page.locator(".oshi-videos__tags").getByTitle("Short", { exact: true }).click()
    await expect.poll(() => titles(page)).toEqual(["Memory Short"])

    // Selecting a memory runs the normal selection path.
    await page.locator(".oshi-memories__card", { hasText: "Memory Short" }).locator("button").click()
    await expect(page.locator('iframe[src*="mem-short-1"]')).toHaveCount(1)
    expectIsolated(rec)
  })

  test("the real handler's 'historical source unavailable' answer renders as 'unavailable' (not an error, not 'no videos')", async ({ page, request }) => {
    // The same persisted object feeds the Home shelf and on-this-day, so a flagged creator has no shelf on this harness: the REAL on-this-day answer is
    // fetched from the handler and replayed into a Home that has a shelf (the contract between the handler's error body and the UI's mapping).
    const real = await request.get(`${API}/creators/${UNAVAILABLE}/videos/on-this-day?month=11&day=25&timeZone=Asia%2FTokyo&topic=all&contentType=all&excludeShorts=true`)
    const body = await real.text()
    metric("handler-unavailable-contract", { status: real.status(), body: body.slice(0, 300) })
    const rec = await openHome(page, SMALL, "en")
    await page.context().route("**/videos/on-this-day*", (route) => route.fulfill({ status: real.status(), headers: { "access-control-allow-origin": "*" }, contentType: "application/json", body }))
    await toggle(page, "en").click()
    await expect(page.getByText(TEXT.en.unavailable), "the handler's 404 HISTORICAL_DATA_UNAVAILABLE maps to the unavailable wording").toBeVisible()
    await expect(page.locator('[role="alert"]')).toHaveCount(0)
    await expect(page.getByText(TEXT.en.empty)).toHaveCount(0)
    expect(real.status()).toBe(404)
    expectIsolated(rec)
  })

  test("a roster creator whose catalog is simply not computed yet (503 RANKING_NOT_READY) shows the error state, not 'unavailable' and not 'no videos'", async ({ page, request }) => {
    const real = await request.get(`${API}/creators/${NOT_COMPUTED}/videos/on-this-day?month=11&day=25&timeZone=Asia%2FTokyo&topic=all&contentType=all&excludeShorts=true`)
    const body = await real.text()
    metric("handler-not-computed-contract", { status: real.status(), body: body.slice(0, 300) })
    const rec = await openHome(page, SMALL, "en")
    await page.context().route("**/videos/on-this-day*", (route) => route.fulfill({ status: real.status(), headers: { "access-control-allow-origin": "*" }, contentType: "application/json", body }))
    await toggle(page, "en").click()
    await expect(page.locator('[role="alert"]')).toBeVisible()
    await expect(page.getByText(TEXT.en.unavailable)).toHaveCount(0)
    await expect(page.getByText(TEXT.en.empty)).toHaveCount(0)
    expect(real.status()).toBe(503)
    expectIsolated(rec)
  })

  test("a very large day: 500 cards, truncated note, render cost and phone fit", async ({ page }) => {
    const rec = await openHome(page, LARGE, "en")
    await page.evaluate(() => {
      ;(window as unknown as { __longTasks: number[] }).__longTasks = []
      new PerformanceObserver((list) => list.getEntries().forEach((e) => (window as unknown as { __longTasks: number[] }).__longTasks.push(e.duration))).observe({ entryTypes: ["longtask"] })
    })
    const largePictures = () => [...rec.images].filter((path) => path.startsWith("/vi/big-")).length
    const started = Date.now()
    await toggle(page, "en").click()
    await expect(page.locator(".oshi-memories__card").first()).toBeVisible({ timeout: 30_000 })
    const settledMs = Date.now() - started
    const cards = await page.locator(".oshi-memories__card").count()
    expect(cards).toBe(500)
    await expect(page.locator(".oshi-memories__note")).toContainText(TEXT.en.truncated(500))
    // Pictures load as their cards approach the visible part of the track, not 500 at once.
    await page.waitForTimeout(1500)
    const openedPictures = largePictures()
    expect(openedPictures, "some pictures load").toBeGreaterThan(0)
    expect(openedPictures, "most of the 500 pictures wait").toBeLessThan(100)
    metric("large-day-pictures", { openedPictures })
    await page.locator(".oshi-videos__viewport").first().evaluate((node) => { node.scrollLeft = node.scrollWidth }) // the track's scrolling element
    await expect.poll(largePictures, { message: "scrolling to the end loads the later pictures" }).toBeGreaterThan(openedPictures)
    const stats = await page.evaluate(() => ({
      domNodes: document.getElementsByTagName("*").length,
      heapMB: Math.round(((performance as unknown as { memory?: { usedJSHeapSize: number } }).memory?.usedJSHeapSize ?? 0) / 1048576),
      longTasks: (window as unknown as { __longTasks: number[] }).__longTasks,
      pageOverflow: document.documentElement.scrollWidth > window.innerWidth + 1,
      images: document.images.length,
      lazyImages: Array.from(document.images).filter((i) => i.loading === "lazy").length,
    }))
    metric("large-day", { cards, settledMs, domNodes: stats.domNodes, heapMB: stats.heapMB, longTaskCount: stats.longTasks.length, longestTaskMs: Math.round(Math.max(0, ...stats.longTasks)), images: stats.images, lazyImages: stats.lazyImages })
    expect(stats.pageOverflow, "no horizontal page overflow with 500 cards").toBe(false)
    await shot(page, "h3-large")
    expectIsolated(rec)
  })

  for (const locale of LOCALES) {
    test(`controls fit without clipping or overlap, labels are translated (${locale})`, async ({ page }) => {
      const rec = await openHome(page, SMALL, locale)
      await toggle(page, locale).click()
      await expect(page.locator(".oshi-memories__year").first()).toBeVisible()
      const viewport = page.viewportSize()!
      const t = TEXT[locale]
      const controls = [
        [t.toggle, page.getByLabel(t.toggle, { exact: true })],
        [t.prev, page.getByLabel(t.prev, { exact: true })],
        [t.pick, page.locator(".oshi-memories__date-face")],
        [t.next, page.getByLabel(t.next, { exact: true })],
      ] as const
      const boxes: { label: string; x: number; y: number; width: number; height: number }[] = []
      for (const [label, control] of controls) {
        const handle = control.first()
        const box = await handle.boundingBox()
        expect(box, `${label} exists`).not.toBeNull()
        expect(box!.x, `${label} starts inside`).toBeGreaterThanOrEqual(-1)
        expect(box!.x + box!.width, `${label} ends inside the ${viewport.width}px viewport`).toBeLessThanOrEqual(viewport.width + 1)
        const clipped = await handle.evaluate((el) => el.scrollWidth > el.clientWidth + 1)
        expect(clipped, `${label} text is not clipped`).toBe(false)
        boxes.push({ label, ...box! })
      }
      for (let i = 0; i < boxes.length; i++)
        for (let j = i + 1; j < boxes.length; j++) {
          const a = boxes[i], b = boxes[j]
          expect(a.x < b.x + b.width - 1 && b.x < a.x + a.width - 1 && a.y < b.y + b.height - 1 && b.y < a.y + a.height - 1, `${a.label} overlaps ${b.label}`).toBe(false)
        }
      expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth + 1), "no horizontal page overflow").toBe(true)
      await expect(page.getByLabel(new RegExp(`^${t.pick}: `)), "the date control is named in this language").toHaveCount(1)
      const text = await page.locator("body").innerText()
      expect(text, "no raw translation keys or unreplaced placeholders").not.toMatch(/memories\.[a-zA-Z]|\{\{/)
      const kind = locale === "en" ? "Streamed" : t.streamed
      await expect(page.locator(".oshi-memories__card").first().locator(".oshi-video-card__meta")).toContainText(kind)
      await expect(page.locator(".oshi-memories__note").first()).toBeVisible()
      const touch = boxes.map((b) => ({ label: b.label, w: Math.round(b.width), h: Math.round(b.height) }))
      metric(`touch-targets-${locale}`, { smallest: Math.min(...boxes.map((b) => Math.min(b.width, b.height))), touch })
      await shot(page, `h4-${locale}`)
      expectIsolated(rec)
    })

    test(`empty and failed requests use the localized states (${locale})`, async ({ page }) => {
      const rec = await openHome(page, SMALL, locale)
      await toggle(page, locale).click()
      await expect(page.locator(".oshi-memories__year").first()).toBeVisible()
      // A valid date with no videos: the localized empty text, never an alert.
      await pickDate(page, 5, 5)
      await expect(page.locator(".oshi-memories__empty")).toContainText(TEXT[locale].empty)
      await expect(page.locator('[role="alert"]')).toHaveCount(0)
      // A failing network: the shelf's own error state, never the empty text.
      await page.context().route("**/videos/on-this-day*", (route) => route.abort("connectionrefused"))
      await pickDate(page, 5, 6)
      await expect(page.locator('[role="alert"]')).toBeVisible()
      await expect(page.getByText(TEXT[locale].empty)).toHaveCount(0)
      expect(await page.locator("body").innerText()).not.toMatch(/memories\.[a-zA-Z]|\{\{|undefined|\[object/)
      await shot(page, `h6-${locale}`)
      expect(rec.nonGet).toEqual([])
    })
  }

  test("keyboard operation, focus visibility and accessible semantics (en)", async ({ page }) => {
    const rec = await openHome(page, SMALL, "en")
    const open = toggle(page, "en")
    await open.focus()
    await page.keyboard.press("Enter")
    await expect(open).toHaveAttribute("aria-pressed", "true")
    await expect(page.locator(".oshi-memories__year").first()).toBeVisible()
    await expect(open, "focus stays on the toggle").toBeFocused()

    // Semantics: year groups are labelled sections with headings; states are status/alert regions; every new control has an accessible name.
    const semantics = await page.evaluate(() => ({
      sections: Array.from(document.querySelectorAll("section.oshi-memories__year")).map((s) => ({ label: s.getAttribute("aria-label"), heading: s.querySelector("h3")?.textContent })),
      note: document.querySelector(".oshi-memories__note")?.getAttribute("role"),
      unnamed: Array.from(document.querySelectorAll(".oshi-videos__controls button, .oshi-videos__controls select")).filter((el) => !(el.getAttribute("aria-label") || el.textContent?.trim())).length,
      duplicateIds: (() => { const ids = Array.from(document.querySelectorAll("[id]")).map((e) => e.id); return ids.length - new Set(ids).size })(),
    }))
    metric("semantics", semantics)
    expect(semantics.sections.length, "year groups are rendered").toBeGreaterThan(0)
    for (const s of semantics.sections) expect(s.label).toBe(s.heading)
    expect(semantics.duplicateIds).toBe(0)

    await page.keyboard.press("Space")
    await expect(open).toHaveAttribute("aria-pressed", "false")
    await page.keyboard.press("Space")
    await expect(open).toHaveAttribute("aria-pressed", "true")

    // Tab order: the new controls are reachable, in visual order, with no trap.
    const names: string[] = []
    for (let i = 0; i < 8; i++) { // the native date input has several tab stops of its own
      await page.keyboard.press("Tab")
      names.push(await page.evaluate(() => (document.activeElement as HTMLElement | null)?.getAttribute("aria-label") ?? document.activeElement?.tagName ?? ""))
    }
    metric("tab-order", { names })
    const order = ["Previous day", "Choose date", "Next day"].map((n) => names.findIndex((name) => name.startsWith(n)))
    expect(order.every((i) => i >= 0), `all three date controls are tabbable (${names.join(" > ")})`).toBe(true)
    expect([...order].sort((a, b) => a - b), "in visual order").toEqual(order)

    // Buttons act from the keyboard and the date really changes.
    const before = await shownDate(page)
    await page.getByLabel("Next day", { exact: true }).focus()
    await page.keyboard.press("Enter")
    await expect.poll(() => shownDate(page)).not.toBe(before)
    await page.getByLabel("Previous day", { exact: true }).focus()
    await page.keyboard.press("Space")
    await expect.poll(() => shownDate(page)).toBe(before)

    // The date itself: from the keyboard through the calendar popup, or through the native input on touch projects.
    if (await nativeDate(page).count()) {
      await page.getByLabel("Previous day", { exact: true }).focus()
      await page.keyboard.press("Tab")
      await expect(nativeDate(page), "the native date input is reached by Tab").toBeFocused()
      // Only the first (year) field of a date input takes arrow keys in this automated browser, a plain input included, so month and day cannot be
      // typed here. A year change must leave the selection alone; a month/day change through the input must move it.
      const value = await nativeDate(page).inputValue()
      await page.keyboard.press("ArrowUp")
      await expect.poll(() => nativeDate(page).inputValue(), "the keyboard edits the input").not.toBe(value)
      expect(await shownDate(page), "the year alone never changes the date").toBe(before)
      await pickDate(page, 5, 5)
      await expect.poll(() => shownDate(page)).toBe("5/5")
    } else {
      await dateButton(page).focus()
      await page.keyboard.press("Enter")
      await expect(page.locator('.oshi-memories__calendar button[data-day][tabindex="0"]')).toBeFocused()
      await page.keyboard.press("ArrowRight")
      await page.keyboard.press("Enter")
      await expect.poll(() => shownDate(page)).not.toBe(before)
    }

    expectIsolated(rec)
  })

  test("every On-this-day control shows a keyboard focus indicator that is not clipped (en)", async ({ page }) => {
    const rec = await openHome(page, SMALL, "en")
    await toggle(page, "en").click()
    await expect(page.locator(".oshi-memories__year").first()).toBeVisible()
    // Focus indicator on each new control, compared with existing shelf controls reached the same way (keyboard => :focus-visible). An indicator is
    // any visible change between the unfocused and focused state: an outline, a box-shadow, or a border/background colour change.
    // On touch projects the focused element is the invisible native date input and the ring is drawn on the face behind it.
    const native = (await nativeDate(page).count()) > 0
    const drawn = (selector: string) => (selector === "input.oshi-memories__date-native" ? ".oshi-memories__date-face" : selector)
    const snapshot = (selector: string) => page.locator(drawn(selector)).first().evaluate((el) => {
      const s = getComputedStyle(el)
      return { focused: document.activeElement === el, focusVisible: el.matches(":focus-visible"), outlineStyle: s.outlineStyle, outlineWidth: s.outlineWidth, outlineColor: s.outlineColor, outlineOffset: s.outlineOffset, boxShadow: s.boxShadow, borderColor: s.borderTopColor, background: s.backgroundColor, transform: s.transform }
    })
    const controls: [string, string][] = [
      ["Previous day", 'button[aria-label="Previous day"]'], ["Date", native ? "input.oshi-memories__date-native" : "button.oshi-memories__date-button"], ["Next day", 'button[aria-label="Next day"]'],
      ["(existing) Content type", 'select[aria-label="Content type"]'], ["(existing) On-this-day toggle", "button.oshi-videos__memories-toggle"],
    ]
    for (const [label, selector] of controls) {
      await page.locator(selector).first().blur()
      await page.mouse.click(2, 2) // move focus away from every control
      const before = await snapshot(selector)
      await page.locator(selector).first().focus()
      await page.keyboard.press("Shift+Tab")
      await page.keyboard.press("Tab") // arrive by keyboard so :focus-visible applies
      const after = await snapshot(selector)
      const visible = after.outlineStyle !== "none" || after.boxShadow !== before.boxShadow || after.borderColor !== before.borderColor || after.background !== before.background
      metric(`focus-indicator ${label}`, { visible, before, after })
      if (label.startsWith("(existing)")) continue // existing controls are outside this fix: reported above, not asserted
      expect(visible, `${label} shows a focus indicator when focused by keyboard`).toBe(true)
      expect(after.outlineStyle, `${label} draws a real outline`).toBe("solid")
      // The ring (width + offset = 4px) must not be cut off by a clipping ancestor.
      const clipped = await page.locator(drawn(selector)).first().evaluate((el) => {
        const r = el.getBoundingClientRect()
        for (let n = el.parentElement; n && n !== document.documentElement; n = n.parentElement) {
          const o = getComputedStyle(n)
          if (/(hidden|auto|scroll|clip)/.test(o.overflow + o.overflowX + o.overflowY)) {
            const c = n.getBoundingClientRect()
            if (r.left - 4 < c.left - 0.5 || r.right + 4 > c.right + 0.5 || r.top - 4 < c.top - 0.5 || r.bottom + 4 > c.bottom + 0.5) return `${n.className}`
          }
        }
        return null
      })
      expect(clipped, `${label}: focus ring clipped by an overflow ancestor`).toBeNull()
    }

    expectIsolated(rec)
  })

  test("the real handler reports one coverage date whatever the filters, to a visitor with no credential (F-4)", async ({ page, request }) => {
    const sent: Record<string, string>[] = []
    page.on("request", (r) => { if (r.url().includes("/videos/on-this-day") && r.method() === "GET") sent.push(r.headers()) })
    const rec = await openHome(page, SMALL, "en")
    const { m, d } = tokyoToday()
    const dates = new Set<string>()
    for (const filter of ["", "&excludeShorts=true", "&contentType=live", "&contentType=upload", "&contentType=short", "&topic=minecraft"]) {
      const response = await request.get(`${API}/creators/${SMALL}/videos/on-this-day?month=${m}&day=${d}${filter}`)
      expect(response.status(), filter).toBe(200)
      dates.add((await response.json()).coverage.catalogStart)
    }
    expect([...dates], "the catalog starts on one date in every view").toHaveLength(1)
    const note = page.getByText(`Catalog covers from ${[...dates][0]}`)
    await toggle(page, "en").click()
    await expect(note).toBeVisible()
    await page.locator(".oshi-videos__tags").getByTitle("Short", { exact: true }).click()
    await expect(note).toBeVisible()
    await page.locator(".oshi-videos__tags").getByTitle("ALL", { exact: true }).click()
    await page.getByLabel("Content type", { exact: true }).selectOption({ index: 1 })
    await expect(note).toBeVisible()
    expect(sent.length).toBeGreaterThan(0)
    expect(sent.flatMap((headers) => Object.keys(headers)).filter((name) => /^(authorization|cookie|x-client-secret|x-admin-key|x-firebase-appcheck)$/i.test(name))).toEqual([])
    expectIsolated(rec)
  })

  test("the real handler's answer has exactly the shape the app reads, newest year first", async ({ request }) => {
    const { m, d } = tokyoToday()
    const response = await request.get(`${API}/creators/${SMALL}/videos/on-this-day?month=${m}&day=${d}&timeZone=Asia%2FTokyo&topic=all&contentType=all&excludeShorts=true`)
    expect(response.status()).toBe(200)
    expect(response.headers()["content-type"]).toContain("application/json")
    const body = await response.json()
    expect(Object.keys(body).sort()).toEqual(["contentType", "coverage", "creatorId", "day", "generatedAt", "month", "reportDate", "timeZone", "topic", "total", "truncated", "years"])
    expect(Object.keys(body.coverage).sort()).toEqual(["catalogRows", "catalogStart", "unclassified", "undatedLivestreams", "undatedUploads"])
    const videos = body.years.flatMap((group: { year: number; videos: Record<string, unknown>[] }) => group.videos)
    expect(body.total).toBe(videos.length)
    expect(videos.length).toBeGreaterThan(0)
    for (const video of videos) {
      expect(Object.keys(video).sort()).toEqual(["contentType", "currentViewCount", "date", "dateKind", "eventAt", "liveStatus", "publishedAt", "thumbnailUrl", "title", "topic", "videoId"])
      expect(video.date).toMatch(/^\d{4}-\d{2}-\d{2}$/)
      expect(["actualStart", "published"]).toContain(video.dateKind)
      expect(Number.isNaN(Date.parse(video.eventAt as string))).toBe(false)
    }
    const listed = body.years.map((group: { year: number }) => group.year)
    expect(listed).toEqual([...listed].sort((a: number, b: number) => b - a))
    expect(listed.every((year: number) => year < tokyoToday().y)).toBe(true)
  })

  // The API as deployed today has no On this day route: API Gateway answers it itself. Replayed here; no deployed API is called. The browser either
  // reads that 404 (if the gateway adds CORS headers) or reports a failed request (if it does not); which of the two Production does is unverified.
  for (const [name, answer, code] of [
    ["a readable 404", "404", "404"],
    ["a 404 without CORS headers, which the browser reports as a failed request", "blocked", "NETWORK"],
  ] as const) {
    test(`against an API without the route (${name}) the view shows an error, never "no videos", and the shelf still works`, async ({ page }) => {
      const rec = await openHome(page, SMALL, "en")
      await page.context().route("**/videos/on-this-day*", (route) =>
        answer === "404"
          ? route.fulfill({ status: 404, headers: { "access-control-allow-origin": "*" }, contentType: "application/json", body: '{"message":"Not Found"}' })
          : route.abort("failed"), // (a fulfilled response would be given CORS headers by the test browser)
      )
      await toggle(page, "en").click()
      await expect(page.locator('[role="alert"]')).toContainText(code)
      await expect(page.getByText(TEXT.en.empty)).toHaveCount(0)
      await expect(page.getByText(TEXT.en.unavailable)).toHaveCount(0)
      await toggle(page, "en").click()
      await expect(page.locator(".oshi-video-card__title").first()).toBeVisible()
      await expect(page.locator('[role="alert"]')).toHaveCount(0)
      expect(rec.nonGet).toEqual([])
    })
  }

  test("a throttled answer (429) is retried twice and then says the service is busy", async ({ page }) => {
    const rec = await openHome(page, SMALL, "en")
    let asked = 0
    await page.context().route("**/videos/on-this-day*", (route) => {
      asked++
      return route.fulfill({ status: 429, headers: { "access-control-allow-origin": "*" }, contentType: "application/json", body: '{"message":"Too Many Requests"}' })
    })
    await toggle(page, "en").click()
    await expect(page.locator('[role="alert"]')).toContainText("429", { timeout: 20_000 })
    expect(asked, "one request and two retries").toBe(3)
    await expect(page.getByText(TEXT.en.empty)).toHaveCount(0)
    expect(rec.nonGet).toEqual([])
  })

  test("every AWS operation behind the app's requests was a read", async ({ request }) => {
    const report = await (await request.get(`${API}/__harness/report`)).json()
    metric("harness-aws-operations", { operations: report.awsOperations })
    expect(report.awsOperations.length).toBeGreaterThan(0)
    expect(report.awsOperations.filter((operation: string) => !/^(s3:(GetObject|ListObjectsV2|HeadObject)|dynamodb:(GetItem|Query|BatchGetItem|Scan))$/.test(operation))).toEqual([])
  })

  test("the harness stayed isolated (no external connection was attempted by the API process)", async ({ request }) => {
    const report = await (await request.get(`${API}/__harness/report`)).json()
    metric("harness-report", { blocked: report.blockedAttempts, served: report.served, bucket: report.bucket })
    expect(report.blockedAttempts).toEqual([])
    expect(report.bucket).toBe("f37-local-harness-bucket")
  })
})
