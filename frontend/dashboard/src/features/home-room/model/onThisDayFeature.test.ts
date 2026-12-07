import { afterEach, describe, expect, it, vi } from "vitest"
import { isOnThisDayEnabled } from "./onThisDayFeature"

afterEach(() => vi.unstubAllEnvs())

describe("isOnThisDayEnabled", () => {
  it("is off when the build sets nothing", () => {
    vi.stubEnv("VITE_ON_THIS_DAY_ENABLED", undefined as unknown as string)
    expect(isOnThisDayEnabled()).toBe(false)
  })

  it.each(["", "false", "0", "1", "yes", "True", "TRUE", " true"])("stays off for %j", (value) => {
    vi.stubEnv("VITE_ON_THIS_DAY_ENABLED", value)
    expect(isOnThisDayEnabled()).toBe(false)
  })

  it("is on only for the exact value true", () => {
    vi.stubEnv("VITE_ON_THIS_DAY_ENABLED", "true")
    expect(isOnThisDayEnabled()).toBe(true)
  })
})
