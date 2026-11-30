import type { Locale } from "../../shared/i18n/translations"

/** The text of Home's page heading (HomeSiteHeading): the live line and the page links, in the app's three languages. Kept beside the
 * component rather than in the shared translation table. UI names match the labels the app itself shows in each language. */
export interface SiteIntroCopy {
  scheduleLink: string
  settingsLink: string
  aboutLink: string
  /** Home's live line (HomeSiteHeading), from the /live-streams data the page already has: before that data has answered (or when it failed). */
  liveUnknown: string
  /** The data answered and nobody is live. */
  liveNone: string
  liveNow: (count: number, names: string) => string
  moreNames: (count: number) => string
  nameSeparator: string
  upcoming: (count: number) => string
}

export const SITE_INTRO_COPY: Record<Locale, SiteIntroCopy> = {
  "zh-TW": {
    scheduleLink: "直播時間表",
    settingsLink: "設定",
    aboutLink: "進一步了解 OshiYobi",
    liveUnknown: "直播中：—",
    liveNone: "目前沒有創作者在直播。",
    liveNow: (count, names) => `直播中（${count}）：${names}`,
    moreNames: (count) => `等另外 ${count} 位`,
    nameSeparator: "、",
    upcoming: (count) => `24 小時內開播：${count} 位`,
  },
  en: {
    scheduleLink: "Live Schedule",
    settingsLink: "Settings",
    aboutLink: "More about OshiYobi",
    liveUnknown: "Live now: —",
    liveNone: "No creator is live right now.",
    liveNow: (count, names) => `Live now (${count}): ${names}`,
    moreNames: (count) => `and ${count} more`,
    nameSeparator: ", ",
    upcoming: (count) => `Starting within 24 hours: ${count}`,
  },
  ja: {
    scheduleLink: "配信スケジュール",
    settingsLink: "設定",
    aboutLink: "OshiYobi についてもっと見る",
    liveUnknown: "配信中：—",
    liveNone: "現在配信中のクリエイターはいません。",
    liveNow: (count, names) => `配信中（${count}）：${names}`,
    moreNames: (count) => `ほか${count}人`,
    nameSeparator: "、",
    upcoming: (count) => `24時間以内に配信予定：${count}人`,
  },
}
