import { useEffect, useState, type RefObject } from "react"

/** How long an embed may take to fire its load event before the page offers the YouTube link instead. */
export const EMBED_LOAD_TIMEOUT_MS = 15000

/** Whether the embed iframe has failed to show: the browser reported a Content-Security-Policy block of a YouTube frame, or the iframe has not fired `load` within the timeout. A late `load` clears the failure. */
export function useEmbedFailure(iframeRef: RefObject<HTMLIFrameElement | null>, videoId: string): boolean {
  const [failed, setFailed] = useState(false)
  useEffect(() => {
    setFailed(false)
    const iframe = iframeRef.current
    if (!iframe) return undefined
    const onLoad = () => setFailed(false)
    const onViolation = (event: SecurityPolicyViolationEvent) => {
      if (/youtube(-nocookie)?\.com/.test(event.blockedURI) && /^(frame-src|child-src|default-src)/.test(event.violatedDirective)) setFailed(true)
    }
    const timer = window.setTimeout(() => setFailed(true), EMBED_LOAD_TIMEOUT_MS)
    const onLoadOnce = () => {
      window.clearTimeout(timer)
      onLoad()
    }
    iframe.addEventListener("load", onLoadOnce)
    document.addEventListener("securitypolicyviolation", onViolation)
    return () => {
      window.clearTimeout(timer)
      iframe.removeEventListener("load", onLoadOnce)
      document.removeEventListener("securitypolicyviolation", onViolation)
    }
  }, [iframeRef, videoId])
  return failed
}
