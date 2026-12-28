import { act, renderHook } from "@testing-library/react"
import { afterAll, afterEach, beforeEach, describe, expect, it, vi } from "vitest"
import { useWeeklySchedule } from "./useWeeklySchedule"
import * as useLiveStreamsModule from "../../../shared/api/hooks/useLiveStreams"
import { resetAllSharedStateForTests } from "../../../shared/state/sharedState"

vi.mock("../../../shared/api/hooks/useLiveStreams", () => ({ useLiveStreams: vi.fn() }))

// A stream that stays LIVE must not pin the seven-day window to its start day: the hold lasts at most 24 hours from the moment it went live.
const env = (globalThis as unknown as { process: { env: Record<string, string | undefined> } }).process.env
const originalTz = env.TZ
const HOUR = 3_600_000
const TICK_MS = 61_000
type StreamDto = ReturnType<typeof useLiveStreamsModule.useLiveStreams>["streams"][number]

const live = (start: Date, scheduled: Date = start): StreamDto => ({
  videoId: "long",
  creatorId: "hoshimachi_suisei",
  channelName: "suisei",
  title: "long",
  status: "live",
  scheduledStart: scheduled.toISOString(),
  actualStart: start.toISOString(),
  thumbnailUrl: "",
  topic: null,
})
const mockStreams = (streams: StreamDto[]) => vi.mocked(useLiveStreamsModule.useLiveStreams).mockReturnValue({ streams, isLoading: false, error: null, recentlyEnded: [] })
const ago = (ms: number) => new Date(Date.now() - ms)

beforeEach(() => {
  env.TZ = "Asia/Tokyo"
  localStorage.clear()
  resetAllSharedStateForTests()
  vi.useFakeTimers()
  vi.setSystemTime(new Date(2026, 11, 28, 12, 0, 0))
})
afterEach(() => {
  vi.useRealTimers()
  vi.restoreAllMocks()
})
afterAll(() => {
  if (originalTz === undefined) delete env.TZ
  else env.TZ = originalTz
})

describe("24-hour limit on holding the schedule's start day", () => {
  it.each([
    ["13 hours", 13 * HOUR, 27],
    ["exactly 24 hours", 24 * HOUR, 27],
    ["24 hours and one minute", 24 * HOUR + 60_000, 28],
    ["13 days", 13 * 24 * HOUR, 28],
  ])("live for %s", (_label, age, startDay) => {
    mockStreams([live(ago(age))])
    const { result } = renderHook(() => useWeeklySchedule())
    // Built here, not in the table: the table is evaluated before the viewer timezone is set.
    expect(result.current.weekStart).toEqual(new Date(2026, 11, startDay))
  })

  it("returns to the current week by itself when the limit passes", async () => {
    mockStreams([live(ago(24 * HOUR - 30_000))])
    const { result } = renderHook(() => useWeeklySchedule())
    expect(result.current.weekStart).toEqual(new Date(2026, 11, 27))

    await act(async () => void (await vi.advanceTimersByTimeAsync(TICK_MS)))

    expect(result.current.weekStart).toEqual(new Date(2026, 11, 28))
    expect(result.current.holdPreviousDay).toBe(false)
  })

  it("counts from the actual start, not from an older scheduled time", () => {
    mockStreams([live(ago(13 * HOUR), ago(5 * 24 * HOUR))])
    const { result } = renderHook(() => useWeeklySchedule())
    expect(result.current.weekStart).toEqual(new Date(2026, 11, 23))
  })

  it("never moves today off the grid, however long before going live the stream was scheduled", () => {
    mockStreams([live(ago(HOUR), ago(8 * 24 * HOUR))])
    const { result } = renderHook(() => useWeeklySchedule(new Set(["picked"])))
    expect(result.current.weekStart).toEqual(new Date(2026, 11, 28))

    act(() => result.current.shiftWeek(-1))
    act(() => result.current.shiftWeek(1))
    expect(result.current.weekStart).toEqual(new Date(2026, 11, 28))
  })

  it("releases a remembered stream that dropped out of the list once it is more than 24 hours old", () => {
    const start = ago(13 * 24 * HOUR).getTime()
    localStorage.setItem("yobi.schedule.overnightPending", JSON.stringify({ long: { creatorId: "hoshimachi_suisei", startMs: start, lastSeenMs: Date.now(), verified: true } }))
    resetAllSharedStateForTests()
    mockStreams([])
    const { result } = renderHook(() => useWeeklySchedule())
    expect(result.current.weekStart).toEqual(new Date(2026, 11, 28))
  })
})

describe("moving a week at a time while a creator filter is applied", () => {
  const SUISEI = new Set(["picked"])

  it("keeps the chosen week across midnight and still returns to the week holding the new date", async () => {
    mockStreams([])
    const { result } = renderHook(() => useWeeklySchedule(SUISEI))
    act(() => result.current.shiftWeek(-1))
    act(() => result.current.shiftWeek(-1))
    expect(result.current.weekStart).toEqual(new Date(2026, 11, 14))

    vi.setSystemTime(new Date(2026, 11, 29, 12, 0, 0))
    await act(async () => void (await vi.advanceTimersByTimeAsync(TICK_MS)))
    expect(result.current.weekStart).toEqual(new Date(2026, 11, 14)) // the rule that follows today never overrides the chosen week

    act(() => result.current.shiftWeek(1))
    expect(result.current.weekStart).toEqual(new Date(2026, 11, 21))
    act(() => result.current.shiftWeek(1))
    expect(result.current.weekStart).toEqual(new Date(2026, 11, 29)) // the window holding today is the current week
  })
})
