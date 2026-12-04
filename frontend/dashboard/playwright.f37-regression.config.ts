import { defineConfig } from "@playwright/test"
import { fileURLToPath } from "node:url"
import path from "node:path"
import { ANALYTICS_LAUNCH_ARGS } from "./e2e/helpers/automationGuard.mjs"
import { OFFLINE_BROWSER_ARGS, offlineDevCommand, offlineServerEnv } from "./e2e/helpers/offline.mjs"
import "./e2e/helpers/offlineNodeGuard.cjs"

// TEST-ONLY (not part of CI): the repository's EXISTING interaction-regression specs (e2e/*.spec.ts) against this checkout, isolated:
//  - own ports (never reusing another checkout's dev server or API fixture) and reuseExistingServer:false;
//  - the unchanged scripts/local_api_server.py (local JSON backend, no S3-backed routes) with fake AWS env;
//  - the system Edge (no browser download) and a browser-wide DNS block: every host except localhost/127.0.0.1 is unresolvable, so nothing can leave
//    the machine even if the app tried (Firebase SDK, GA, fonts). Production smoke specs, the guard suite and the On-this-day specs are excluded.
const here = path.dirname(fileURLToPath(import.meta.url))
const repoRoot = path.resolve(here, "../..")
const python = path.join(repoRoot, ".venv", process.platform === "win32" ? "Scripts/python.exe" : "bin/python")
const localApi = path.join(repoRoot, "scripts", "local_api_server.py")
const API_PORT = 8796
const FRONTEND_PORT = 5197

export default defineConfig({
  testDir: "./e2e",
  testIgnore: ["**/smoke/**", "**/guard/**", "**/on-this-day/**"],
  outputDir: process.env.E2E_OUTPUT_DIR ?? "./test-results/f37-regression",
  workers: 2,
  webServer: [
    {
      command: `"${python}" "${localApi}" --port ${API_PORT} --seed-fixture`,
      url: `http://127.0.0.1:${API_PORT}/dashboard/chart-catalog`,
      reuseExistingServer: false,
      timeout: 120_000,
      env: { PYTHONUTF8: "1", AWS_ACCESS_KEY_ID: "testing", AWS_SECRET_ACCESS_KEY: "testing", AWS_DEFAULT_REGION: "ap-northeast-1", AWS_EC2_METADATA_DISABLED: "true" },
    },
    {
      command: offlineDevCommand(FRONTEND_PORT),
      url: `http://localhost:${FRONTEND_PORT}`,
      reuseExistingServer: false,
      timeout: 180_000,
      env: offlineServerEnv({ VITE_API_BASE_URL: `http://127.0.0.1:${API_PORT}` }),
    },
  ],
  use: {
    baseURL: `http://localhost:${FRONTEND_PORT}`,
    channel: process.env.E2E_BROWSER_CHANNEL === undefined ? "msedge" : process.env.E2E_BROWSER_CHANNEL || undefined,
    launchOptions: { args: [...ANALYTICS_LAUNCH_ARGS, ...OFFLINE_BROWSER_ARGS] },
  },
  projects: [{ name: "chromium", use: { browserName: "chromium" } }],
})
