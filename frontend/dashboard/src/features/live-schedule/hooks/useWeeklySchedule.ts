import { useMemo, useState } from "react"
import { useMinuteClock } from "../../../shared/time/minuteClock"
import { getCreatorById, toLegacyRosterId } from "../../../entities/creator/data/creatorRegistry"
import { useLiveStreams } from "../../../shared/api/hooks/useLiveStreams"
import type { LiveStreamDto } from "../../../shared/api/liveStreams"
import { DAYS_PER_WEEK, SLOT_COUNT, getWeekDays, isSameDay, slotIndexForMs } from "../model/scheduleGrid"
import type { ScheduledStream } from "../model/scheduledStream"
import { filterStreamsByCreators, filterStreamsByOrganization, type ScheduleOrganizationFilter } from "../model/scheduleCreatorFilter"
import { useOvernightHold } from "./useOvernightHold"

const NO_CREATOR_FILTER: ReadonlySet<string> = new Set()

/** A stream this project can't place on the grid (creatorId not in the
 * canonical registry, or neither scheduledStart nor actualStart parses) is
 * dropped rather than guessed -- same "never fabricate" posture the backend
 * normalization already takes. A "live" stream always has actualStart; a
 * genuinely malformed/missing timestamp on either field is the only case
 * this returns null for. */
function toScheduledStream(dto: LiveStreamDto): ScheduledStream | null {
  const creator = getCreatorById(dto.creatorId)
  if (!creator) return null

  const startIso = dto.scheduledStart ?? dto.actualStart
  if (!startIso) return null
  const scheduledStartMs = new Date(startIso).getTime()
  if (Number.isNaN(scheduledStartMs)) return null
  const actualStartMs = dto.actualStart ? new Date(dto.actualStart).getTime() : Number.NaN

  return {
    id: dto.videoId,
    channelId: toLegacyRosterId(creator),
    videoId: dto.videoId,
    title: dto.title,
    description: "",
    status: dto.status,
    scheduledStartMs,
    ...(Number.isNaN(actualStartMs) ? {} : { actualStartMs }),
    ...(dto.thumbnailUrl ? { thumbnailUrl: dto.thumbnailUrl } : {}),
    topics: dto.topic ? [dto.topic] : [],
  }
}

export interface ScheduleDay {
  date: Date
  isToday: boolean
  /** Index = grid row (see scheduleGrid.ts's SLOT_COUNT) -- each entry holds
   * every stream whose start time rounds down into that 30-minute row. */
  slots: ScheduledStream[][]
}

/** The Live Schedule page's own data source (spec: a full week of scheduled
 * streams per creator, not the single current-status model useCreatorStatuses
 * already exposes for Home/Live Status). Sourced from Yobi's own GET
 * /live-streams via the shared useLiveStreams poll -- live + upcoming only,
 * windowed to the backend's own 168-hour/7-day lookahead. The window starts
 * today (or briefly on an overnight stream's start day, see useOvernightHold).
 * While a creator filter is applied it can also be moved a week at a time, which
 * reaches the start week of a stream that has been live for days; there is no
 * other historical data to page into. */
export function useWeeklySchedule(selectedChannelIds: ReadonlySet<string> = NO_CREATOR_FILTER, organization: ScheduleOrganizationFilter = "all") {
  // The one shared minute clock (also used by Home): the same stream reads the same countdown on both pages.
  const now = useMinuteClock()
  const { streams, recentlyEnded, neverStarted, fetchedThisSession } = useLiveStreams()

  // Local calendar parts (not a UTC/ISO string) so a tick that crosses local
  // midnight yields a new `today`, and with it a new displayed window.
  const year = now.getFullYear()
  const month = now.getMonth()
  const dayOfMonth = now.getDate()
  const today = useMemo(() => new Date(year, month, dayOfMonth), [year, month, dayOfMonth])
  // Normally the window starts today. While an overnight stream that went live at most 24 hours ago is unresolved (still live, or dropped
  // from the live list but not yet CONFIRMED ended by the backend) it starts on that stream's local start day instead, as long as the
  // seven days from there still include today.
  const heldStart = useOvernightHold({ streams, recentlyEnded, neverStarted, today, now, fetched: fetchedThisSession !== false })
  const currentStart = heldStart ?? today
  // The week the user moved to with < / >; null = follow the current week. Kept as a date, so neither midnight nor a hold change moves
  // it, and dropped as soon as the creator filter is cleared.
  const [viewedStart, setViewedStart] = useState<Date | null>(null)
  const creatorFiltered = selectedChannelIds.size > 0
  if (!creatorFiltered && viewedStart) setViewedStart(null)
  const weekStart = (creatorFiltered ? viewedStart : null) ?? currentStart
  const shiftWeek = (weeks: -1 | 1) => {
    const next = new Date(weekStart.getFullYear(), weekStart.getMonth(), weekStart.getDate() + weeks * DAYS_PER_WEEK)
    const end = new Date(next.getFullYear(), next.getMonth(), next.getDate() + DAYS_PER_WEEK)
    // A window that contains today IS the current week.
    setViewedStart(next <= today && today < end ? null : next)
  }
  const holdPreviousDay = weekStart.getTime() < today.getTime()

  const rawStreams = useMemo(
    () => streams.map(toScheduledStream).filter((stream): stream is ScheduledStream => stream !== null),
    [streams],
  )

  const weekDays = useMemo(() => getWeekDays(weekStart), [weekStart])

  // The streams that actually land on the displayed grid: the same days, the same local timezone and the same slot rule the grid places by
  // (slotIndexForMs), so a stream outside the displayed range is in neither the grid nor the creator filter's choices.
  const scheduleStreams = useMemo(
    () => rawStreams.filter((stream) => weekDays.some((date) => slotIndexForMs(stream.scheduledStartMs, date) !== null)),
    [rawStreams, weekDays],
  )

  // The creator and organization filters both apply to what is PLACED on the grid (AND-ed, client-side on the already-loaded streams, so
  // changing either never refetches); `scheduleStreams` stays unfiltered by either so the filter's own choices never shrink to the current selection.
  const visibleStreams = useMemo(
    () => filterStreamsByOrganization(filterStreamsByCreators(scheduleStreams, selectedChannelIds), organization),
    [scheduleStreams, selectedChannelIds, organization],
  )

  // What the creator filter offers: the displayed days' streams, streams still live from an earlier day (otherwise a creator whose only
  // stream began weeks ago could not be picked, and so its start week could not be reached), and any loaded stream of a selected creator
  // (so one can always be un-picked, whichever week is shown).
  const filterChoiceStreams = useMemo(
    () => [
      ...scheduleStreams,
      ...rawStreams.filter(
        (stream) => !scheduleStreams.includes(stream) && (selectedChannelIds.has(stream.channelId) || (stream.status === "live" && stream.scheduledStartMs < today.getTime())),
      ),
    ],
    [scheduleStreams, rawStreams, today, selectedChannelIds],
  )

  const days = useMemo<ScheduleDay[]>(() => {
    return weekDays.map((date) => {
      const slots: ScheduledStream[][] = Array.from({ length: SLOT_COUNT }, () => [])
      for (const raw of visibleStreams) {
        const slotIndex = slotIndexForMs(raw.scheduledStartMs, date)
        if (slotIndex === null) continue
        slots[slotIndex].push(raw)
      }
      return { date, isToday: isSameDay(date, today), slots }
    })
  }, [weekDays, visibleStreams, today])

  return { weekStart, days, now, scheduleStreams, filterChoiceStreams, holdPreviousDay, shiftWeek }
}
