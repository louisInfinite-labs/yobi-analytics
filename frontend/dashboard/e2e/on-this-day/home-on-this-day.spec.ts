import { test, expect, type Page } from "@playwright/test"
import { CREATOR_ID, MEMORY_CATALOG, OSHI_STATUS, PINNED_NOW, SPECIAL_DAYS, THUMBNAIL_SVG, TOPICS, UNAVAILABLE_CREATOR_ID, onThisDayResponse, shelfResponse } from "./fixtures"

/** F37 "On this day" in a real Chromium-based browser, on desktop and phone viewports (the two projects of playwright.on-this-day.config.ts), against
 * SYNTHETIC fixtures only. Isolation is fail-closed: every request is intercepted at the browser context; only the throwaway dev server's own
 * origin passes through, the fixture API origin is answered from ./fixtures, YouTube image hosts get a synthetic image, and everything else
 * (AWS, S3, Firebase, Google, fonts) is aborted. Each test then asserts that nothing was left unanswered and that no deployed API was even attempted. */

const DEV_ORIGIN = "http://localhost:5199"
const FEATURE_OFF_ORIGIN = "http://localhost:5196"
/** The Creator Registry's display name of CREATOR_ID. */
const CREATOR_NAME = "藍沢エマ"
const FIXTURE_API_ORIGIN = "http://127.0.0.1:8794"
const OPEN_DESCRIPTION = "Show videos from this date in earlier years" // the button's tooltip
const OPEN_LABEL = `On this day: ${OPEN_DESCRIPTION}` // its accessible name starts with the visible label
const EMPTY_TEXT = "No matching videos on this date in earlier years"

interface Recorder {
  /** Query strings of every on-this-day request the browser made, in order. */
  onThisDay: URLSearchParams[]
  /** Requests answered 404 because no fixture exists for them (must stay empty). */
  unhandled: string[]
  /** Requests to anything but the dev server / fixture API / image hosts, aborted before they could leave the machine. */
  blocked: string[]
  /** Every origin an API-looking request went to. */
  apiOrigins: Set<string>
}

/** Installs the fail-closed network layer and pins the clock, locale and creator. Must run before the first navigation. */
async function openHome(page: Page, creatorId = CREATOR_ID, { locale = "en", origin = DEV_ORIGIN, clock }: { locale?: string; origin?: string; clock?: Date } = {}): Promise<Recorder> {
  const rec: Recorder = { onThisDay: [], unhandled: [], blocked: [], apiOrigins: new Set() }
  await page.context().route("**/*", async (route) => {
    const request = route.request()
    const url = new URL(request.url())
    if (url.origin === origin) return route.continue()
    if (url.origin === FIXTURE_API_ORIGIN) {
      rec.apiOrigins.add(url.origin)
      const cors = { "access-control-allow-origin": "*" }
      const json = (status: number, body: unknown) => route.fulfill({ status, headers: cors, contentType: "application/json", body: JSON.stringify(body) })
      const path = url.pathname
      if (request.method() !== "GET") {
        rec.unhandled.push(`${request.method()} ${path}`)
        return json(404, {})
      }
      if (path === "/topics") return json(200, { topics: TOPICS })
      if (path === "/live-streams") return json(200, { streams: [] })
      if (path === "/milestones") return json(200, { milestones: [] })
      if (path.endsWith("/oshi-status")) return json(200, OSHI_STATUS)
      if (path.endsWith("/videos/recent")) return json(200, shelfResponse())
      if (path.endsWith("/videos/on-this-day")) {
        rec.onThisDay.push(url.searchParams)
        if (path !== `/creators/${CREATOR_ID}/videos/on-this-day`) {
          return json(404, { error: "Historical data is not available for this creator", code: "HISTORICAL_DATA_UNAVAILABLE" })
        }
        const month = Number(url.searchParams.get("month"))
        const day = Number(url.searchParams.get("day"))
        if (month === SPECIAL_DAYS.error.month && day === SPECIAL_DAYS.error.day) return json(500, { error: "synthetic server failure" })
        if (month === SPECIAL_DAYS.slow.month && day === SPECIAL_DAYS.slow.day) await new Promise((resolve) => setTimeout(resolve, 2500))
        return json(200, onThisDayResponse(url.searchParams))
      }
      rec.unhandled.push(`GET ${path}`)
      return json(404, {})
    }
    if (/(^|\.)(ytimg\.com|ggpht\.com|youtube\.com)$/.test(url.hostname)) {
      return route.fulfill({ status: 200, contentType: "image/svg+xml", body: THUMBNAIL_SVG })
    }
    rec.blocked.push(`${request.method()} ${url.origin}${url.pathname}`)
    return route.abort()
  })
  if (clock) await page.clock.install({ time: clock }) // a running clock, for the checks that cross midnight
  else await page.clock.setFixedTime(PINNED_NOW) // 2026-11-25 12:00 in Tokyo
  await page.addInitScript((value) => window.localStorage.setItem("yobi.locale", value), locale)
  await page.goto(`${origin}/?creator=${creatorId}`, { waitUntil: "domcontentloaded", timeout: 150_000 })
  await expect(page.locator(".oshi-video-card").first()).toBeVisible({ timeout: 60_000 })
  return rec
}

