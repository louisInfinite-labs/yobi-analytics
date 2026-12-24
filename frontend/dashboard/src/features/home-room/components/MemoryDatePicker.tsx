import { useCallback, useEffect, useId, useLayoutEffect, useMemo, useRef, useState, type KeyboardEvent } from "react"
import { createPortal } from "react-dom"
import { CalendarDays, ChevronLeft, ChevronRight } from "lucide-react"
import { t, type Locale } from "../../../shared/i18n/translations"
import {
  calendarYearFor,
  clampMonthDay,
  daysInMonthOfYear,
  formatMonthDayLabel,
  isLeapYear,
  monthGrid,
  parseDateInputValue,
  shiftMonthDay,
  todayInTokyo,
  toDateInputValue,
  type MonthDay,
} from "../model/onThisDay"

const MONTHS = Array.from({ length: 12 }, (_, index) => index + 1)
const MIN_YEAR = 1900
const MAX_YEAR = 2100
const COARSE_POINTER = "(pointer: coarse)"

/** True on touch devices, where the browser's own date UI (the iOS date selector) is the right picker; desktop gets the calendar popup. */
function useCoarsePointer(): boolean {
  const [coarse, setCoarse] = useState(() => typeof window !== "undefined" && typeof window.matchMedia === "function" && window.matchMedia(COARSE_POINTER).matches)
  useEffect(() => {
    if (typeof window.matchMedia !== "function") return undefined
    const query = window.matchMedia(COARSE_POINTER)
    const update = () => setCoarse(query.matches)
    update()
    query.addEventListener("change", update)
    return () => query.removeEventListener("change", update)
  }, [])
  return coarse
}

const clampYear = (year: number) => Math.min(MAX_YEAR, Math.max(MIN_YEAR, year))

/** A month name and the narrow weekday names (Sunday first) in the app's language. */
function calendarNames(locale: Locale) {
  const month = new Intl.DateTimeFormat(locale, { month: "long", timeZone: "UTC" })
  const weekday = new Intl.DateTimeFormat(locale, { weekday: "narrow", timeZone: "UTC" })
  return {
    month: (value: number) => month.format(new Date(Date.UTC(2024, value - 1, 1))),
    weekday: (value: number) => weekday.format(new Date(Date.UTC(2023, 0, 1 + value))),
  }
}

/** The calendar popup for desktop: month and year navigation above a clickable day grid. Picking a day selects its month and day only (the year is a
 * browsing aid) and closes it; Escape or a click outside closes it without changing anything. */
