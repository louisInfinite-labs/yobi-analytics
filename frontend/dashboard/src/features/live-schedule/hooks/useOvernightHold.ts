import { useEffect, useMemo } from "react"
import { getCreatorById } from "../../../entities/creator/data/creatorRegistry"
import type { LiveStreamDto, NeverStartedStreamDto, RecentlyEndedStreamDto } from "../../../shared/api/liveStreams"
import { createSharedState, useSharedState } from "../../../shared/state/sharedState"
import { DAYS_PER_WEEK } from "../model/scheduleGrid"

/** An overnight stream the Schedule is still waiting on: seen live after the viewer's local midnight had already passed its start. `startMs` is
 * the stream's own start instant (the same instant the grid places it by), so its ORIGINAL local start date is always derived from the
 * viewer's current IANA timezone -- never stored as a date string in some other zone, never JST. */
interface PendingOvernightStream {
  creatorId: string
  startMs: number
  /** When the stream actually went live; the 24-hour hold limit counts from here. Entries stored without it count from `startMs`. */
  liveSinceMs?: number
  /** True once the stream was seen live in a response fetched in THIS page session. Entries stored before this existed, or stamped from the previous session's cached
   * response, lack it: they hold the date only while a fresh response shows the stream live (which then verifies them), and are otherwise dropped. */
  verified?: true
}

type PendingOvernight = Record<string, PendingOvernightStream>

const STORAGE_KEY = "yobi.schedule.overnightPending"
const NONE: PendingOvernight = {}
/** The longest a stream may hold the Schedule on its start day, counted from when it went live. After that the window returns to today,
 * even though the stream is still live: a stream running for days must not pin the Schedule to an old week. */
const MAX_HOLD_MS = 24 * 3_600_000

function readPending(): PendingOvernight {
  try {
    const raw = window.localStorage.getItem(STORAGE_KEY)
    if (!raw) return NONE
    const parsed = JSON.parse(raw) as Record<string, Partial<PendingOvernightStream>>
    const valid = Object.entries(parsed).filter(
      (entry): entry is [string, PendingOvernightStream] => typeof entry[1]?.creatorId === "string" && Number.isFinite(entry[1]?.startMs),
    )
    return Object.fromEntries(valid)
  } catch {
    return NONE
  }
}

/** Persisted so a reload (or a closed tab) keeps the held date: a stream that drops out of /live-streams for a moment is no longer in the response,
 * and until the backend CONFIRMS it ended there is nothing else that remembers it. */
const pendingStore = createSharedState<PendingOvernight>(STORAGE_KEY, readPending, (value) => JSON.stringify(value))

/** The instant the grid places `dto` at (scheduledStart, else actualStart -- the rule useWeeklySchedule uses), or null when it can't be placed. */
function placementMs(dto: LiveStreamDto): number | null {
  const startIso = dto.scheduledStart ?? dto.actualStart
  const ms = startIso ? new Date(startIso).getTime() : Number.NaN
  return Number.isNaN(ms) ? null : ms
}

/** When `dto` went live (actualStart), else the instant it is placed at. */
function liveSince(dto: LiveStreamDto, startMs: number): number {
  const ms = dto.actualStart ? new Date(dto.actualStart).getTime() : Number.NaN
  return Number.isNaN(ms) ? startMs : ms
}

/** Only a MEMBER creator's channel can hold the Schedule date. A group or staff channel (hololive FLOW GLOW, vspo_official, ...) can stay live for
 * days -- a 24/7 station or a long-running event -- so it must never pin the window to its start day. Its streams are still shown, by the normal rule. */
const holdsDate = (creatorId: string) => getCreatorById(creatorId)?.channelType === "member"

/** The viewer's local midnight of the day `ms` falls on. */
function localDayStart(ms: number): Date {
  const at = new Date(ms)
  return new Date(at.getFullYear(), at.getMonth(), at.getDate())
}

/** The local day the Schedule window must START on while an overnight stream is unresolved, or null when nothing is held.
 *
 * Normally the window starts today. A stream that is live after the viewer's local midnight has passed its start (it began on an earlier local day) is
 * "overnight" and is tracked from then on. The returned day is the ORIGINAL local start date of the earliest unresolved one that went live at most 24 hours ago;
 * it moves forward as streams resolve or pass that limit, finally to today.
 *
 * Responsibilities, kept separate: this hook depends ONLY on observed live/end state. A stream is resolved when the backend lists it in `recentlyEnded`
 * -- its 5-minute lifecycle verified the end against YouTube -- and never because of anything archive-related (the archive lookup is the backend's
 * other, independent job; its success, failure or delay cannot move the Schedule). It is also resolved when a fresh response lists it as not live with no
 * actualStart: the backend's own statement that the waiting room never started. Dropping out of /live-streams is NOT an end: the list can lose a
 * stream for a poll, so a dropped stream stays held until the backend confirms it ended -- or, for a stream that never started and so can never end, lists it in
 * `neverStarted` (explicit YouTube evidence from the lifecycle over several separate checks; an abandoned waiting room Holodex dropped before it was ever seen
 * unstarted). A stream that is merely missing from both lists keeps holding exactly as before.
 *
 * When the backend sends no `recentlyEnded` (undefined: an older deployment, or the field could not be read) there is no end signal to wait for, so
 * nothing is held at all -- the Schedule simply starts today, as it did before this existed -- rather than waiting on a signal that cannot arrive. */
