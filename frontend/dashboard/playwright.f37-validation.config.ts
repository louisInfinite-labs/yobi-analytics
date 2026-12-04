import { defineConfig } from "@playwright/test"
import { fileURLToPath } from "node:url"
import path from "node:path"
import { OFFLINE_BROWSER_ARGS, offlineDevCommand, offlineServerEnv } from "./e2e/helpers/offline.mjs"
import "./e2e/helpers/offlineNodeGuard.cjs"

const here = path.dirname(fileURLToPath(import.meta.url))
const repoRoot = path.resolve(here, "../..")

// TEST-ONLY (not part of CI). Runs e2e/on-this-day/f37-validation.spec.ts against:
//   1. tests/f37_validation/local_f37_api_server.py -- the REAL api_handler over FAKE AWS (moto) seeded with synthetic data, loopback only; and
//   2. a throwaway Vite dev server of THIS checkout whose API base is forced to that harness (a process env var outranks .env.local).
// Both get their own ports and are never reused. The specs additionally route every browser request through a fail-closed context handler.
const FRONTEND_PORT = 5198
const HARNESS_PORT = 8795
const PYTHON = process.env.F37_HARNESS_PYTHON ?? path.join(repoRoot, ".venv", process.platform === "win32" ? "Scripts/python.exe" : "bin/python")
const HARNESS = path.join(repoRoot, "tests", "f37_validation", "local_f37_api_server.py")

export default defineConfig({
  testDir: "./e2e/on-this-day",
  testMatch: /f37-(validation|ui-baseline).spec.ts$/,
  outputDir: process.env.E2E_OUTPUT_DIR ?? "./test-results/f37-validation",
  workers: 1,
  timeout: 90_000,
  webServer: [
    {
      command: `"${PYTHON}" -I "${HARNESS}" --port ${HARNESS_PORT}`,
      url: `http://127.0.0.1:${HARNESS_PORT}/__harness/report`,
      reuseExistingServer: false,
      timeout: 180_000,
      env: { PYTHONUTF8: "1" },
    },
    {
      command: offlineDevCommand(FRONTEND_PORT),
      url: `http://localhost:${FRONTEND_PORT}`,
      reuseExistingServer: false,
      timeout: 180_000,
      env: offlineServerEnv({ VITE_API_BASE_URL: `http://127.0.0.1:${HARNESS_PORT}`, VITE_ON_THIS_DAY_ENABLED: "true" }),
    },
  ],
  use: {
    baseURL: `http://localhost:${FRONTEND_PORT}`,
    channel: process.env.E2E_BROWSER_CHANNEL === undefined ? "msedge" : process.env.E2E_BROWSER_CHANNEL || undefined,
    launchOptions: { args: OFFLINE_BROWSER_ARGS },
  },
  projects: [
    { name: "desktop", use: { browserName: "chromium", viewport: { width: 1280, height: 800 } } },
    { name: "phone", use: { browserName: "chromium", viewport: { width: 390, height: 844 }, hasTouch: true } },
    // The narrowest phones still in use (iPhone SE 1st gen / small Androids): where longer Japanese and Chinese labels are most likely to break layout.
    { name: "phone-narrow", use: { browserName: "chromium", viewport: { width: 320, height: 640 }, hasTouch: true } },
  ],
})
