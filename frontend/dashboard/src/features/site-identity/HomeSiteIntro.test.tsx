import { render, screen } from "@testing-library/react"
import userEvent from "@testing-library/user-event"
import { beforeEach, describe, expect, it } from "vitest"
import { PageLink } from "./HomeSiteIntro"

beforeEach(() => {
  window.history.pushState({}, "", "/")
  window.sessionStorage.clear()
})

describe("PageLink (the links under Home's heading)", () => {
  it.each([["schedule", "/schedule"], ["settings", "/setting"], ["about", "/about"]] as const)("%s is a crawlable link to %s", (page, href) => {
    render(<PageLink page={page}>go</PageLink>)
    expect(screen.getByRole("link", { name: "go" })).toHaveAttribute("href", href)
  })

  it("a plain click navigates in place; a modified click is left to the browser", async () => {
    const user = userEvent.setup()
    render(<PageLink page="schedule">Live Schedule</PageLink>)
    const link = screen.getByRole("link", { name: "Live Schedule" })
    const modified = new MouseEvent("click", { bubbles: true, cancelable: true, ctrlKey: true })
    link.dispatchEvent(modified)
    expect(modified.defaultPrevented).toBe(false)
    expect(window.location.pathname).toBe("/")
    await user.click(link)
    expect(window.location.pathname).toBe("/schedule")
  })
})
