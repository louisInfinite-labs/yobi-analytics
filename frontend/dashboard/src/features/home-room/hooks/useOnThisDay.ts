import { useEffect, useRef, useState } from "react"
import { EMPTY_ON_THIS_DAY, fetchOnThisDay, type OnThisDayResult } from "../data/onThisDay"
import { onThisDayQueryKey, type MonthDay, type OnThisDayFilters } from "../model/onThisDay"

interface OnThisDayState {
  /** The request this state belongs to: a result is only ever shown for ITS OWN key. */
  key: string
  result: OnThisDayResult
  error: Error | null
}

/** The shortest time between the starts of two On-this-day requests, and the pause that ends a run of changes. The first request, and any made after
 * a pause, starts at once. */
export const MIN_REQUEST_INTERVAL_MS = 300
/** During a run of changes closer together than that (a held-down date step) a request waits for a pause, but no longer than this after the previous
 * one. The API's rate limit is small and counts every visitor together, and each of these requests is cancelled by the next change anyway. */
export const RUN_REQUEST_INTERVAL_MS = 1000

/** The On-this-day memories for the current creator + date + filters. `creatorId === undefined` or `enabled === false` fetches nothing.
 * One request per distinct key at most, cancelled when the key changes or the view closes, and no more often than the two intervals above allow (the
 * newest key wins); there is no polling, and a response for an older key can never render (loading is derived: no result for the CURRENT key yet).
 * `currentYear` is Tokyo's current year: when it changes, the same date is asked for again. */
export function useOnThisDay(creatorId: string | undefined, monthDay: MonthDay, filters: OnThisDayFilters, enabled: boolean, currentYear?: number) {
  const key = creatorId ? onThisDayQueryKey(creatorId, monthDay, filters, currentYear) : ""
  const lastStart = useRef(Number.NEGATIVE_INFINITY)
  const lastChange = useRef(Number.NEGATIVE_INFINITY)
  const [state, setState] = useState<OnThisDayState | null>(null)
  const { month, day } = monthDay
  const { topic, contentType, excludeShorts } = filters

  useEffect(() => {
    if (!enabled || !creatorId) return
    const controller = new AbortController()
    const send = () => {
      lastStart.current = performance.now()
      fetchOnThisDay(creatorId, { month, day }, { topic, contentType, excludeShorts }, controller.signal).then(
        (result) => setState({ key, result, error: null }),
        (error: unknown) => {
          if (controller.signal.aborted) return
          setState({ key, result: EMPTY_ON_THIS_DAY, error: error instanceof Error ? error : new Error(String(error)) })
        },
      )
    }
    const now = performance.now()
    const inRun = now - lastChange.current < MIN_REQUEST_INTERVAL_MS
    lastChange.current = now
    const pause = inRun ? Math.min(MIN_REQUEST_INTERVAL_MS, lastStart.current + RUN_REQUEST_INTERVAL_MS - now) : 0
    const wait = Math.max(lastStart.current + MIN_REQUEST_INTERVAL_MS - now, pause)
    const timer = wait > 0 ? window.setTimeout(send, wait) : undefined
    if (timer === undefined) send()
    return () => {
      window.clearTimeout(timer)
      controller.abort()
    }
  }, [enabled, creatorId, month, day, topic, contentType, excludeShorts, key])

  const current = enabled && state?.key === key ? state : null
  return { loading: enabled && Boolean(creatorId) && current === null, error: current?.error ?? null, result: current?.result ?? EMPTY_ON_THIS_DAY }
}
