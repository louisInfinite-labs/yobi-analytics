import { useLocale } from "../../../shared/i18n/hooks/useLocale"
import { t } from "../../../shared/i18n/translations"

/** Shown over the player box when the YouTube embed cannot be shown: says so and links to the video on YouTube. */
export function EmbedFallback({ videoId }: { videoId: string }) {
  const [locale] = useLocale()
  return (
    <div className="oshi-player-fallback" role="status">
      <p className="oshi-player-fallback__message">{t(locale, "player.embedUnavailable")}</p>
      <a
        className="oshi-player-fallback__link"
        href={`https://www.youtube.com/watch?v=${encodeURIComponent(videoId)}`}
        target="_blank"
        rel="noopener noreferrer"
      >
        {t(locale, "player.openOnYouTube")}
      </a>
    </div>
  )
}