function CalendarPopup({ monthDay, browsingYear, locale, onPick, onClose, anchorRef }: {
  monthDay: MonthDay
  browsingYear: number
  locale: Locale
  onPick: (next: MonthDay) => void
  onClose: () => void
  anchorRef: React.RefObject<HTMLButtonElement | null>
}) {
  const startYear = calendarYearFor(monthDay, browsingYear)
  const [view, setView] = useState({ year: startYear, month: monthDay.month })
  const [focusDay, setFocusDay] = useState(monthDay.day)
  // What is being typed in the year field (null when it shows the viewed year). Partial input must survive: only a whole, in-range year moves the view.
  const [yearDraft, setYearDraft] = useState<string | null>(null)
  const rootRef = useRef<HTMLDivElement>(null)
  const names = useMemo(() => calendarNames(locale), [locale])
  const titleId = useId()
  const lastDay = daysInMonthOfYear(view.year, view.month)
  const day = Math.min(focusDay, lastDay)
  const selectedHere = monthDay.month === view.month && monthDay.day <= lastDay

  // The popup lives in <body> (the controls row clips anything wider than itself) and is placed beside the button: below it, or above when there is
  // no room, and always inside the window whatever its width.
  const place = useCallback(() => {
    const el = rootRef.current
    const anchor = anchorRef.current
    if (!el || !anchor) return
    const margin = 8
    const a = anchor.getBoundingClientRect()
    const width = el.offsetWidth
    const height = el.offsetHeight
    const left = Math.max(margin, Math.min(a.left, window.innerWidth - width - margin))
    const below = a.bottom + 4
    const top = below + height > window.innerHeight - margin && a.top - 4 - height >= margin ? a.top - 4 - height : below
    el.style.left = `${Math.round(left)}px`
    el.style.top = `${Math.round(top)}px`
  }, [anchorRef])
  useLayoutEffect(() => {
    place()
    window.addEventListener("resize", place)
    window.addEventListener("scroll", place, true)
    return () => {
      window.removeEventListener("resize", place)
      window.removeEventListener("scroll", place, true)
    }
  }, [place])
  // Focus lands on the selected day (or the first of the month) when the popup opens or the month changes by keyboard.
  const moveFocus = useRef(true)
  useEffect(() => {
    if (!moveFocus.current) return
    rootRef.current?.querySelector<HTMLButtonElement>('button[data-day][tabindex="0"]')?.focus()
  }, [view, day])
  useEffect(() => {
    const onPointer = (event: PointerEvent) => {
      const target = event.target as Node
      if (!rootRef.current?.contains(target) && !anchorRef.current?.contains(target)) onClose()
    }
    document.addEventListener("pointerdown", onPointer)
    return () => document.removeEventListener("pointerdown", onPointer)
  }, [anchorRef, onClose])

  const go = (year: number, month: number) => {
    let nextYear = year
    let nextMonth = month
    if (nextMonth < 1) { nextMonth = 12; nextYear -= 1 }
    if (nextMonth > 12) { nextMonth = 1; nextYear += 1 }
    setView({ year: clampYear(nextYear), month: nextMonth })
  }
  const step = (delta: number) => {
    const shifted = new Date(Date.UTC(view.year, view.month - 1, day + delta))
    const year = shifted.getUTCFullYear()
    if (year < MIN_YEAR || year > MAX_YEAR) return
    moveFocus.current = true
    setView({ year, month: shifted.getUTCMonth() + 1 })
    setFocusDay(shifted.getUTCDate())
  }
  const onGridKey = (event: KeyboardEvent) => {
    const moves: Record<string, () => void> = {
      ArrowLeft: () => step(-1),
      ArrowRight: () => step(1),
      ArrowUp: () => step(-7),
      ArrowDown: () => step(7),
      PageUp: () => { moveFocus.current = true; go(view.year, view.month - 1) },
      PageDown: () => { moveFocus.current = true; go(view.year, view.month + 1) },
      Home: () => step(-(new Date(Date.UTC(view.year, view.month - 1, day)).getUTCDay())),
      End: () => step(6 - new Date(Date.UTC(view.year, view.month - 1, day)).getUTCDay()),
    }
    const move = moves[event.key]
    if (!move) return
    event.preventDefault()
    move()
  }
  const onRootKey = (event: KeyboardEvent) => {
    if (event.key === "Escape") {
      event.preventDefault()
      event.stopPropagation()
      onClose()
      return
    }
    if (event.key !== "Tab") return
    const focusable = [...(rootRef.current?.querySelectorAll<HTMLElement>('button:not([tabindex="-1"]), select, input') ?? [])].filter((el) => !el.hasAttribute("disabled"))
    if (!focusable.length) return
    const first = focusable[0]
    const last = focusable[focusable.length - 1]
    if (event.shiftKey && document.activeElement === first) { event.preventDefault(); last.focus() }
    else if (!event.shiftKey && document.activeElement === last) { event.preventDefault(); first.focus() }
  }

  const weeks = monthGrid(view.year, view.month)
  return createPortal(
    <div ref={rootRef} className="oshi-memories__calendar" role="dialog" aria-label={t(locale, "memories.calendarAria")} onKeyDown={onRootKey}>
      <div className="oshi-memories__calendar-head">
        <button type="button" className="oshi-memories__calendar-nav" aria-label={t(locale, "memories.prevMonthAria")} onClick={() => { moveFocus.current = false; go(view.year, view.month - 1) }}>
          <ChevronLeft size={14} aria-hidden="true" />
        </button>
        <select
          className="oshi-memories__calendar-month"
          aria-label={t(locale, "memories.monthAria")}
          value={view.month}
          onChange={(event) => { moveFocus.current = false; go(view.year, Number(event.target.value)) }}
        >
          {MONTHS.map((month) => (
            <option key={month} value={month}>{names.month(month)}</option>
          ))}
        </select>
        <input
          className="oshi-memories__calendar-year"
          type="number"
          inputMode="numeric"
          min={MIN_YEAR}
          max={MAX_YEAR}
          aria-label={t(locale, "memories.yearAria")}
          value={yearDraft ?? view.year}
          onChange={(event) => {
            const typed = event.target.value
            setYearDraft(typed)
            const year = Number(typed)
            if (/^\d{4}$/.test(typed) && year >= MIN_YEAR && year <= MAX_YEAR) {
              moveFocus.current = false
              setView({ year, month: view.month })
            }
          }}
          // Leaving or confirming drops incomplete or out-of-range text, so the field shows the year the grid shows again.
          onBlur={() => setYearDraft(null)}
          onKeyDown={(event) => {
            if (event.key === "Enter") {
              event.preventDefault()
              setYearDraft(null)
            }
          }}
        />
        <button type="button" className="oshi-memories__calendar-nav" aria-label={t(locale, "memories.nextMonthAria")} onClick={() => { moveFocus.current = false; go(view.year, view.month + 1) }}>
          <ChevronRight size={14} aria-hidden="true" />
        </button>
      </div>
      <table className="oshi-memories__calendar-grid" role="grid" aria-labelledby={titleId} onKeyDown={onGridKey}>
        <caption id={titleId} className="sr-only">{`${names.month(view.month)} ${view.year}`}</caption>
        <thead>
          <tr>
            {Array.from({ length: 7 }, (_, index) => (
              <th key={index} scope="col" abbr={new Intl.DateTimeFormat(locale, { weekday: "long", timeZone: "UTC" }).format(new Date(Date.UTC(2023, 0, 1 + index)))}>{names.weekday(index)}</th>
            ))}
          </tr>
        </thead>
        <tbody>
          {weeks.map((week, row) => (
            <tr key={row}>
              {week.map((value, column) => (
                <td key={column} role="gridcell" aria-selected={value !== null && selectedHere && value === monthDay.day}>
                  {value !== null && (
                    <button
                      type="button"
                      data-day={value}
                      tabIndex={value === day ? 0 : -1}
                      className="oshi-memories__calendar-day"
                      aria-pressed={selectedHere && value === monthDay.day}
                      aria-label={new Intl.DateTimeFormat(locale, { dateStyle: "long", timeZone: "UTC" }).format(new Date(Date.UTC(view.year, view.month - 1, value)))}
                      onClick={() => onPick(clampMonthDay({ month: view.month, day: value }))}
                    >
                      {value}
                    </button>
                  )}
                </td>
              ))}
            </tr>
          ))}
        </tbody>
      </table>
      {view.month === 2 && !isLeapYear(view.year) && <p className="oshi-memories__calendar-hint">{t(locale, "memories.leapHint")}</p>}
    </div>,
    document.body,
  )
}