/** Nothing left the machine: every API call hit the fixture origin, none was unanswered, and no deployed API was even attempted. */
function expectIsolated(rec: Recorder) {
  expect(rec.unhandled, "requests with no fixture").toEqual([])
  expect([...rec.apiOrigins]).toEqual([FIXTURE_API_ORIGIN])
  expect(rec.blocked.filter((entry) => /amazonaws\.com|execute-api|firebase|googleapis\.com\/(v1|identitytoolkit)/i.test(entry)), "attempts at a real backend").toEqual([])
}

/** A Topic Tag of the shelf header (the Live Status drawer has its own, identically named segmented control). */
const tag = (page: Page, name: string) => page.locator(".oshi-videos__tags").getByTitle(name, { exact: true })
const toggle = (page: Page) => page.getByRole("button", { name: OPEN_LABEL })
const yearLabels = (page: Page) => page.locator(".oshi-memories__year-label").allTextContents()
const cardTitles = (page: Page) => page.locator(".oshi-memories__card .oshi-video-card__title").allTextContents()
const lastQuery = (rec: Recorder) => Object.fromEntries(rec.onThisDay.at(-1)!.entries())

async function shot(page: Page, name: string) {
  await page.screenshot({ path: test.info().outputPath(`${name}-${test.info().project.name}.png`), fullPage: false })
}

const nativeDate = (page: Page) => page.locator("input.oshi-memories__date-native")

/** Picks a month/day through the one date control: the native date input on touch projects, the calendar popup otherwise. The year (default 2024, a
 * leap year) only helps browsing. Selectors are class based so every app language works. */
async function pickDate(page: Page, month: number, day: number, year = 2024) {
  if (await nativeDate(page).count()) return nativeDate(page).fill(`${year}-${String(month).padStart(2, "0")}-${String(day).padStart(2, "0")}`)
  await page.locator("button.oshi-memories__date-button").click()
  const calendar = page.locator(".oshi-memories__calendar")
  await calendar.locator("select").selectOption(String(month))
  await calendar.locator('input[type="number"]').fill(String(year))
  await calendar.locator(`button[data-day="${day}"]`).click()
}

/** The month and day the date control currently shows, as "M/D". */
async function expectDate(page: Page, month: number, day: number) {
  if (await nativeDate(page).count()) return expect(nativeDate(page)).toHaveValue(new RegExp(`-${String(month).padStart(2, "0")}-${String(day).padStart(2, "0")}$`))
  const button = page.locator("button.oshi-memories__date-button")
  await expect(button).toHaveAttribute("data-month", String(month))
  await expect(button).toHaveAttribute("data-day", String(day))
}

