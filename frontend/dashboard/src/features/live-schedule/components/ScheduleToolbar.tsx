import { ChevronLeft, ChevronRight } from "lucide-react"
import { ScheduleCreatorFilter } from "./ScheduleCreatorFilter"
import type { CreatorFilterOption, ScheduleOrganizationFilter } from "../model/scheduleCreatorFilter"
import { t, type Locale } from "../../../shared/i18n/translations"

interface ScheduleToolbarProps {
  locale: Locale
  weekStart: Date
  /** Moves the window by one week; absent = no arrows (no creator filter applied). */
  onShiftWeek?: (weeks: -1 | 1) => void
  /** Creators the filter can pick (those with a stream in the schedule, favorites first). */
  creatorOptions: CreatorFilterOption[]
  /** The selected creators' channel ids; empty = no filter. */
  selectedCreators: string[]
  onSelectedCreatorsChange: (channelIds: string[]) => void
  organization: ScheduleOrganizationFilter
  onOrganizationChange: (organization: ScheduleOrganizationFilter) => void
}

function formatWeekRange(weekStart: Date, locale: Locale): string {
  const weekEnd = new Date(weekStart)
  weekEnd.setDate(weekEnd.getDate() + 6)
  const formatter = new Intl.DateTimeFormat(locale, { month: "short", day: "numeric" })
  return `${formatter.format(weekStart)} - ${formatter.format(weekEnd)}`
}

/** No manual timezone control -- the whole page is placed by the viewer's own browser/device timezone (see scheduleGrid.ts's use of
 * local Date getters), never a fixed JST toggle. The week range gets previous/next arrows only while a creator filter is applied; without
 * one it is a plain label.
 *
 * The creator filter opens a right-side drawer (ScheduleCreatorFilter): a searchable multi-select grouped and ordered like Live Status. Nothing
 * selected = every creator's streams; otherwise exactly the selected creators' streams (see scheduleCreatorFilter.ts). */
export function ScheduleToolbar({
  locale,
  weekStart,
  onShiftWeek,
  creatorOptions,
  selectedCreators,
  onSelectedCreatorsChange,
  organization,
  onOrganizationChange,
}: ScheduleToolbarProps) {
  return (
    <div className="schedule-toolbar">
      <div className="week-selector schedule-control">
        {onShiftWeek && (
          <button type="button" className="week-selector__arrow" onClick={() => onShiftWeek(-1)} aria-label={t(locale, "liveSchedule.prevWeekAria")}>
            <ChevronLeft size={20} aria-hidden="true" />
          </button>
        )}
        <span className="week-selector__label" aria-live="polite">{formatWeekRange(weekStart, locale)}</span>
        {onShiftWeek && (
          <button type="button" className="week-selector__arrow" onClick={() => onShiftWeek(1)} aria-label={t(locale, "liveSchedule.nextWeekAria")}>
            <ChevronRight size={20} aria-hidden="true" />
          </button>
        )}
      </div>

      <ScheduleCreatorFilter
        locale={locale}
        creatorOptions={creatorOptions}
        selectedCreators={selectedCreators}
        onSelectedCreatorsChange={onSelectedCreatorsChange}
        organization={organization}
        onOrganizationChange={onOrganizationChange}
      />
    </div>
  )
}
