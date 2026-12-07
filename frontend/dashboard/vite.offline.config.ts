import { defineConfig, mergeConfig } from "vite"
import base from "./vite.config"

// Dev server for LOCAL browser tests only (see e2e/helpers/offline.mjs). It reads no .env file (e2e/offline-env holds none), drops every inherited
// VITE_ setting except the two that offlineServerEnv always sets (so a shell value of either is overridden), and refuses to start unless its API
// address is this machine. Builds and ordinary development keep using vite.config.ts.
const KEPT = new Set(["VITE_API_BASE_URL", "VITE_ON_THIS_DAY_ENABLED"])
for (const name of Object.keys(process.env)) if (name.startsWith("VITE_") && !KEPT.has(name)) delete process.env[name]

const apiBaseUrl = process.env.VITE_API_BASE_URL ?? ""
if (!/^http:\/\/(127\.0\.0\.1|localhost)(:\d+)?\/?$/.test(apiBaseUrl)) {
  throw new Error("vite.offline.config.ts refuses to start: VITE_API_BASE_URL must be a loopback address")
}

export default mergeConfig(base, defineConfig({ envDir: "e2e/offline-env" }))