export function useOvernightHold({
  streams,
  recentlyEnded,
  neverStarted,
  today,
  now,
  fetched = true,
}: {
  streams: LiveStreamDto[]
  recentlyEnded: RecentlyEndedStreamDto[] | undefined
  /** The backend's confirmed-never-started list from the latest response (absent = nothing to release). Only honoured from a FRESH response. */
  neverStarted?: NeverStartedStreamDto[] | undefined
  today: Date
  now: Date
  /** Whether `streams` come from a /live-streams request made in this page session. liveStreamsStore starts every page load from the PREVIOUS session's cached
   * response, so until the first fetch lands `streams` can list streams that ended days ago as live: they may be shown, but are no evidence of anything. */
  fetched?: boolean
}): Date | null {
  const [pending, setPending] = useSharedState(pendingStore)
  const supported = recentlyEnded !== undefined
  const todayMs = today.getTime()
  const nowMs = now.getTime()

  // Live right now with a start before the viewer's local today. Derived during render (not in an effect) so the hold is already in force in the
  // very render that crosses midnight and the window never flickers to the new day and back.
  const liveOvernight = useMemo(
    () =>
      streams.flatMap((dto) => {
        const startMs = placementMs(dto)
        if (dto.status !== "live" || !holdsDate(dto.creatorId) || startMs === null || startMs >= todayMs) return []
        const liveSinceMs = liveSince(dto, startMs)
        return nowMs - liveSinceMs <= MAX_HOLD_MS ? [{ videoId: dto.videoId, creatorId: dto.creatorId, startMs, liveSinceMs }] : []
      }),
    [streams, todayMs, nowMs],
  )

  // Ended per the backend -- unless the stream is live right now (a stale record must never override what is live). Also resolved: a stream a FRESH response now lists as
  // not live and with no start of its own. The backend only serves a stream it once listed live as "upcoming" after YouTube explicitly showed its waiting room as not
  // started in several separate checks, so there is nothing overnight to wait for -- without this, a browser that remembered it from an earlier "live" listing would stay
  // pinned to its date until the 24 h memory ran out. A listing that carries an actualStart never counts (a stream that began is only ever resolved by its end), and if the
  // stream really starts later it is live again and holds its date exactly as before.
  const resolvedIds = useMemo(() => {
    const liveIds = new Set(streams.map((dto) => dto.videoId))
    const resolved = new Set((recentlyEnded ?? []).map((ended) => ended.videoId).filter((videoId) => !liveIds.has(videoId)))
    if (fetched) for (const dto of streams) if (dto.status !== "live" && !dto.actualStart) resolved.add(dto.videoId)
    // The backend has confirmed this stream NEVER STARTED (it is no longer listed, so nothing else could ever resolve it). Honoured only from a fresh response, and never
    // for a stream the response lists live WITH a start of its own (Holodex's start evidence wins); if it really starts later it is live again and holds its date as before.
    if (fetched) {
      const runningIds = new Set(streams.filter((dto) => dto.status === "live" && dto.actualStart).map((dto) => dto.videoId))
      for (const entry of neverStarted ?? []) if (!runningIds.has(entry.videoId)) resolved.add(entry.videoId)
    }
    return resolved
  }, [streams, recentlyEnded, neverStarted, fetched])

  // The remembered streams that still hold the date: not confirmed ended, a member channel, live for at most 24 h -- and VERIFIED, i.e. seen live in a
  // response fetched in this page session (or live in the current fresh one, which verifies it below). A stream listed live only by the previous session's
  // cache proves nothing about now: remembering it would pin the window to the start day of a stream that ended long ago.
  const remembered = useMemo(() => {
    const liveIds = new Set(liveOvernight.map((entry) => entry.videoId))
    return Object.entries(pending).filter(
      ([videoId, entry]) => !resolvedIds.has(videoId) && holdsDate(entry.creatorId) && nowMs - (entry.liveSinceMs ?? entry.startMs) <= MAX_HOLD_MS && (entry.verified === true || (fetched && liveIds.has(videoId))),
    )
  }, [pending, liveOvernight, resolvedIds, nowMs, fetched])

  // Remember every stream seen live overnight (and its start) in a FRESH response; forget what the backend has confirmed ended, what went live more than 24 h ago, and
  // what was never verified. Nothing is written from the cached first render of a page load.
  useEffect(() => {
    if (!supported || !fetched) return
    const next: PendingOvernight = Object.fromEntries(remembered)
    for (const entry of liveOvernight) {
      next[entry.videoId] = { creatorId: entry.creatorId, startMs: entry.startMs, liveSinceMs: entry.liveSinceMs, verified: true }
    }
    const same = Object.keys(next).length === Object.keys(pending).length && Object.entries(next).every(([videoId, entry]) => pending[videoId]?.startMs === entry.startMs && pending[videoId]?.liveSinceMs === entry.liveSinceMs && pending[videoId]?.verified === entry.verified)
    if (!same) setPending(next)
  }, [supported, fetched, remembered, pending, liveOvernight, setPending])

  const earliestStartMs = useMemo(() => {
    if (!supported) return null
    // The held window must still contain today: a stream that went live long after its scheduled day could otherwise move today off the grid.
    const at = new Date(todayMs)
    const oldestMs = new Date(at.getFullYear(), at.getMonth(), at.getDate() - (DAYS_PER_WEEK - 1)).getTime()
    const starts = [...liveOvernight.map((entry) => entry.startMs), ...remembered.map(([, entry]) => entry.startMs)].filter((ms) => ms >= oldestMs && ms < todayMs)
    return starts.length > 0 ? Math.min(...starts) : null
  }, [supported, liveOvernight, remembered, todayMs])

  return useMemo(() => (earliestStartMs === null ? null : localDayStart(earliestStartMs)), [earliestStartMs])
}