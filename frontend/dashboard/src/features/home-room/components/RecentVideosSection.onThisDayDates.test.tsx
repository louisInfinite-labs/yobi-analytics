import { act, fireEvent, render, screen } from "@testing-library/react"
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest"
import { RecentVideosSection } from "./RecentVideosSection"
import { fetchOshiVideos } from "../data/oshiVideos"
import { fetchOnThisDay, type OnThisDayResult } from "../data/onThisDay"
import { fetchVideoTopics } from "../data/videoTopics"
import { MIN_REQUEST_INTERVAL_MS } from "../hooks/useOnThisDay"
import { msUntilTokyoMidnight, onThisDayQueryKey, todayInTokyo } from "../model/onThisDay"
import { getCreators, toLegacyRosterId } from "../../../entities/creator/data/creatorRegistry"
import { resetAllSharedStateForTests } from "../../../shared/state/sharedState"

// F37 On this day over time: Tokyo's date while the page stays open, the pace of requests, and when pictures load. DETERMINISTIC TEST DATA.

Element.prototype.setPointerCapture ??= () => {}
Element.prototype.releasePointerCapture ??= () => {}
Element.prototype.hasPointerCapture ??= () => false

vi.mock("../data/oshiVideos", () => ({ fetchOshiVideos: vi.fn() }))
vi.mock("../data/videoTopics", () => ({ fetchVideoTopics: vi.fn() }))
vi.mock("../data/onThisDay", async (importOriginal) => ({ ...(await importOriginal<typeof import("../data/onThisDay")>()), fetchOnThisDay: vi.fn() }))
const noLiveStreams = vi.hoisted(() => ({ streams: [], isLoading: false, error: null }))
vi.mock("../../../shared/api/hooks/useLiveStreams", () => ({ useLiveStreams: () => noLiveStreams }))

const shelfMock = vi.mocked(fetchOshiVideos)
const memoriesMock = vi.mocked(fetchOnThisDay)
const topicsMock = vi.mocked(fetchVideoTopics)
const [CREATOR] = getCreators()
const LEGACY = toLegacyRosterId(CREATOR)
const OPEN = "On this day: Show videos from this date in earlier years"

const RESULT: OnThisDayResult = {
  years: [{ year: 2025, videos: [{ videoId: "m2025", title: "Memory 2025", topic: null, contentType: "upload", date: "2025-10-28", eventAt: "2025-10-28T03:00:00+00:00", dateKind: "published" }] }],
  total: 1,
  truncated: false,
  coverage: { catalogStart: "2019-07-18", undatedLivestreams: 0 },
  unavailable: false,
}

const lastDate = () => memoriesMock.mock.calls.at(-1)![1]
const selected = () => [(screen.getByRole("combobox", { name: "Month" }) as HTMLSelectElement).value, (screen.getByRole("combobox", { name: "Day" }) as HTMLSelectElement).value]
/** Runs the timers and lets the settled promises render. */
const advance = (ms: number) => act(async () => void (await vi.advanceTimersByTimeAsync(ms)))
const press = (name: string) => act(async () => void fireEvent.click(screen.getByRole("button", { name })))

async function open() {
  render(<RecentVideosSection creatorId={LEGACY} onSelectVideo={vi.fn()} />)
  await advance(50)
  await press(OPEN)
  await advance(50)
}

beforeEach(() => {
  vi.stubEnv("VITE_ON_THIS_DAY_ENABLED", "true")
  // Timers, Date and performance.now are all faked. 2026-10-28 23:59:00 in Tokyo.
  vi.useFakeTimers({ toFake: ["Date", "setTimeout", "clearTimeout", "performance"], now: new Date("2026-10-28T14:59:00Z") })
  window.localStorage.clear()
  window.localStorage.setItem("yobi.locale", "en")
  resetAllSharedStateForTests()
  shelfMock.mockReset().mockResolvedValue({ videos: [{ videoId: "shelf1", title: "Shelf video", publishedAt: "2026-10-01T00:00:00+00:00", contentFormat: "normal_video" }], nextOffset: 1, hasMore: false })
  topicsMock.mockReset().mockResolvedValue([])
  memoriesMock.mockReset().mockResolvedValue(RESULT)
})
afterEach(() => {
  vi.useRealTimers()
  vi.unstubAllEnvs()
})

