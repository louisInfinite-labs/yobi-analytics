/** The embed counts as failed when the browser blocks the YouTube frame (CSP) or the iframe never fires load; the fallback then links to the video on YouTube. */
import { act, render, screen } from "@testing-library/react"
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest"
import { useRef } from "react"
import { EMBED_LOAD_TIMEOUT_MS, useEmbedFailure } from "./useEmbedFailure"
import { EmbedFallback } from "../components/EmbedFallback"
import { resetAllSharedStateForTests } from "../../../shared/state/sharedState"

function Probe({ videoId = "WxKUxTyLppw" }: { videoId?: string }) {
  const ref = useRef<HTMLIFrameElement>(null)
  const failed = useEmbedFailure(ref, videoId)
  return (
    <div>
      <iframe ref={ref} title="player" src={`https://www.youtube.com/embed/${videoId}`} />
      {failed && <EmbedFallback videoId={videoId} />}
    </div>
  )
}

function violation(blockedURI: string, violatedDirective: string) {
  const event = new Event("securitypolicyviolation") as Event & { blockedURI: string; violatedDirective: string }
  event.blockedURI = blockedURI
  event.violatedDirective = violatedDirective
  document.dispatchEvent(event)
}

beforeEach(() => {
  vi.useFakeTimers()
  window.localStorage.clear()
  window.localStorage.setItem("yobi.locale", "en")
  resetAllSharedStateForTests()
})
afterEach(() => vi.useRealTimers())

describe("embed failure fallback", () => {
  it("shows no fallback while the embed loads normally", () => {
    render(<Probe />)
    act(() => { screen.getByTitle("player").dispatchEvent(new Event("load")) })
    act(() => { vi.advanceTimersByTime(EMBED_LOAD_TIMEOUT_MS + 1000) })
    expect(screen.queryByRole("link", { name: "Open on YouTube" })).toBeNull()
  })

  it("a Content-Security-Policy block of the YouTube frame shows the message and an Open on YouTube link", () => {
    render(<Probe />)
    act(() => violation("https://www.youtube.com/embed/WxKUxTyLppw?autoplay=1", "frame-src"))
    const link = screen.getByRole("link", { name: "Open on YouTube" })
    expect(link).toHaveAttribute("href", "https://www.youtube.com/watch?v=WxKUxTyLppw")
    expect(link).toHaveAttribute("target", "_blank")
    expect(link.getAttribute("rel")).toContain("noopener")
    expect(screen.getByRole("status")).toHaveTextContent("This video can't be shown here.")
  })

  it("an iframe that never fires load shows the fallback after the timeout, and a late load removes it", () => {
    render(<Probe />)
    act(() => { vi.advanceTimersByTime(EMBED_LOAD_TIMEOUT_MS - 1) })
    expect(screen.queryByRole("link", { name: "Open on YouTube" })).toBeNull()
    act(() => { vi.advanceTimersByTime(2) })
    expect(screen.getByRole("link", { name: "Open on YouTube" })).toBeInTheDocument()
    act(() => { screen.getByTitle("player").dispatchEvent(new Event("load")) })
    expect(screen.queryByRole("link", { name: "Open on YouTube" })).toBeNull()
  })

  it("a policy violation for another host or directive is ignored", () => {
    render(<Probe />)
    act(() => violation("https://example.com/x.js", "script-src"))
    act(() => violation("https://www.youtube.com/iframe_api", "script-src"))
    expect(screen.queryByRole("link", { name: "Open on YouTube" })).toBeNull()
  })

  it.each([["zh-TW", "在 YouTube 開啟"], ["ja", "YouTube で開く"]] as const)("%s link text", (locale, text) => {
    window.localStorage.setItem("yobi.locale", locale)
    resetAllSharedStateForTests()
    render(<Probe />)
    act(() => violation("https://www.youtube.com/embed/x", "frame-src"))
    expect(screen.getByRole("link", { name: text })).toBeInTheDocument()
  })
})
