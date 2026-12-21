import { SITE_NAME, SITE_TAGLINE } from "../../app/seo/pageSeo"

/** Home's page title for assistive technology only: the site's own name as the page's one <h1> (the same words as the static HTML's <h1>), visually
 * hidden. Home shows no visible heading, description, live line or link block above the creator header; the creator being shown keeps its name
 * as a heading one level below. */
export function HomeSiteHeading() {
  return (
    <h1 id="home-site-heading-title" className="sr-only">
      {SITE_NAME} – {SITE_TAGLINE}
    </h1>
  )
}
