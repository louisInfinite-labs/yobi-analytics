import { fireEvent, render, screen } from "@testing-library/react"
import userEvent from "@testing-library/user-event"
import { afterEach, describe, expect, it, vi } from "vitest"
import { MemoryDateControls } from "./MemoryDatePicker"
import type { Locale } from "../../../shared/i18n/translations"
import { calendarYearFor, formatMonthDayLabel, monthGrid, parseDateInputValue, toDateInputValue } from "../model/onThisDay"

// The touch path: the browser's own date input sits over a button-looking face. Calendar (desktop) behaviour is covered in RecentVideosSection.onThisDay.test.tsx.
function coarsePointer(coarse: boolean) {
  vi.stubGlobal("matchMedia", (query: string) => ({ matches: coarse && query.includes("coarse"), media: query, addEventListener: () => {}, removeEventListener: () => {} }))
}
afterEach(() => vi.unstubAllGlobals())

const names: Record<Locale, { pick: string; label: string }> = {
  en: { pick: "Choose date: Dec 22", label: "Dec 22" },
  "zh-TW": { pick: "選擇日期: 12月22日", label: "12月22日" },
  ja: { pick: "日付を選択: 12月22日", label: "12月22日" },
}

describe("MemoryDateControls on touch devices", () => {
  it.each(Object.entries(names))("renders one native date input with the localized label (%s)", (locale, expected) => {
    coarsePointer(true)
    const { container } = render(<MemoryDateControls monthDay={{ month: 12, day: 22 }} onChange={vi.fn()} locale={locale as Locale} />)
    const input = screen.getByLabelText(expected.pick) as HTMLInputElement
    expect(input.type).toBe("date")
    expect(input.value).toMatch(/^\d{4}-12-22$/)
    expect(container.textContent).toContain(expected.label)
    expect(container.querySelector("select")).toBeNull()
  })

  it("selects by month and day only: a change in any year, February 29 included", () => {
    coarsePointer(true)
    const onChange = vi.fn()
    render(<MemoryDateControls monthDay={{ month: 12, day: 22 }} onChange={onChange} locale="en" />)
    const input = screen.getByLabelText(/^Choose date/)
    fireEvent.change(input, { target: { value: "2019-07-04" } })
    expect(onChange).toHaveBeenLastCalledWith({ month: 7, day: 4 })
    fireEvent.change(input, { target: { value: "2024-02-29" } })
    expect(onChange).toHaveBeenLastCalledWith({ month: 2, day: 29 })
  })

  it("ignores a cleared value and keeps the date valid for February 29", () => {
    coarsePointer(true)
    const onChange = vi.fn()
    render(<MemoryDateControls monthDay={{ month: 2, day: 29 }} onChange={onChange} locale="en" />)
    const input = screen.getByLabelText(/^Choose date/) as HTMLInputElement
    expect(input.value).toMatch(/^\d{3}[2468048]-02-29$/)
    fireEvent.change(input, { target: { value: "" } })
    expect(onChange).not.toHaveBeenCalled()
  })

  it("uses the calendar popup button, not an input, on a fine pointer", () => {
    coarsePointer(false)
    const { container } = render(<MemoryDateControls monthDay={{ month: 12, day: 22 }} onChange={vi.fn()} locale="en" />)
    expect(container.querySelector('input[type="date"]')).toBeNull()
    expect(screen.getByRole("button", { name: "Choose date: Dec 22" }).getAttribute("aria-haspopup")).toBe("dialog")
  })
})

describe("typing a year in the calendar popup", () => {
  async function openCalendar() {
    coarsePointer(false)
    const onChange = vi.fn()
    const user = userEvent.setup()
    render(<MemoryDateControls monthDay={{ month: 12, day: 22 }} onChange={onChange} locale="en" />)
    await user.click(screen.getByRole("button", { name: /^Choose date/ }))
    const year = screen.getByRole("spinbutton", { name: "Year" }) as HTMLInputElement
    return { user, onChange, year, grid: () => screen.getByRole("grid").querySelector("caption")!.textContent }
  }

  it("keeps each partial keystroke and moves the grid once four digits are in", async () => {
    const { user, onChange, year, grid } = await openCalendar()
    const startYear = year.value
    await user.clear(year)
    expect(year.value).toBe("")
    for (const [digit, shown] of [["2", "2"], ["0", "20"], ["1", "201"]]) {
      await user.type(year, digit)
      expect(year.value).toBe(shown)
      expect(grid()).toBe(`December ${startYear}`)
    }
    await user.type(year, "9")
    expect(year.value).toBe("2019")
    expect(grid()).toBe("December 2019")
    expect(document.activeElement).toBe(year)
    expect(onChange, "the year alone selects nothing").not.toHaveBeenCalled()
  })

  it("replaces a selected year and supports Backspace", async () => {
    const { user, year, grid } = await openCalendar()
    await user.tripleClick(year)
    await user.keyboard("2019")
    expect(grid()).toBe("December 2019")
    await user.type(year, "{Backspace}")
    expect(year.value).toBe("201")
    await user.type(year, "8")
    expect(grid()).toBe("December 2018")
  })

  it.each([["incomplete", "20"], ["before the range", "1800"], ["after the range", "2500"]])("restores the viewed year after %s input on blur or Enter", async (_name, typed) => {
    const { user, year, grid } = await openCalendar()
    const startYear = year.value
    for (const leave of [() => user.keyboard("{Enter}"), () => user.tab()]) {
      await user.clear(year)
      await user.type(year, typed)
      await leave()
      expect(year.value).toBe(startYear)
      expect(grid()).toBe(`December ${startYear}`)
    }
  })
})

describe("date model helpers", () => {
  it("formats the label per language", () => {
    expect(formatMonthDayLabel({ month: 2, day: 29 }, "en")).toBe("Feb 29")
    expect(formatMonthDayLabel({ month: 2, day: 29 }, "ja")).toBe("2月29日")
    expect(formatMonthDayLabel({ month: 12, day: 22 }, "zh-TW")).toBe("12月22日")
  })
  it("February 29 always gets a leap year, other dates keep the browsing year", () => {
    expect(calendarYearFor({ month: 2, day: 29 }, 2026)).toBe(2024)
    expect(calendarYearFor({ month: 2, day: 29 }, 2100)).toBe(2096)
    expect(calendarYearFor({ month: 3, day: 1 }, 2026)).toBe(2026)
    expect(toDateInputValue({ month: 2, day: 29 }, 2026)).toBe("2024-02-29")
  })
  it("parses only real dates", () => {
    expect(parseDateInputValue("2024-02-29")).toEqual({ year: 2024, month: 2, day: 29 })
    expect(parseDateInputValue("2025-02-29")).toBeNull()
    expect(parseDateInputValue("")).toBeNull()
    expect(parseDateInputValue("2025-13-01")).toBeNull()
  })
  it("lays a month out in weeks of seven", () => {
    const grid = monthGrid(2026, 12)
    expect(grid.every((week) => week.length === 7)).toBe(true)
    expect(grid.flat().filter((cell) => cell !== null)).toHaveLength(31)
    expect(grid[0].indexOf(1)).toBe(2) // 2026-12-01 is a Tuesday
  })
})