describe("On this day: the Tokyo calendar", () => {
  it("reads the Tokyo year, month and day and counts down to Tokyo midnight", () => {
    expect(todayInTokyo(new Date("2026-12-31T15:00:00Z"))).toEqual({ year: 2027, month: 1, day: 1 })
    expect(todayInTokyo(new Date("2026-12-31T14:59:59Z"))).toEqual({ year: 2026, month: 12, day: 31 })
    expect(msUntilTokyoMidnight(new Date("2026-12-31T14:59:59Z"))).toBe(1000)
    expect(msUntilTokyoMidnight(new Date("2026-12-31T15:00:00Z"))).toBe(86_400_000)
  })

  it("keys a request by Tokyo's current year", () => {
    const filters = { topic: "all", contentType: "all" as const, excludeShorts: true }
    expect(onThisDayQueryKey("a", { month: 1, day: 1 }, filters, 2026)).not.toBe(onThisDayQueryKey("a", { month: 1, day: 1 }, filters, 2027))
  })

  it("moves to the new day when Tokyo passes midnight while the view is open", async () => {
    await open()
    expect(selected()).toEqual(["10", "28"])
    expect(lastDate()).toEqual({ month: 10, day: 28 })

    await advance(62_000)

    expect(selected()).toEqual(["10", "29"])
    expect(lastDate()).toEqual({ month: 10, day: 29 })
  })

  it("opens on the current day when midnight passed before the view was opened", async () => {
    render(<RecentVideosSection creatorId={LEGACY} onSelectVideo={vi.fn()} />)
    await advance(62_000)
    expect(memoriesMock).not.toHaveBeenCalled()

    await press(OPEN)
    await advance(50)

    expect(selected()).toEqual(["10", "29"])
    expect(lastDate()).toEqual({ month: 10, day: 29 })
  })

  it("catches up when a sleeping page becomes visible again", async () => {
    await open()
    vi.setSystemTime(new Date("2026-11-02T03:00:00Z")) // days passed without the timer firing

    await act(async () => void document.dispatchEvent(new Event("visibilitychange")))
    await advance(MIN_REQUEST_INTERVAL_MS)

    expect(selected()).toEqual(["11", "2"])
  })

  it("keeps a date the visitor picked, and follows today again once today is picked", async () => {
    await open()
    await press("Previous day")
    await advance(MIN_REQUEST_INTERVAL_MS)
    await advance(62_000)
    expect(selected()).toEqual(["10", "27"]) // picked: midnight does not move it

    await press("Next day")
    await press("Next day") // 10/29 is today now
    await advance(MIN_REQUEST_INTERVAL_MS)
    await advance(86_400_000)

    expect(selected()).toEqual(["10", "30"])
  })

  it("asks again for the same picked date once a new year starts", async () => {
    vi.setSystemTime(new Date("2026-12-31T14:59:00Z"))
    await open()
    await press("Previous day")
    await advance(MIN_REQUEST_INTERVAL_MS)
    const before = memoriesMock.mock.calls.length
    expect(lastDate()).toEqual({ month: 12, day: 30 })

    await advance(62_000)

    expect(selected()).toEqual(["12", "30"])
    expect(memoriesMock.mock.calls.length).toBe(before + 1)
    expect(lastDate()).toEqual({ month: 12, day: 30 })
  })

  it("sets no date timer while the feature is off", async () => {
    vi.stubEnv("VITE_ON_THIS_DAY_ENABLED", "")
    const timers = vi.spyOn(window, "setTimeout")
    render(<RecentVideosSection creatorId={LEGACY} onSelectVideo={vi.fn()} />)
    await advance(50)

    expect(timers.mock.calls.filter(([, delay]) => (delay ?? 0) > 3_600_000)).toEqual([])
    timers.mockRestore()
  })
})

describe("On this day: request pace", () => {
  it("sends the first request at once", async () => {
    render(<RecentVideosSection creatorId={LEGACY} onSelectVideo={vi.fn()} />)
    await advance(50)

    await press(OPEN)

    expect(memoriesMock).toHaveBeenCalledTimes(1)
  })

  it("coalesces a held-down date step and ends on the newest date", async () => {
    await open()
    memoriesMock.mockClear()

    // Thirty presses 33 ms apart, like a repeating key: about one second.
    for (let i = 0; i < 30; i++) {
      await press("Next day")
      await advance(33)
    }
    await advance(MIN_REQUEST_INTERVAL_MS)

    expect(memoriesMock.mock.calls.length).toBeLessThanOrEqual(5)
    expect(memoriesMock.mock.calls.length).toBeGreaterThan(1)
    expect(lastDate()).toEqual({ month: 11, day: 27 })
    expect(selected()).toEqual(["11", "27"])
  })

  it("asks about once a second while a date step stays held down", async () => {
    await open()
    await advance(5_000)
    memoriesMock.mockClear()

    // Ninety presses 33 ms apart: about three seconds of a repeating key. The rate limit is shared by every visitor.
    for (let i = 0; i < 90; i++) {
      await press("Next day")
      await advance(33)
    }
    await advance(MIN_REQUEST_INTERVAL_MS)

    expect(memoriesMock.mock.calls.length).toBeLessThanOrEqual(5) // the first press, about one a second, and the date it stopped on
    expect(lastDate()).toEqual({ month: 1, day: 26 })
    expect(selected()).toEqual(["1", "26"])
  })

  it("does not delay a request made after a pause", async () => {
    await open()
    await advance(5_000)
    memoriesMock.mockClear()

    await press("Next day")

    expect(memoriesMock).toHaveBeenCalledTimes(1)
  })
})

describe("On this day: pictures", () => {
  it("loads memory pictures lazily and leaves the shelf's own cards as they were", async () => {
    render(<RecentVideosSection creatorId={LEGACY} onSelectVideo={vi.fn()} />)
    await advance(50)
    expect(document.querySelector(".oshi-video-card img")?.getAttribute("loading")).toBeNull()

    await press(OPEN)
    await advance(50)

    const pictures = Array.from(document.querySelectorAll(".oshi-memories__card img"))
    expect(pictures.length).toBeGreaterThan(0)
    expect(pictures.every((picture) => picture.getAttribute("loading") === "lazy")).toBe(true)
  })
})
