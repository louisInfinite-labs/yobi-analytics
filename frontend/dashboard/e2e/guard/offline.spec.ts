import { chromium, expect, test } from "@playwright/test"
import { execFile } from "node:child_process"
import http from "node:http"
import net from "node:net"
import { fileURLToPath } from "node:url"
import path from "node:path"
import { promisify } from "node:util"
import { readdirSync, readFileSync } from "node:fs"
import { ANALYTICS_LAUNCH_ARGS } from "../helpers/automationGuard.mjs"
import { OFFLINE_BROWSER_ARGS, offlineServerEnv } from "../helpers/offline.mjs"

// The offline isolation of local browser tests. A "witness" is a local server standing in for a proxy: it records what reaches it. Nothing real can happen
// even with the isolation switched off: the Node probe runs on a simulated outside world (offlineSimulation.cjs), the probed browser is first pointed entirely
// at the witness (the offline arguments, which come after, override that), outside names are `.invalid` and outside addresses are TEST-NET.

const OUTSIDE_NAME = "offline-guard-test.invalid"
const OUTSIDE_IP = "192.0.2.1"
const helpers = path.join(path.dirname(fileURLToPath(import.meta.url)), "..", "helpers")
const simulation = path.join(helpers, "offlineSimulation.cjs").replaceAll("\\", "/")
const guard = path.join(helpers, "offlineNodeGuard.cjs")