test.describe("On this day (synthetic fixtures, desktop and phone)", () => {
  test("the Home shelf and layout are intact until On this day is opened", async ({ page }) => {
    const rec = await openHome(page)
    const shelfCards = await page.locator(".oshi-video-card__title").allTextContents()
    expect(shelfCards).toEqual(expect.arrayContaining(["Shelf video one", "Shelf video six"]))
    await expect(toggle(page)).toHaveAttribute("aria-pressed", "false")
    await expect(page.getByLabel("Sort videos")).toBeVisible()
    await expect(page.locator(".oshi-memories__year")).toHaveCount(0)
    expect(rec.onThisDay, "nothing is fetched until the toggle is used").toEqual([])
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth + 1), "no horizontal page overflow").toBe(true)
    await shot(page, "01-home-shelf")
    expectIsolated(rec)
  })

  test("the new controls reuse the existing control skin (no new design)", async ({ page }) => {
    const rec = await openHome(page)
    await toggle(page).click()
    await expect(page.locator(".oshi-memories__year").first()).toBeVisible()
    const skin = (selector: string) =>
      page.locator(selector).first().evaluate((node) => {
        const s = getComputedStyle(node)
        return { fontFamily: s.fontFamily, fontSize: s.fontSize, height: s.height, borderRadius: s.borderRadius, borderStyle: s.borderTopStyle, borderWidth: s.borderTopWidth, borderColor: s.borderTopColor }
      })
    const reference = await skin('select[aria-label="Content type"]') // an existing shelf control, never touched by F37
    const pageFont = await page.evaluate(() => getComputedStyle(document.body).fontFamily)
    const sameSkin = (control: Awaited<ReturnType<typeof skin>>, fontFamily: string) =>
      // Same size, radius and border as the shelf's own dropdown; only the width varies (a day number needs less room than a label).
      expect({ ...control, height: undefined }).toEqual({ ...reference, fontFamily, height: undefined })
    // New buttons are native <button>s: they inherit the page typography (the app font) rather than the browser default the native selects keep.
    for (const selector of ['button[aria-label="Previous day"]', ".oshi-memories__date-face", 'button[aria-label="Next day"]']) sameSkin(await skin(selector), pageFont)
    const toggleSkin = await skin("button.oshi-videos__memories-toggle")
    expect(toggleSkin.fontFamily).toBe(pageFont)
    expect(toggleSkin.fontSize).toBe(reference.fontSize)
    expect(toggleSkin.borderRadius).toBe(reference.borderRadius)
    for (const selector of ["button.oshi-videos__memories-toggle", ".oshi-memories__date-face"]) {
      const classes = await page.locator(selector).first().getAttribute("class")
      expect(classes).toContain("oshi-videos__sort") // the existing control class is what gives them their look
    }
    expectIsolated(rec)
  })

  test("the toggle opens the default date (today in Tokyo, earlier years) and closes back to the shelf", async ({ page }) => {
    const rec = await openHome(page)
    await toggle(page).click()
    await expect(page.locator(".oshi-memories__year").first()).toBeVisible()

    expect(lastQuery(rec)).toMatchObject({ month: "11", day: "25", timeZone: "Asia/Tokyo", topic: "all", contentType: "all", excludeShorts: "true" })
    expect(await yearLabels(page)).toEqual(["2025", "2024", "2022"]) // newest first; this year's 11/25 never appears
    const titles = await cardTitles(page)
    expect(titles).toEqual(expect.arrayContaining(["2025 Minecraft night stream", "2025 Original song MV", "2024 Minecraft build stream", "2022 Free talk stream", "2022 Cover MV"]))
    expect(titles).not.toContain("TODAY must not appear")
    expect(titles).not.toContain("2025 clip short") // Shorts stay out of ALL, like the shelf
    // The date line says what the date means: a stream's real start vs an upload's published day, then the topic.
    await expect(page.locator(".oshi-memories__card", { hasText: "2025 Minecraft night stream" }).locator(".oshi-video-card__meta")).toHaveText("2025-11-25 · Streamed · Minecraft")
    await expect(page.locator(".oshi-memories__card", { hasText: "2025 Original song MV" }).locator(".oshi-video-card__meta")).toHaveText("2025-11-25 · Published · MV")
    await expect(page.locator(".oshi-memories__note")).toContainText("Catalog covers from 2019-07-18")
    await expect(page.locator(".oshi-memories__note")).toContainText("12 livestreams have no recorded start date yet")
    await expect(toggle(page)).toHaveAttribute("aria-pressed", "true")
    await expect(page.getByLabel("Sort videos")).toHaveCount(0) // the shelf's sort is replaced by the date controls while open
    await shot(page, "02-on-this-day-open")

    await toggle(page).click()
    await expect(page.locator(".oshi-memories__year")).toHaveCount(0)
    await expect(page.getByLabel("Sort videos")).toBeVisible()
    await expect(page.locator(".oshi-video-card__title", { hasText: "Shelf video one" })).toBeVisible()
    await shot(page, "03-back-to-shelf")
    expectIsolated(rec)
  })

  test("previous / next day, month and day selectors, 29 February, month clamp and the year wrap", async ({ page }) => {
    const rec = await openHome(page)
    await toggle(page).click()
    await expect(page.locator(".oshi-memories__year").first()).toBeVisible()

    await page.getByRole("button", { name: "Previous day" }).click()
    await expect.poll(() => lastQuery(rec)).toMatchObject({ month: "11", day: "24" })
    await expect(page.locator(".oshi-video-card__title", { hasText: "Previous-day upload" })).toBeVisible()
    // 11/24 of the current year is already past, and still not a previous year.
    expect(await yearLabels(page)).toEqual(["2024"])
    await expect(page.getByText("This year's earlier date must not appear")).toHaveCount(0)
    await page.getByRole("button", { name: "Next day" }).click()
    await page.getByRole("button", { name: "Next day" }).click()
    await expect.poll(() => lastQuery(rec)).toMatchObject({ month: "11", day: "26" })
    await expect(page.locator(".oshi-video-card__title", { hasText: "Next-day stream" })).toBeVisible()

    await pickDate(page, 2, 29, 2024) // the 29th exists in a leap year of the calendar
    await expect.poll(() => lastQuery(rec)).toMatchObject({ month: "2", day: "29" })
    await expect.poll(() => yearLabels(page)).toEqual(["2024", "2020"]) // only leap years have results
    await shot(page, "04-leap-day")

    await pickDate(page, 1, 31)
    await page.getByRole("button", { name: "Next day" }).click() // Jan 31 -> Feb 1: stepping never produces an invalid date
    await expect.poll(() => lastQuery(rec)).toMatchObject({ month: "2", day: "1" })

    await pickDate(page, 12, 31)
    await expect.poll(() => yearLabels(page)).toEqual(["2025"])
    await page.getByRole("button", { name: "Next day" }).click() // Dec 31 -> Jan 1 wraps the year boundary
    await expect.poll(() => lastQuery(rec)).toMatchObject({ month: "1", day: "1" })
    await expect(page.locator(".oshi-video-card__title", { hasText: "New Year upload" })).toBeVisible()
    expect(await yearLabels(page)).toEqual(["2024"]) // January 1 of the current year is not shown
    await expect(page.getByText("This New Year must not appear")).toHaveCount(0)
    expectIsolated(rec)
  })

  test("the Topic Tags and the content-type dropdown filter the memories like the shelf", async ({ page }) => {
    const rec = await openHome(page)
    await toggle(page).click()
    await expect(page.locator(".oshi-memories__year").first()).toBeVisible()

    await tag(page, "Minecraft").click()
    await expect.poll(() => lastQuery(rec)).toMatchObject({ topic: "minecraft", contentType: "all", excludeShorts: "true" })
    await expect.poll(() => cardTitles(page)).toEqual(["2025 Minecraft night stream", "2024 Minecraft build stream"])

    await page.getByLabel("Content type", { exact: true }).selectOption("upload")
    await expect.poll(() => lastQuery(rec)).toMatchObject({ topic: "minecraft", contentType: "upload" })
    await expect(page.locator(".oshi-memories__empty")).toContainText(EMPTY_TEXT) // no Minecraft uploads that day: a valid empty answer

    await tag(page, "ALL").click()
    await page.getByLabel("Content type", { exact: true }).selectOption("live")
    await expect.poll(() => lastQuery(rec)).toMatchObject({ topic: "all", contentType: "live", excludeShorts: "true" })
    await expect.poll(() => cardTitles(page)).toEqual(["2025 Minecraft night stream", "2024 Minecraft build stream", "2022 Free talk stream"])

    await tag(page, "Short").click()
    await expect.poll(() => lastQuery(rec)).toMatchObject({ topic: "all", contentType: "short", excludeShorts: "false" })
    await expect.poll(() => cardTitles(page)).toEqual(["2025 clip short"])

    await tag(page, "Latest Live").click()
    await expect.poll(() => lastQuery(rec)).toMatchObject({ topic: "all", contentType: "live", excludeShorts: "true" })
    await tag(page, "Latest Videos").click()
    await expect.poll(() => lastQuery(rec)).toMatchObject({ topic: "all", contentType: "upload", excludeShorts: "true" })
    await shot(page, "05-filtered-latest-videos")
    expectIsolated(rec)
  })

  test("distinct loading, empty, error, truncated and no-historical-data states", async ({ page }) => {
    const rec = await openHome(page)
    await toggle(page).click()
    await expect(page.locator(".oshi-memories__year").first()).toBeVisible()

    // loading: a slow answer shows the busy placeholder, then the real cards
    await pickDate(page, SPECIAL_DAYS.slow.month, SPECIAL_DAYS.slow.day)
    await expect(page.locator('.oshi-empty-state[aria-busy="true"]')).toBeVisible()
    await shot(page, "06-loading")
    await expect(page.locator('.oshi-empty-state[aria-busy="true"]')).toHaveCount(0, { timeout: 10_000 })

    // empty: a valid date with nothing on it says so and still says what the catalog covers (never presented as an error)
    await pickDate(page, SPECIAL_DAYS.empty.month, SPECIAL_DAYS.empty.day)
    await expect(page.locator(".oshi-memories__empty")).toContainText(EMPTY_TEXT)
    await expect(page.locator(".oshi-memories__empty")).toContainText("Catalog covers from 2019-07-18")
    await expect(page.locator('[role="alert"]')).toHaveCount(0)
    await shot(page, "07-empty")

    // truncated: the backend cut the list at its cap and the view says so
    await pickDate(page, SPECIAL_DAYS.truncated.month, SPECIAL_DAYS.truncated.day)
    await expect(page.locator(".oshi-memories__note")).toContainText("Showing the newest 500 results")

    // error: a failed request is the shelf's own error state, never the empty text
    await pickDate(page, SPECIAL_DAYS.error.month, SPECIAL_DAYS.error.day)
    await expect(page.locator('[role="alert"]')).toBeVisible()
    await expect(page.locator(".oshi-memories__empty")).toHaveCount(0)
    await expect(page.getByText(EMPTY_TEXT)).toHaveCount(0)
    await shot(page, "08-error")
    expectIsolated(rec)
  })

  for (const [locale, openLabel] of [
    ["en", OPEN_LABEL],
    ["zh-TW", "歷年今日: 顯示往年同一天的影片"],
    ["ja", "過去の今日: 過去の年の同じ日の動画を表示"],
  ]) {
    test(`the empty and no-historical-data messages are readable without scrolling sideways (${locale})`, async ({ page }) => {
      // Every line of text must lie inside the visible part of the shelf track: the track scrolls sideways, so a message wider than it is cut off.
      const cutOff = () =>
        page.locator(".oshi-videos__list .oshi-empty-state").evaluate((node) => {
          const frame = node.closest(".oshi-videos__list")!.parentElement!.getBoundingClientRect()
          const walker = document.createTreeWalker(node, NodeFilter.SHOW_TEXT)
          const bad: string[] = []
          for (let text = walker.nextNode(); text; text = walker.nextNode()) {
            const range = document.createRange()
            range.selectNodeContents(text)
            for (const box of Array.from(range.getClientRects())) {
              if (box.left < frame.left - 1 || box.right > Math.min(frame.right, window.innerWidth) + 1) bad.push(text.textContent ?? "")
            }
          }
          return bad
        })

      const rec = await openHome(page, CREATOR_ID, { locale })
      await page.getByRole("button", { name: openLabel }).click()
      await expect(page.locator(".oshi-memories__year").first()).toBeVisible()
      await pickDate(page, SPECIAL_DAYS.empty.month, SPECIAL_DAYS.empty.day)
      await expect(page.locator(".oshi-memories__empty .oshi-memories__note-line")).toHaveCount(2)
      await shot(page, `07b-empty-note-${locale}`)
      expect(await cutOff()).toEqual([])
      expectIsolated(rec)

      await page.goto(`${DEV_ORIGIN}/?creator=${UNAVAILABLE_CREATOR_ID}`, { waitUntil: "domcontentloaded" })
      await page.getByRole("button", { name: openLabel }).click()
      await expect(page.locator(".oshi-videos__list .oshi-empty-state")).toHaveText(/\S/)
      await shot(page, `09b-unavailable-${locale}`)
      expect(await cutOff()).toEqual([])
    })
  }

  test("a creator without a historical catalog says so (not 'no videos', not an error)", async ({ page }) => {
    const rec = await openHome(page, UNAVAILABLE_CREATOR_ID)
    await toggle(page).click()
    await expect(page.getByText("Historical data is not available for this creator yet")).toBeVisible()
    await expect(page.locator('[role="alert"]')).toHaveCount(0)
    await expect(page.getByText(EMPTY_TEXT)).toHaveCount(0)
    await shot(page, "09-unavailable")
    expectIsolated(rec)
  })

  test("the controls and the year groups fit the viewport (no overflow, no overlap, the track scrolls sideways)", async ({ page }) => {
    const rec = await openHome(page)
    await toggle(page).click()
    await expect(page.locator(".oshi-memories__year").first()).toBeVisible()

    const viewport = page.viewportSize()!
    const controls = [
      [OPEN_LABEL, page.getByLabel(OPEN_LABEL, { exact: true })],
      ["Previous day", page.getByLabel("Previous day", { exact: true })],
      ["Choose date", page.locator(".oshi-memories__date")],
      ["Next day", page.getByLabel("Next day", { exact: true })],
    ] as const
    const boxes = []
    for (const [label, control] of controls) {
      const box = await control.first().boundingBox()
      expect(box, `${label} is laid out`).not.toBeNull()
      expect(box!.x, `${label} starts inside the viewport`).toBeGreaterThanOrEqual(-1)
      expect(box!.x + box!.width, `${label} ends inside the viewport`).toBeLessThanOrEqual(viewport.width + 1)
      boxes.push({ label, ...box! })
    }
    for (let i = 0; i < boxes.length; i++) {
      for (let j = i + 1; j < boxes.length; j++) {
        const a = boxes[i]
        const b = boxes[j]
        const overlapX = a.x < b.x + b.width - 1 && b.x < a.x + a.width - 1
        const overlapY = a.y < b.y + b.height - 1 && b.y < a.y + a.height - 1
        expect(overlapX && overlapY, `${a.label} overlaps ${b.label}`).toBe(false)
      }
    }
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth + 1), "no horizontal page overflow").toBe(true)
    const trackScrolls = await page.locator(".oshi-videos__list").evaluate((node) => node.scrollWidth > (node.parentElement?.clientWidth ?? node.clientWidth))
    expect(trackScrolls, "three year groups share the shelf's own sideways-scrolling track").toBe(true)
    await shot(page, "10-fit")
    expectIsolated(rec)
  })

  for (const [locale, openLabel, streamed] of [
    ["en", OPEN_LABEL, "Streamed"],
    ["zh-TW", "歷年今日: 顯示往年同一天的影片", "開播"],
    ["ja", "過去の今日: 過去の年の同じ日の動画を表示", "配信開始"],
  ]) {
    test(`every memory card names the creator and shows its lines in full (${locale})`, async ({ page }) => {
      const rec = await openHome(page, CREATOR_ID, { locale })
      await page.getByRole("button", { name: openLabel }).click()
      const cards = page.locator(".oshi-memories__card")
      await expect(cards.first()).toBeVisible()
      const count = await cards.count()
      await expect(page.locator(".oshi-memories__card .oshi-video-card__creator")).toHaveCount(count)
      expect(new Set(await page.locator(".oshi-memories__card .oshi-video-card__creator").allTextContents())).toEqual(new Set([CREATOR_NAME]))
      await expect(cards.filter({ hasText: "2025 Minecraft night stream" }).locator(".oshi-video-card__meta")).toContainText(streamed)
      // The extra line must not be cut off by the card's fixed height: title, creator and date lines all end inside their card.
      const clipped = await cards.evaluateAll((nodes) =>
        nodes.flatMap((node) => {
          const card = node.querySelector(".oshi-video-card")!.getBoundingClientRect()
          return Array.from(node.querySelectorAll(".oshi-video-card__title, .oshi-video-card__creator, .oshi-video-card__meta"))
            .map((line) => ({ line: line.className, overshoot: line.getBoundingClientRect().bottom - card.bottom, height: line.getBoundingClientRect().height }))
            .filter((box) => box.overshoot > 0.5 || box.height < 11)
        }),
      )
      expect(clipped).toEqual([])
      await shot(page, `11-creator-names-${locale}`)
      expectIsolated(rec)
    })
  }

  test("with the feature switch off the Home has no On this day control, request or card line", async ({ page }) => {
    const rec = await openHome(page, CREATOR_ID, { origin: FEATURE_OFF_ORIGIN })
    await expect(page.locator(".oshi-video-card__title", { hasText: "Shelf video one" })).toBeVisible()
    await expect(page.getByLabel("Sort videos")).toBeVisible()
    await expect(page.getByLabel("Content type", { exact: true })).toBeVisible()
    await expect(page.getByRole("button", { name: OPEN_LABEL })).toHaveCount(0)
    await expect(page.getByText("On this day")).toHaveCount(0)
    await expect(page.locator('[class*="oshi-videos__memories"], [class*="oshi-memories"], .oshi-video-card__creator')).toHaveCount(0)
    await tag(page, "MV").click()
    await expect(page.locator(".oshi-video-card").first()).toBeVisible()
    expect(rec.onThisDay).toEqual([])
    await shot(page, "12-feature-off")
    expectIsolated(rec)
  })

  test("the calendar's year field takes ordinary typing", async ({ page }) => {
    const rec = await openHome(page)
    await toggle(page).click()
    await expect(page.locator(".oshi-memories__year").first()).toBeVisible()
    test.skip((await nativeDate(page).count()) > 0, "touch projects use the browser's own date selector")
    await page.locator("button.oshi-memories__date-button").click()
    const year = page.getByRole("spinbutton", { name: "Year" })
    const grid = page.locator(".oshi-memories__calendar caption")
    await year.press("Control+a")
    await year.pressSequentially("2019")
    await expect(year).toHaveValue("2019")
    await expect(grid).toContainText("2019")
    await year.press("Backspace")
    await expect(year).toHaveValue("201")
    await year.press("Tab") // incomplete: the field returns to the year the grid shows
    await expect(year).toHaveValue("2019")
    await year.press("ArrowUp")
    await expect(grid).toContainText("2020")
    expectIsolated(rec)
  })

  test("opening On this day does not narrow the Topic Tags", async ({ page }) => {
    const rec = await openHome(page)
    await expect(tag(page, "MV")).toBeVisible()
    const width = () => page.locator(".oshi-videos__tags").evaluate((node) => node.clientWidth)
    const closed = await width()
    await toggle(page).click()
    await expect(page.locator(".oshi-memories__year").first()).toBeVisible()
    expect(await width(), `closed ${closed}px`).toBeGreaterThanOrEqual(closed - 1)
    // The date button still shows its widest date in full, and the toggle keeps its name.
    await pickDate(page, 12, 28)
    expect(await page.locator(".oshi-memories__date-text").evaluate((node) => node.scrollWidth <= node.clientWidth + 1), "the date is not clipped").toBe(true)
    await expect(toggle(page)).toHaveAttribute("title", OPEN_DESCRIPTION)
    await shot(page, "13-tag-row")
    expectIsolated(rec)
  })

  test("a held-down date step sends few requests and shows the date it stopped on", async ({ page }) => {
    const rec = await openHome(page)
    await toggle(page).click()
    await expect(page.locator(".oshi-memories__year").first()).toBeVisible()
    const before = rec.onThisDay.length
    const next = page.getByRole("button", { name: "Next day" })
    for (let i = 0; i < 20; i++) await next.click()
    await expectDate(page, 12, 15) // 11/25 + 20 days
    await expect.poll(() => lastQuery(rec)).toMatchObject({ month: "12", day: "15" })
    await expect(page.locator(".oshi-memories__empty")).toBeVisible()
    expect(rec.onThisDay.length - before, "far fewer requests than presses").toBeLessThan(15)
    expectIsolated(rec)
  })

  test("the date follows Tokyo past midnight while the page stays open", async ({ page }) => {
    const rec = await openHome(page, CREATOR_ID, { clock: new Date("2026-11-25T14:59:50Z") }) // 23:59:50 in Tokyo
    await toggle(page).click()
    await expect(page.locator(".oshi-memories__year").first()).toBeVisible()
    await expectDate(page, 11, 25)
    await page.clock.fastForward(20_000)
    await expectDate(page, 11, 26)
    await expect.poll(() => lastQuery(rec)).toMatchObject({ month: "11", day: "26" })
    await expect(page.locator(".oshi-video-card__title", { hasText: "Next-day stream" })).toBeVisible()
    expectIsolated(rec)
  })

  for (const words of [
    { locale: "en", visible: "On this day", description: "Show videos from this date in earlier years", prev: "Previous day", pick: "Choose date", next: "Next day" },
    { locale: "zh-TW", visible: "歷年今日", description: "顯示往年同一天的影片", prev: "前一天", pick: "選擇日期", next: "後一天" },
    { locale: "ja", visible: "過去の今日", description: "過去の年の同じ日の動画を表示", prev: "前の日", pick: "日付を選択", next: "次の日" },
  ]) {
    test(`keyboard alone opens, steps, picks and closes the view, and every control is named (${words.locale})`, async ({ page }) => {
      const rec = await openHome(page, CREATOR_ID, { locale: words.locale })
      const button = page.locator("button.oshi-videos__memories-toggle")
      /** The focused element is `target`, was reached by keyboard, and draws a solid focus ring. */
      const expectKeyboardFocus = async (target: ReturnType<Page["locator"]>) => {
        await expect(target).toBeFocused()
        expect(await target.evaluate((node) => ({ visible: node.matches(":focus-visible"), outline: getComputedStyle(node).outlineStyle }))).toEqual({ visible: true, outline: "solid" })
      }
      // The name starts with the visible label; the description stays as the tooltip. Where the label is hidden (icon only) the name is unchanged.
      const name = `${words.visible}: ${words.description}`
      await expect(button).toHaveAccessibleName(name)
      await expect(button).toHaveAttribute("title", words.description)
      const shown = (await button.innerText()).trim()
      expect(shown === "" || name.startsWith(shown), `visible text "${shown}"`).toBe(true)
      expect(await button.locator("svg").getAttribute("aria-hidden")).toBe("true")

      await button.focus()
      await page.keyboard.press("Shift+Tab")
      await page.keyboard.press("Tab")
      await expectKeyboardFocus(button)
      await page.keyboard.press("Enter")
      await expect(button).toHaveAttribute("aria-pressed", "true")
      await expect(page.locator(".oshi-memories__year").first()).toBeVisible()
      await expectKeyboardFocus(button)
      await expect(button).toHaveAccessibleName(name) // still named once it is icon only
      expect(await button.locator("svg").isVisible()).toBe(true)

      const previous = page.getByLabel(words.prev, { exact: true })
      const next = page.getByLabel(words.next, { exact: true })
      const date = page.getByLabel(new RegExp(`^${words.pick}: `))
      await page.keyboard.press("Tab")
      await expectKeyboardFocus(previous)
      for (const icon of [previous, next]) expect(await icon.locator("svg").getAttribute("aria-hidden")).toBe("true")
      await page.keyboard.press("Tab")
      if (await nativeDate(page).count()) {
        // Touch projects: the browser's own date input takes focus (its ring is drawn on the face behind it) and Tab walks its own fields.
        await expect(date).toBeFocused()
        expect(await page.locator(".oshi-memories__date-face").evaluate((node) => getComputedStyle(node).outlineStyle)).toBe("solid")
      } else {
        await expectKeyboardFocus(date)
        await page.keyboard.press("Enter") // open the calendar: focus lands on the selected day
        await expect(page.locator('.oshi-memories__calendar button[data-day="25"]')).toBeFocused()
        await page.keyboard.press("ArrowRight")
        await page.keyboard.press("Escape") // cancel: nothing changes and focus returns to the button
        await expect(date).toBeFocused()
        await expectDate(page, 11, 25)
        await page.keyboard.press("Enter")
        await page.keyboard.press("ArrowRight")
        await page.keyboard.press("Enter") // pick the next day from the grid
        await expectDate(page, 11, 26)
        await previous.focus()
        await page.keyboard.press("Space")
        await expectDate(page, 11, 25)
      }
      await next.focus()
      await page.keyboard.press("Enter") // next day
      await expectDate(page, 11, 26)
      await previous.focus()
      await page.keyboard.press("Space")
      await expectDate(page, 11, 25)
      await expect(page.locator(".oshi-memories__card").first()).toBeVisible()

      // Onwards by Tab to a memory card, which opens like any shelf card.
      await next.focus()
      const inCard = () => page.evaluate(() => Boolean(document.activeElement?.closest(".oshi-memories__card")))
      for (let step = 0; step < 15 && !(await inCard()); step++) await page.keyboard.press("Tab")
      expect(await inCard(), "a memory card is reachable by Tab").toBe(true)
      await page.keyboard.press("Enter")
      await expect(page.locator('iframe[src*="mem-"]')).toHaveCount(1)

      await button.focus()
      await page.keyboard.press("Space")
      await expect(button).toHaveAttribute("aria-pressed", "false")
      await expect(page.locator(".oshi-memories__year")).toHaveCount(0)
      expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth + 1), "no horizontal page overflow").toBe(true)
      await shot(page, `14-keyboard-${words.locale}`)
      expectIsolated(rec)
    })
  }

  test("a two-line title keeps the creator name and the whole date line inside the shelf", async ({ page }) => {
    const rec = await openHome(page)
    await toggle(page).click()
    await expect(page.locator(".oshi-memories__year").first()).toBeVisible()
    const thumbnailHeights = () =>
      page.locator(".oshi-memories__card .oshi-video-card__thumbnail").evaluateAll((nodes) => [...new Set(nodes.map((node) => Math.round(node.getBoundingClientRect().height)))])
    // One card keeps its short title while its neighbours wrap: thumbnails must still line up.
    await page.locator(".oshi-memories__card .oshi-video-card__title").evaluateAll((nodes) => {
      nodes.slice(1).forEach((node) => (node.textContent = "A long memory title that certainly wraps onto a second line of its card, as real stream titles do"))
    })
    expect(await thumbnailHeights()).toHaveLength(1)
    // The fixture titles are short; real ones wrap. Layout only, so the text is replaced in place.
    await page.locator(".oshi-memories__card .oshi-video-card__title").evaluateAll((nodes) => {
      for (const node of nodes) node.textContent = "A long memory title that certainly wraps onto a second line of its card, as real stream titles do"
    })
    await page.locator(".oshi-memories__card").first().scrollIntoViewIfNeeded()

    const cards = await page.locator(".oshi-memories__card .oshi-video-card").evaluateAll((nodes) =>
      nodes.map((card) => {
        const shelf = card.closest(".oshi-videos__list")!.parentElement!.getBoundingClientRect()
        const box = (name: string) => card.querySelector(`.oshi-video-card__${name}`)!.getBoundingClientRect()
        const limit = Math.min(shelf.bottom, card.getBoundingClientRect().bottom) + 0.5
        return {
          titleLines: Math.round(box("title").height / 14),
          creatorVisible: box("creator").height > 0 && box("creator").bottom <= limit,
          dateVisible: box("meta").height > 0 && box("meta").bottom <= limit,
          thumbnailHeight: Math.round(box("thumbnail").height),
          thumbnailWidth: Math.round(box("thumbnail").width),
        }
      }),
    )
    expect(cards.length).toBeGreaterThan(0)
    for (const card of cards) {
      expect(card).toMatchObject({ titleLines: 2, creatorVisible: true, dateVisible: true })
      // The thumbnail gives up the few pixels the extra line needs, and stays a recognisable picture.
      expect(card.thumbnailHeight).toBeGreaterThan(card.thumbnailWidth * 0.45)
    }
    await expect
      .poll(() => page.locator(".oshi-memories__card img").first().evaluate((img: HTMLImageElement) => img.complete && img.naturalWidth > 0))
      .toBe(true)
    await shot(page, "15-two-line-titles")
    expectIsolated(rec)
  })

  test("opening a memory uses the normal video selection path", async ({ page }) => {
    const rec = await openHome(page)
    await toggle(page).click()
    await expect(page.locator(".oshi-memories__year").first()).toBeVisible()
    await page.locator(".oshi-memories__card", { hasText: "2025 Minecraft night stream" }).locator("button").click()
    // The same selection the shelf's cards run: the main player now embeds the chosen video.
    await expect(page.locator('iframe[src*="mem-2025-live"]')).toHaveCount(1)
    expect(MEMORY_CATALOG.some((row) => row.videoId === "mem-2025-live")).toBe(true)
    expectIsolated(rec)
  })
})
