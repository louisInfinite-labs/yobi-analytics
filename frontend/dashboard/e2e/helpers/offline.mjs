// Shared offline settings for every LOCAL browser test configuration: the browser, the Vite dev server and the test runner reach only this machine.
import path from "node:path"
import { fileURLToPath } from "node:url"

const NODE_GUARD = path.join(path.dirname(fileURLToPath(import.meta.url)), "offlineNodeGuard.cjs").replaceAll("\\", "/")

/**
 * Chromium launch args: no proxy at all (a proxy would resolve names for the browser and bypass the rule below), and every host except this machine
 * is unresolvable. Put these LAST: Chromium keeps the last --proxy-server and the last --host-resolver-rules. Both proxy switches are needed -- measured:
 * Playwright's headless Chromium still used an earlier --proxy-server when only --no-proxy-server followed it (e2e/guard/offline.spec.ts).
 */
export const OFFLINE_BROWSER_ARGS = [
  "--no-proxy-server",
  "--proxy-server=direct://",
  "--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE localhost, EXCLUDE *.localhost, EXCLUDE 127.0.0.1",
]

/** Environment additions for a Node web server started by Playwright: the Node guard is preloaded into it and its Node children. Feature switches are
 * off unless the test configuration turns them on, whatever the shell holds. */
export function offlineServerEnv(extra = {}) {
  return { VITE_ON_THIS_DAY_ENABLED: "", ...extra, NODE_OPTIONS: `${process.env.NODE_OPTIONS ?? ""} --require "${NODE_GUARD}"`.trim() }
}

/** The dev server that reads no .env file and accepts only a loopback API address (vite.offline.config.ts). */
export const offlineDevCommand = (port) => `npm run dev -- --config vite.offline.config.ts --port ${port} --strictPort`
