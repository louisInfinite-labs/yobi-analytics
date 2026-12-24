import type { VideoContentType } from "./oshiVideosQuery"
import { SHORT_VIDEO_FILTER, type VideoSectionSelection } from "./specialVideoFilters"

/** F37 "On this day": every date here is a calendar date in the app's own Tokyo rule (the same canonical zone the backend dates the memories in). */
export const ON_THIS_DAY_TIME_ZONE = "Asia/Tokyo"

/** A month/day with no year: the thing the control selects. February 29 is a valid value (it simply has results only in leap years). */
export interface MonthDay {
  month: number
  day: number
}

/** 2024 is a leap year, so it is the calendar every month/day computation walks (Feb has 29 days, Dec 31 -> Jan 1 wraps). */
const CALENDAR_YEAR = 2024

/** A calendar date in Tokyo: the month/day the view selects, plus the year that decides which years count as previous ones. */
export interface TokyoDate extends MonthDay {
  year: number
}

/** Today's date in Tokyo, whatever the browser's own zone is. */
export function todayInTokyo(now: Date = new Date()): TokyoDate {
  const parts = new Intl.DateTimeFormat("en-US", { timeZone: ON_THIS_DAY_TIME_ZONE, year: "numeric", month: "numeric", day: "numeric" }).formatToParts(now)
  const pick = (type: string) => Number(parts.find((part) => part.type === type)?.value)
  return { year: pick("year"), month: pick("month"), day: pick("day") }
}

/** Today's month/day in Tokyo, whatever the browser's own zone is. */
export function todayMonthDay(now: Date = new Date()): MonthDay {
  const { month, day } = todayInTokyo(now)
  return { month, day }
}

const DAY_MS = 86_400_000
/** Tokyo is UTC+9 all year (no daylight saving). */
const TOKYO_OFFSET_MS = 9 * 3_600_000

/** Milliseconds from `now` to the next midnight in Tokyo. */
export function msUntilTokyoMidnight(now: Date = new Date()): number {
  return DAY_MS - ((now.getTime() + TOKYO_OFFSET_MS) % DAY_MS)
}

/** How many days a month can have (February is 29: the leap day is selectable). */
export function daysInMonth(month: number): number {
  return new Date(Date.UTC(CALENDAR_YEAR, month, 0)).getUTCDate()
}

/** Keeps a day inside its month (switching from Jan 31 to February lands on Feb 29, never an invalid date). */
export function clampMonthDay({ month, day }: MonthDay): MonthDay {
  return { month, day: Math.min(Math.max(1, day), daysInMonth(month)) }
}

/** The month/day `delta` days away, wrapping across the year boundary (Dec 31 + 1 = Jan 1) and passing through Feb 29. */
export function shiftMonthDay({ month, day }: MonthDay, delta: number): MonthDay {
  const shifted = new Date(Date.UTC(CALENDAR_YEAR, month - 1, day + delta))
  return { month: shifted.getUTCMonth() + 1, day: shifted.getUTCDate() }
}

/** What the backend filters by, derived from the tag bar's selection and the content-type dropdown the Video List already has. */
export interface OnThisDayFilters {
  topic: string
  contentType: VideoContentType | "short"
  excludeShorts: boolean
}

/** The ONE place the Video List's existing controls become an On-this-day filter: ALL = every topic, a topic tag = that topic, the two
 * quick filters = their fixed content type, Short = the Short content format; the content-type dropdown narrows ALL / a topic exactly
 * as it does for the shelf. Like the shelf, ALL and topics leave Shorts out (Short is its own category). */
export function buildOnThisDayFilters(selection: VideoSectionSelection, contentType: VideoContentType): OnThisDayFilters {
  if (selection === SHORT_VIDEO_FILTER) return { topic: "all", contentType: "short", excludeShorts: false }
  if (selection === "latestVideos") return { topic: "all", contentType: "upload", excludeShorts: true }
  if (selection === "latestLive") return { topic: "all", contentType: "live", excludeShorts: true }
  return { topic: selection, contentType, excludeShorts: true }
}

/** Stable identity of one On-this-day request: the same key asks for the same data. `currentYear` is part of it because the same month/day
 * answers differently once a new year has started (the year that just ended becomes a previous one). */
export function onThisDayQueryKey(creatorId: string, monthDay: MonthDay, filters: OnThisDayFilters, currentYear?: number): string {
  return JSON.stringify([creatorId, monthDay.month, monthDay.day, filters.topic, filters.contentType, filters.excludeShorts, currentYear ?? null])
}

/** Gregorian leap-year rule (the only years in which February 29 exists as a real calendar date). */
export function isLeapYear(year: number): boolean {
  return (year % 4 === 0 && year % 100 !== 0) || year % 400 === 0
}

/** The year a calendar shows for a month/day: the year the user is browsing, except that February 29 needs a leap year (the latest one at or before it). */
export function calendarYearFor({ month, day }: MonthDay, browsingYear: number): number {
  if (month !== 2 || day !== 29) return browsingYear
  let year = browsingYear
  while (!isLeapYear(year)) year -= 1
  return year
}

/** Days in a month of a real year (February is 28 or 29 depending on the year), unlike {@link daysInMonth}, which always offers the leap day. */
export function daysInMonthOfYear(year: number, month: number): number {
  return new Date(Date.UTC(year, month, 0)).getUTCDate()
}

const pad2 = (value: number) => String(value).padStart(2, "0")

/** The `YYYY-MM-DD` value of a native date input for this month/day; the year only makes the value a real date and never reaches the query. */
export function toDateInputValue(monthDay: MonthDay, browsingYear: number): string {
  return `${String(calendarYearFor(monthDay, browsingYear)).padStart(4, "0")}-${pad2(monthDay.month)}-${pad2(monthDay.day)}`
}

/** Reads a native date input value; an empty or malformed value (the picker was cleared) is not a selection, so it returns null. The year is returned
 * so the picker can stay on the year the user browsed to, but callers must select by month and day only. */
export function parseDateInputValue(value: string): (TokyoDate) | null {
  const match = /^(\d{4})-(\d{2})-(\d{2})$/.exec(value)
  if (!match) return null
  const [year, month, day] = [Number(match[1]), Number(match[2]), Number(match[3])]
  if (month < 1 || month > 12 || day < 1 || day > daysInMonthOfYear(year, month)) return null
  return { year, month, day }
}

/** The weeks of a month as rows of seven (Sunday first): a day number, or null for the blank cells before the 1st and after the last day. */
export function monthGrid(year: number, month: number): Array<Array<number | null>> {
  const lead = new Date(Date.UTC(year, month - 1, 1)).getUTCDay()
  const cells: Array<number | null> = [...Array.from({ length: lead }, () => null), ...Array.from({ length: daysInMonthOfYear(year, month) }, (_, index) => index + 1)]
  while (cells.length % 7 !== 0) cells.push(null)
  return Array.from({ length: cells.length / 7 }, (_, row) => cells.slice(row * 7, row * 7 + 7))
}

/** The short date the picker button shows ("Dec 22" in English, "12月22日" in Chinese and Japanese, whose own number formats would give "12/22"). */
export function formatMonthDayLabel({ month, day }: MonthDay, locale: string): string {
  if (locale !== "en") return `${month}月${day}日`
  return new Intl.DateTimeFormat("en-US", { month: "short", day: "numeric", timeZone: "UTC" }).format(new Date(Date.UTC(CALENDAR_YEAR, month - 1, day)))
}