/** The date control of the On-this-day view: previous day, ONE date button (calendar icon + month/day), next day. The button opens the browser's own
 * date selector on touch devices (a native date input laid over it) and a calendar popup on desktop. Both feed the same month/day state; the year in
 * either picker only helps browsing and is never part of the query. */
export function MemoryDateControls({ monthDay, onChange, locale }: { monthDay: MonthDay; onChange: (next: MonthDay) => void; locale: Locale }) {
  const coarse = useCoarsePointer()
  const [open, setOpen] = useState(false)
  const [browsingYear, setBrowsingYear] = useState(() => todayInTokyo().year)
  const triggerRef = useRef<HTMLButtonElement>(null)
  const label = formatMonthDayLabel(monthDay, locale)
  const pickAria = `${t(locale, "memories.pickDateAria")}: ${label}`
  const close = useCallback(() => {
    setOpen(false)
    triggerRef.current?.focus()
  }, [])
  useEffect(() => { if (coarse) setOpen(false) }, [coarse])
  return (
    <>
      <button type="button" className="oshi-videos__sort oshi-videos__memories-step" aria-label={t(locale, "memories.prevDayAria")} onClick={() => onChange(shiftMonthDay(monthDay, -1))}>
        <ChevronLeft size={12} aria-hidden="true" />
      </button>
      <span className="oshi-memories__date">
        {coarse ? (
          <>
            <span className="oshi-videos__sort oshi-memories__date-face" aria-hidden="true">
              <CalendarDays size={12} aria-hidden="true" />
              <span className="oshi-memories__date-text">{label}</span>
            </span>
            <input
              type="date"
              className="oshi-memories__date-native"
              aria-label={pickAria}
              min={`${MIN_YEAR}-01-01`}
              max={`${MAX_YEAR}-12-31`}
              value={toDateInputValue(monthDay, browsingYear)}
              onChange={(event) => {
                const parsed = parseDateInputValue(event.target.value)
                if (!parsed) return
                setBrowsingYear(parsed.year)
                onChange({ month: parsed.month, day: parsed.day })
              }}
            />
          </>
        ) : (
          <>
            <button
              ref={triggerRef}
              type="button"
              className="oshi-videos__sort oshi-memories__date-face oshi-memories__date-button"
              aria-haspopup="dialog"
              aria-expanded={open}
              aria-label={pickAria}
              data-month={monthDay.month}
              data-day={monthDay.day}
              onClick={() => setOpen((value) => !value)}
            >
              <CalendarDays size={12} aria-hidden="true" />
              <span className="oshi-memories__date-text">{label}</span>
            </button>
            {open && (
              <CalendarPopup
                monthDay={monthDay}
                browsingYear={browsingYear}
                locale={locale}
                anchorRef={triggerRef}
                onClose={close}
                onPick={(next) => {
                  setBrowsingYear(calendarYearFor(next, browsingYear))
                  onChange(next)
                  close()
                }}
              />
            )}
          </>
        )}
      </span>
      <button type="button" className="oshi-videos__sort oshi-videos__memories-step" aria-label={t(locale, "memories.nextDayAria")} onClick={() => onChange(shiftMonthDay(monthDay, 1))}>
        <ChevronRight size={12} aria-hidden="true" />
      </button>
    </>
  )
}
