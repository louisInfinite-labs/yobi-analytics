import { render, screen, waitFor } from "@testing-library/react"
import userEvent from "@testing-library/user-event"
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest"
import { LiveSchedulePage } from "./LiveSchedulePage"
import { resetAllSharedStateForTests } from "../../shared/state/sharedState"
import * as liveStreams from "../../shared/api/liveStreams"
import { getCreatorById, toLegacyRosterId } from "../../entities/creator/data/creatorRegistry"

Element.prototype.scrollIntoView ??= () => {}

vi.mock("../../shared/api/liveStreams", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../../shared/api/liveStreams")>()),
  fetchLiveStreams: vi.fn(),
}))

const stream = (videoId: string, creatorId: string, status: liveStreams.LiveStreamDto["status"], start: Date): liveStreams.LiveStreamDto => ({
  videoId,
  creatorId,
  channelName: creatorId,
  title: videoId,
  status,
  scheduledStart: start.toISOString(),
  actualStart: status === "live" ? start.toISOString() : null,
  thumbnailUrl: "",
  topic: null,
})

const SUISEI = toLegacyRosterId(getCreatorById("hoshimachi_suisei")!)
const shown = () => Array.from(document.querySelectorAll(".stream-avatar-button")).map((node) => node.getAttribute("aria-label")!).sort()
const range = () => document.querySelector(".week-selector__label")!.textContent
const previous = () => screen.getByRole("button", { name: "Previous week" })
const next = () => screen.getByRole("button", { name: "Next week" })
const noArrows = () => expect(screen.queryByRole("button", { name: /(Previous|Next) week/ })).not.toBeInTheDocument()

async function renderPage(now: Date, streams: liveStreams.LiveStreamDto[]) {
  vi.setSystemTime(now)
  vi.mocked(liveStreams.fetchLiveStreams).mockResolvedValue(streams)
  const user = userEvent.setup({ advanceTimers: vi.advanceTimersByTime, pointerEventsCheck: 0 })
  render(<LiveSchedulePage />)
  await waitFor(() => expect(shown().length).toBeGreaterThan(0))
  return user
}
/** Toggle Suisei in the filter drawer. */
async function toggleSuisei(user: ReturnType<typeof userEvent.setup>) {
  if (!document.querySelector(".schedule-creator-drawer.ant-drawer-open")) await user.click(screen.getByRole("button", { name: "Filter by creator" }))
  const tile = await waitFor(() => {
    const found = document.querySelector<HTMLElement>(`.schedule-creator-item[data-channel-id="${SUISEI}"]`)
    expect(found).not.toBeNull()
    return found!
  })
  await user.click(tile)
}

beforeEach(() => {
  localStorage.clear()
  localStorage.setItem("yobi.locale", "en")
  resetAllSharedStateForTests()
  vi.useFakeTimers({ toFake: ["Date"] })
})
afterEach(() => {
  vi.useRealTimers()
})

// Mon 2026-12-28 12:00; Suisei has been live since Tue 12-15, and Ema has a stream today.
const NOW = new Date(2026, 11, 28, 12, 0, 0)
const FIXTURE = [
  stream("SUISEI-LONG", "hoshimachi_suisei", "live", new Date(2026, 11, 15, 21, 0)),
  stream("EMA-TODAY", "aizawa_ema", "upcoming", new Date(2026, 11, 28, 18, 0)),
]

describe("Schedule week navigation with a creator filter", () => {
  it("shows the current week, without arrows, while no creator is selected", async () => {
    await renderPage(NOW, FIXTURE)
    expect(range()).toBe("Dec 28 - Jan 3")
    expect(shown()).toEqual(["EMA-TODAY"])
    noArrows()
  })

  it("offers the long-running creator in the filter and reaches the week the stream started in, then returns", async () => {
    const user = await renderPage(NOW, FIXTURE)
    await toggleSuisei(user)
    expect(range()).toBe("Dec 28 - Jan 3")
    expect(shown()).toEqual([])

    await user.click(previous())
    expect(range()).toBe("Dec 21 - Dec 27")
    await user.click(previous())
    expect(range()).toBe("Dec 14 - Dec 20")
    expect(shown()).toEqual(["SUISEI-LONG"])

    await user.click(next())
    await user.click(next())
    expect(range()).toBe("Dec 28 - Jan 3")
    await user.click(next())
    expect(range()).toBe("Jan 4 - Jan 10")
  })

  it("keeps every selected creator in the filter on another week, so each can be un-picked", async () => {
    const user = await renderPage(NOW, FIXTURE)
    await toggleSuisei(user)
    const ema = toLegacyRosterId(getCreatorById("aizawa_ema")!)
    await user.click(document.querySelector<HTMLElement>(`.schedule-creator-item[data-channel-id="${ema}"]`)!)
    await user.click(previous())
    expect(document.querySelector(`.schedule-creator-item[data-channel-id="${ema}"]`)).not.toBeNull()
  })

  it("goes back to the current week and hides the arrows when the filter is cleared", async () => {
    const user = await renderPage(NOW, FIXTURE)
    await toggleSuisei(user)
    await user.click(previous())
    await toggleSuisei(user)
    expect(range()).toBe("Dec 28 - Jan 3")
    noArrows()
    await toggleSuisei(user)
    expect(range()).toBe("Dec 28 - Jan 3")
  })

  it("steps exactly seven days across a year and month boundary", async () => {
    const user = await renderPage(new Date(2027, 0, 2, 12, 0), [stream("SUISEI-LONG", "hoshimachi_suisei", "live", new Date(2026, 11, 28, 9, 0)), stream("EMA-TODAY", "aizawa_ema", "upcoming", new Date(2027, 0, 2, 18, 0))])
    await toggleSuisei(user)
    expect(range()).toBe("Jan 2 - Jan 8")
    await user.click(previous())
    expect(range()).toBe("Dec 26 - Jan 1")
    expect(shown()).toEqual(["SUISEI-LONG"])
    await user.click(previous())
    expect(range()).toBe("Dec 19 - Dec 25")
    await user.click(previous())
    await user.click(previous())
    expect(range()).toBe("Dec 5 - Dec 11")
    await user.click(previous())
    expect(range()).toBe("Nov 28 - Dec 4")
  })
})
