/** Home's page title: the site's own name is the page's one <h1>, visually hidden. No visible heading, description, live line or link block. */
import { render, screen } from "@testing-library/react"
import { describe, expect, it } from "vitest"
import { HomeSiteHeading } from "./HomeSiteHeading"

describe("HomeSiteHeading", () => {
  it("renders the site's name as the page's one <h1>, the same words as the static HTML's <h1>", () => {
    render(<HomeSiteHeading />)
    const headings = screen.getAllByRole("heading", { level: 1 })
    expect(headings).toHaveLength(1)
    expect(headings[0]).toHaveTextContent("OshiYobi – 推しが呼んでる。")
  })

  it("is visually hidden and renders nothing else: no link, no live line, no description", () => {
    const { container } = render(<HomeSiteHeading />)
    expect(screen.getByRole("heading", { level: 1 })).toHaveClass("sr-only")
    expect(container.children).toHaveLength(1)
    expect(screen.queryAllByRole("link")).toHaveLength(0)
    expect(container.textContent).toBe("OshiYobi – 推しが呼んでる。")
  })
})
