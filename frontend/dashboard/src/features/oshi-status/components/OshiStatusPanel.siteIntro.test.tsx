/** Home's site identity in the status column: the site's name is the page's one <h1> (HomeSiteHeading), visually hidden, above the creator header,
 * whose creator name is a heading one level below. The column shows no title, description, live line, feature list or text link block at any
 * width or in any language. The API never answers here: none of it may depend on API data. */
import { render, screen } from "@testing-library/react"
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest"
import { OshiStatusPanel } from "./OshiStatusPanel"
import * as useLastVisit from "../hooks/useLastVisit"
import { fetchOshiStatus } from "../data/oshiStatus"
import type { HomeAllFeed } from "../../home-room/hooks/useHomeAllFeed"
import { resetAllSharedStateForTests } from "../../../shared/state/sharedState"

vi.mock("../hooks/useLastVisit", async () => {
  const actual = await vi.importActual<typeof import("../hooks/useLastVisit")>("../hooks/useLastVisit")
  return { ...actual, usePreviousVisit: vi.fn() }
})
vi.mock("../data/oshiStatus", () => ({ fetchOshiStatus: vi.fn() }))
vi.mock("../data/allCreatorMilestones", async () => {
  const actual = await vi.importActual<typeof import("../data/allCreatorMilestones")>("../data/allCreatorMilestones")
  return { ...actual, getCachedAllCreatorMilestones: vi.fn(() => null), loadAllCreatorMilestones: vi.fn(() => Promise.reject(new Error("not under test"))) }
})

const now = new Date(2026, 8, 10, 12, 0, 0)
const initialWidth = window.innerWidth

/** A feed that is still loading and never answers: the section must not depend on it. */
function feed(): HomeAllFeed {
  const page = { videos: [], loading: true, error: null, loadMore: vi.fn(), hasMore: true }
  return { ...page, page }
}

function renderPanel(width: number) {
  window.innerWidth = width
  render(<OshiStatusPanel creatorId="ch_aizawa_ema" status={{ kind: "offline" }} feed={feed()} now={now} onSelectVideo={vi.fn()} nowPlayingTitle={null} />)
}

/** The status column's direct children, as "recent" / "other", in order. */
function columnOrder(): string[] {
  const body = document.querySelector(".oshi-status__body")
  return [...(body?.children ?? [])].map((el) => (el.classList.contains("oshi-status__section--recent") ? "recent" : "other"))
}

/** A phrase of each removed text, per language: the site description and the feature list. */
const REMOVED = {
  en: ["brings livestreams, new videos", "About OshiYobi", "Live Status: open it", "upcoming and ongoing streams", "Video list:", "choose your Oshi"],
  "zh-TW": ["整理在同一個地方", "關於 OshiYobi", "用右下角的按鈕打開", "按日期列出", "影片清單：", "選擇你的推し"],
  // "OshiYobi について" (the removed ja heading) also begins the kept About link, so it is not listed.
  ja: ["ひとつにまとめて確認", "右下のボタンで開き", "日ごとに表示します", "動画リスト：", "推しの選択や"],
} as const

beforeEach(() => {
  vi.mocked(fetchOshiStatus).mockReset()
  vi.mocked(fetchOshiStatus).mockReturnValue(new Promise(() => undefined))
  vi.mocked(useLastVisit.usePreviousVisit).mockReturnValue(null)
  window.localStorage.clear()
  window.localStorage.setItem("yobi.locale", "en")
  resetAllSharedStateForTests()
  window.history.pushState({}, "", "/")
})

afterEach(() => {
  window.innerWidth = initialWidth
})

describe("site identity in the status column", () => {
  it.each([1280, 800, 412])("width %i: the hidden site heading is the page's one <h1>; the creator header is the first visible block; the creator name is an <h2>", (width) => {
    renderPanel(width)
    const panel = document.querySelector(".oshi-status")!
    expect(panel.firstElementChild).toHaveClass("sr-only")
    expect(panel.children[1]).toHaveClass("oshi-status__header")
    expect(document.querySelector(".home-site-heading")).toBeNull()
    const h1 = screen.getAllByRole("heading", { level: 1 })
    expect(h1).toHaveLength(1)
    expect(h1[0]).toHaveTextContent("OshiYobi – 推しが呼んでる。")
    expect(screen.getByRole("heading", { level: 2, name: "藍沢エマ" })).toHaveClass("oshi-status__creator-name")
  })

  it.each([1280, 800, 412])("width %i: Latest Activity is the column's last section, and the panel has no text link block", (width) => {
    renderPanel(width)
    expect(columnOrder()).toEqual(["other", "other", "other", "recent"])
    expect([...document.querySelectorAll(".oshi-status a")].map((a) => a.getAttribute("href"))).toEqual([])
  })

  it.each([
    ["en", 1280], ["en", 412], ["zh-TW", 1280], ["zh-TW", 412], ["ja", 1280], ["ja", 412],
  ] as const)("%s at width %i: none of the removed explanatory text is shown", (locale, width) => {
    window.localStorage.setItem("yobi.locale", locale)
    resetAllSharedStateForTests()
    renderPanel(width)
    const text = document.querySelector(".oshi-status")!.textContent ?? ""
    for (const phrase of REMOVED[locale]) expect(text).not.toContain(phrase)
    expect(screen.queryByRole("list")).toBeNull()
  })

  it.each([
    ["en", ["No creator is live right now.", "Live now:", "Starting within 24 hours", "Live Schedule", "More about OshiYobi"]],
    ["zh-TW", ["目前沒有創作者在直播", "直播中：", "24 小時內開播", "直播時間表", "進一步了解 OshiYobi"]],
    ["ja", ["現在配信中のクリエイターはいません", "配信中：", "24 時間以内", "配信スケジュール", "OshiYobi についてもっと見る"]],
  ] as const)("%s: the visible heading, live line and link texts of the former block are gone", (locale, phrases) => {
    window.localStorage.setItem("yobi.locale", locale)
    resetAllSharedStateForTests()
    renderPanel(1280)
    const visible = [...document.querySelectorAll(".oshi-status > :not(.sr-only)")].map((el) => el.textContent ?? "").join(" ")
    for (const phrase of phrases) expect(visible).not.toContain(phrase)
  })

  it("no link in the panel points at a creator URL", () => {
    renderPanel(800)
    expect(document.querySelector('.oshi-status a[href^="/creator"]')).toBeNull()
  })
})
