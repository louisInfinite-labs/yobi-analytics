import { useEffect, useRef, useState } from "react"
import { EMPTY_ON_THIS_DAY, fetchOnThisDay, type OnThisDayResult } from "../data/onThisDay"
import { onThisDayQueryKey, type MonthDay, type OnThisDayFilters } from "../model/onThisDay"

interface OnThisDayState {
  /** The request this state belongs to: a result is only ever shown for ITS OWN key. */
  key: string
  result: OnThisDayResult
  error: Error | null
}

/** The shortest time between the starts of two On-this-day requests. The API's rate limit is small and counts every visitor together, so a
 * held-down date step must not send one request per key repeat. The first request, and any made after a pause, starts at once. */
export const MIN_REQUEST_INTERVAL_MS = 300

/** The On-this-day memories for the current creator + date + filters. `creatorId === undefined` or `enabled === false` fetches nothing.
 * One request per distinct key at most, cancelled when the key changes or the view closes, and no more often than MIN_REQUEST_INTERVAL_MS (the
 * newest key wins); there is no polling, and a response for an older key can never render (loading is derived: no result for the CURRENT key yet).
 * `currentYear` is Tokyo's current year: when it changes, the same date is asked for again. */
export function useOnThisDay(creatorId: string | undefined, monthDay: MonthDay, filters: OnThisDayFilters, enabled: boolean, currentYear?: number) {
  const key = creatorId ? onThisDayQueryKey(creatorId, monthDay, filters, currentYear) : ""
  const lastStart = useRef(Number.NEGATIVE_INFINITY)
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
    const wait = lastStart.current + MIN_REQUEST_INTERVAL_MS - performance.now()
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
