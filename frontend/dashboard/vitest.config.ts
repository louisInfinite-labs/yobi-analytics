import { createRequire } from "node:module"
import { defineConfig, mergeConfig } from "vitest/config"
import { offlineServerEnv } from "./e2e/helpers/offline.mjs"
import base from "./vite.config"

// Unit tests run offline: no .env file is read (a developer's .env.local holds the deployed API address), no inherited VITE_ setting survives, and the
// Node guard is loaded into this process and, through NODE_OPTIONS, into every test worker. Vitest prefers this file over vite.config.ts.
for (const name of Object.keys(process.env)) if (name.startsWith("VITE_")) delete process.env[name]
// A simulated outside world is preloaded UNDER the guard, so testing the guard (src/test/offlineGuard.test.ts) is harmless even with it switched off.
const load = createRequire(import.meta.url)
process.env.NODE_OPTIONS = `${process.env.NODE_OPTIONS ?? ""} --require "${load.resolve("./e2e/helpers/offlineSimulation.cjs").replaceAll("\\", "/")}"`.trim()
Object.assign(process.env, offlineServerEnv())
load("./e2e/helpers/offlineSimulation.cjs")
load("./e2e/helpers/offlineNodeGuard.cjs")

export default mergeConfig(base, defineConfig({ envDir: "e2e/offline-env" }))
