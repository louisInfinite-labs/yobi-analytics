import http from "node:http"
import { describe, expect, it } from "vitest"

// Unit tests run offline (vitest.config.ts): no developer .env file, and nothing outside this machine is reachable. The probe name is `.invalid`.
describe("offline unit tests", () => {
  it("refuses a request to an outside host below fetch, and through the setup file's fetch guard", async () => {
    const socketFailure = await new Promise<string>((resolve) => {
      http.get("http://offline-guard-test.invalid/", () => resolve("REACHED")).on("error", (error) => resolve(error.message))
    })
    expect(socketFailure).toContain("offline guard")
    await expect(fetch("https://offline-guard-test.invalid/")).rejects.toThrow(/blocked/)
  })

  it("sees no API address from a developer's environment files", () => {
    expect(import.meta.env.VITE_API_BASE_URL).toBeUndefined()
  })
})
