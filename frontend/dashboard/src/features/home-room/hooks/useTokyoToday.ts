import { useEffect, useState } from "react"
import { msUntilTokyoMidnight, todayInTokyo, type TokyoDate } from "../model/onThisDay"

/** Today's date in Tokyo, kept current while the page stays open: re-read just after each Tokyo midnight, and when the page becomes visible
 * again (background tabs and sleeping devices delay timers). `active === false` sets no timer and no listener. */
export function useTokyoToday(active: boolean): TokyoDate {
  const [today, setToday] = useState<TokyoDate>(() => todayInTokyo())

  useEffect(() => {
    if (!active) return
    let timer: number | undefined
    const sync = () => {
      const next = todayInTokyo()
      setToday((previous) => (previous.year === next.year && previous.month === next.month && previous.day === next.day ? previous : next))
      window.clearTimeout(timer)
      // A second past midnight, so a timer that fires a few milliseconds early still reads the new day.
      timer = window.setTimeout(sync, msUntilTokyoMidnight() + 1000)
    }
    sync()
    document.addEventListener("visibilitychange", sync)
    return () => {
      window.clearTimeout(timer)
      document.removeEventListener("visibilitychange", sync)
    }
  }, [active])

  return today
}