async function startWitness() {
  const received: string[] = []
  const server = net.createServer((socket) => {
    socket.on("data", (data) => {
      received.push(data.toString("latin1").split("\r\n")[0])
      socket.end("HTTP/1.1 502 witness\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
    })
    socket.on("error", () => {})
  })
  await new Promise<void>((resolve) => server.listen(0, "127.0.0.1", resolve))
  const port = (server.address() as net.AddressInfo).port
  return { received, port, close: () => new Promise((resolve) => server.close(resolve)) }
}

const probes = (witnessPort: number) => `
const net = require("node:net"), dns = require("node:dns"), http = require("node:http"), dgram = require("node:dgram")
const outcome = {}
const settle = (name, work) => work.then(() => (outcome[name] = "REACHED"), (e) => (outcome[name] = String(e?.cause?.message ?? e?.message ?? e)))
const socketError = (socket) => new Promise((resolve, reject) => { socket.on("connect", resolve); socket.on("error", reject); socket.setTimeout(3000, () => reject(new Error("timeout"))) })
;(async () => {
  await settle("tcp", socketError(net.connect(443, "${OUTSIDE_IP}")))
  await settle("tcp options", socketError(net.createConnection({ host: "${OUTSIDE_IP}", port: 443 })))
  await settle("lookup", dns.promises.lookup("${OUTSIDE_NAME}"))
  await settle("resolve", dns.promises.resolve4("${OUTSIDE_NAME}"))
  await settle("fetch", fetch("https://${OUTSIDE_NAME}/"))
  await settle("proxy request", new Promise((resolve, reject) => http.get({ host: "127.0.0.1", port: ${witnessPort}, path: "http://${OUTSIDE_NAME}/" }, resolve).on("error", reject)))
  await settle("udp", new Promise((resolve, reject) => dgram.createSocket("udp4").send("x", 53, "${OUTSIDE_IP}", (e) => (e ? reject(e) : resolve()))))
  const server = http.createServer((q, s) => s.end("ok")).listen(0, "127.0.0.1", async () => {
    outcome.loopback = await (await fetch("http://127.0.0.1:" + server.address().port + "/")).text()
    outcome.localhost = await (await fetch("http://localhost:" + server.address().port + "/")).text().catch((e) => "localhost: " + e.message)
    outcome.loopbackSpellings = []
    for (const host of ["::1", "0:0:0:0:0:0:0:1", "0000:0000:0000:0000:0000:0000:0000:0000", "::ffff:127.0.0.1", "127.0.0.2"]) {
      await dns.promises.lookup(host).catch((e) => outcome.loopbackSpellings.push(host + " " + e.message))
    }
    await settle("look-alike", dns.promises.lookup("127.0.0.1.${OUTSIDE_NAME}"))
    outcome.proxyVariables = Object.keys(process.env).filter((n) => /_proxy$/i.test(n) && n.toUpperCase() !== "NO_PROXY")
    console.log(JSON.stringify(outcome)); process.exit(0)
  })
})()
`

test("the Node guard refuses every route out, ignores proxy settings and keeps this machine reachable", async () => {
  const witness = await startWitness()
  const proxy = `http://127.0.0.1:${witness.port}`
  const guarded = offlineServerEnv().NODE_OPTIONS
  const env = { ...process.env, NODE_OPTIONS: `--require "${simulation}" ${guarded}`, HTTP_PROXY: proxy, HTTPS_PROXY: proxy, NODE_USE_ENV_PROXY: "1", OFFLINE_GUARD_LOG: "" }
  const { stdout } = await promisify(execFile)(process.execPath, ["-e", probes(witness.port)], { env, timeout: 60_000 })
  const outcome = JSON.parse(stdout.trim().split("\n").at(-1)!)
  await witness.close()

  for (const name of ["tcp", "tcp options", "lookup", "resolve", "fetch", "proxy request", "udp", "look-alike"]) expect(outcome[name], name).toContain("offline guard")
  expect(outcome.loopback).toBe("ok")
  expect(outcome.localhost).toBe("ok")
  expect(outcome.loopbackSpellings).toEqual([])
  expect(outcome.proxyVariables).toEqual([])
  expect(witness.received).toEqual([])
  expect(guard).toContain("offlineNodeGuard.cjs")
})

test("every browser launched by a test gets the offline arguments", () => {
  const root = path.join(helpers, "..")
  const missing: string[] = []
  for (const name of readdirSync(root, { recursive: true, encoding: "utf8" }).filter((file) => file.endsWith(".spec.ts"))) {
    for (const [index, line] of readFileSync(path.join(root, name), "utf8").split("\n").entries()) {
      if (/\b(launch|launchPersistentContext|launchGuarded|launchGuardedPersistent|connectOverCDP|connect)\(chromium|chromium\.(launch\w*|connect\w*)\(/.test(line) && !line.includes("OFFLINE_BROWSER_ARGS") && !line.includes("simulatedOutside")) {
        missing.push(`${name}:${index + 1}`)
      }
    }
  }
  expect(missing).toEqual([])
})

test("the browser asks no proxy and resolves nothing but this machine, even when a proxy is configured", async () => {
  const witness = await startWitness()
  const local = http.createServer((_request, response) => response.end("<title>local</title>"))
  await new Promise<void>((resolve) => local.listen(0, "127.0.0.1", resolve))
  // underneath: a proxy and a name rule that send everything to the witness; the offline arguments come last and must override both
  const simulatedOutside = [`--proxy-server=http://127.0.0.1:${witness.port}`, `--host-resolver-rules=MAP * 127.0.0.1:${witness.port}, EXCLUDE localhost, EXCLUDE 127.0.0.1`]
  const browser = await chromium.launch({ args: [...ANALYTICS_LAUNCH_ARGS, ...simulatedOutside, ...OFFLINE_BROWSER_ARGS] })
  try {
    // a new page each time: Chromium's own error page would otherwise interrupt the next navigation
    for (const url of [`http://${OUTSIDE_NAME}/`, `https://${OUTSIDE_NAME}/`, `http://${OUTSIDE_IP}/`]) {
      await expect((await browser.newPage()).goto(url, { timeout: 15_000 }), url).rejects.toThrow(/ERR_NAME_NOT_RESOLVED/)
    }
    for (const host of ["127.0.0.1", "localhost"]) {
      const page = await browser.newPage()
      await page.goto(`http://${host}:${(local.address() as net.AddressInfo).port}/`)
      await expect(page).toHaveTitle("local")
    }
  } finally {
    await browser.close()
    local.close()
    await witness.close()
  }
  expect(witness.received).toEqual([])
})
