import { render } from "@testing-library/react"
import { describe, expect, it } from "vitest"
import { OnThisDayContent } from "./OnThisDayView"
import type { OnThisDayResult } from "../data/onThisDay"
import type { Locale } from "../../../shared/i18n/translations"

// F37: the note about livestreams that cannot be dated must agree in number in English (1 livestream / N livestreams), and the Traditional Chinese
// and Japanese wording (no plural form) must be exactly what it was.
const resultWith = (undatedLivestreams: number): OnThisDayResult => ({
  years: [],
  total: 0,
  truncated: false,
  coverage: { catalogStart: "2019-07-18", undatedLivestreams },
  unavailable: false,
})

function noteText(locale: Locale, undated: number): string {
  const { container } = render(
    <OnThisDayContent loading={false} error={null} result={resultWith(undated)} locale={locale} topicLabels={new Map()} renderCard={() => null} />,
  )
  return container.textContent ?? ""
}

describe("On this day: undated livestream note wording", () => {
  it("English uses the singular for exactly one and the plural otherwise", () => {
    expect(noteText("en", 1)).toContain("1 livestream has no recorded start date yet and cannot appear here")
    expect(noteText("en", 1)).not.toContain("1 livestreams")
    expect(noteText("en", 2)).toContain("2 livestreams have no recorded start date yet and cannot appear here")
    expect(noteText("en", 12)).toContain("12 livestreams have no recorded start date yet and cannot appear here")
  })

  it("shows no undated note at all for zero", () => {
    expect(noteText("en", 0)).not.toContain("livestream")
    expect(noteText("ja", 0)).not.toContain("配信開始日")
    expect(noteText("zh-TW", 0)).not.toContain("開播日期")
  })

  it("Traditional Chinese and Japanese keep their existing wording for one and for many", () => {
    for (const count of [1, 2, 12]) {
      expect(noteText("zh-TW", count)).toContain(`另有 ${count} 場直播尚無開播日期紀錄,無法顯示於此`)
      expect(noteText("ja", count)).toContain(`配信開始日が未記録の配信が${count}件あり、ここには表示できません`)
    }
  })
})
