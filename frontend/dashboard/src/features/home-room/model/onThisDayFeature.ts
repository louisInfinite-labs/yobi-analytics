/** F37 "On this day" ships hidden: only a build made with `VITE_ON_THIS_DAY_ENABLED=true` shows it. Unset (every ordinary build, Production included),
 * or any other value, means the Home has no button, no date controls and sends no On-this-day request. */
export function isOnThisDayEnabled(): boolean {
  return import.meta.env.VITE_ON_THIS_DAY_ENABLED === "true"
}
