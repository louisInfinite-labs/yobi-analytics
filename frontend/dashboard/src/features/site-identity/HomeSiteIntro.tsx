import type { MouseEvent } from "react"
import { goToPage, pageHref, type Page } from "../../app/navigation/useCurrentPage"
import "./styles/homeSiteIntro.css"

/** A plain primary-button click with no modifier: navigate in place. Anything else is the browser's own link behaviour. */
function isPlainPrimaryClick(event: MouseEvent<HTMLAnchorElement>): boolean {
  return !event.defaultPrevented && event.button === 0 && !event.metaKey && !event.ctrlKey && !event.shiftKey && !event.altKey
}

/** A real link to one of the app's pages that navigates in place on a plain click (same behaviour as the main navigation). */
export function PageLink({ page, children }: { page: Exclude<Page, "home" | "dashboard">; children: string }) {
  return (
    <a
      className="home-site-intro__link"
      href={pageHref(page)}
      onClick={(event) => {
        if (!isPlainPrimaryClick(event)) return
        event.preventDefault()
        goToPage(page)
      }}
    >
      {children}
    </a>
  )
}
