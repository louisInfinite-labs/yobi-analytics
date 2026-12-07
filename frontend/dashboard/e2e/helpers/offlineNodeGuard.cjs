"use strict"
// Offline isolation for the Node processes of local tests (test runner, Vite dev server, Vitest workers and their Node children through NODE_OPTIONS):
// only this machine can be reached. Name lookups, TCP/TLS and UDP to anything else are refused, proxy settings are removed, and a proxy request for an
// outside host sent to a local proxy is refused too. Refusals are appended to the file named by OFFLINE_GUARD_LOG. The browser is covered separately by
// OFFLINE_BROWSER_ARGS (offline.mjs). Not covered: native programs such as the esbuild binary, which make no network calls here.

const dgram = require("node:dgram")
const dns = require("node:dns")
const fs = require("node:fs")
const net = require("node:net")

const MARKER = "blocked by the offline guard"
const PROXY_REQUEST = /^(?:CONNECT[ \t]+([^ \t\r\n]+)|(?:DELETE|GET|HEAD|OPTIONS|PATCH|POST|PUT|TRACE)[ \t]+(?:ftp|https?|wss?):\/\/([^/ \t\r\n]+))[ \t/]/

function isLoopback(host) {
  if (host === undefined || host === null || host === "") return true
  const text = String(host).trim().toLowerCase().replace(/^\[|\]$/g, "")
  if (text === "localhost" || text.endsWith(".localhost")) return true
  if (net.isIPv4(text)) return text.startsWith("127.") || text === "0.0.0.0"
  if (net.isIPv6(text)) {
    const short = new URL(`http://[${text.split("%")[0]}]`).hostname.slice(1, -1) // canonical form: Vite asks for "::" written out in full
    return short === "::1" || short === "::" || /^::ffff:7f[0-9a-f]{2}:/.test(short)
  }
  return false
}

function install() {
  const state = (globalThis.__offlineNodeGuard ??= { installed: false, attempts: [] })
  if (state.installed) return state
  state.installed = true

  for (const name of Object.keys(process.env)) if (/_proxy$/i.test(name)) delete process.env[name]
  delete process.env.NODE_USE_ENV_PROXY
  process.env.NO_PROXY = "*"

  function refusal(kind, host, code) {
    state.attempts.push(`${kind} ${host}`)
    if (process.env.OFFLINE_GUARD_LOG) {
      try {
        fs.appendFileSync(process.env.OFFLINE_GUARD_LOG, `${process.pid}\tnode ${kind} ${host}\t\n`)
      } catch {
        // the refusal stands even if it cannot be logged
      }
    }
    return Object.assign(new Error(`${MARKER}: only this machine may be reached (${kind} ${host})`), { code })
  }

  const realConnect = net.Socket.prototype.connect
  net.Socket.prototype.connect = function connect(...args) {
    const first = Array.isArray(args[0]) ? args[0][0] : args[0] // net.connect() passes its already-normalised arguments as one array
    let host
    let isPipe = false
    if (typeof first === "object" && first !== null) {
      host = first.host
      isPipe = Boolean(first.path)
    } else if (typeof first === "string" && Number.isNaN(Number(first))) {
      isPipe = true
    } else {
      host = typeof args[1] === "string" ? args[1] : undefined
    }
    if (!isPipe && !isLoopback(host)) {
      const error = refusal("connect", host, "ENETUNREACH")
      process.nextTick(() => this.destroy(error))
      return this
    }
    return realConnect.apply(this, args)
  }

  const realWrite = net.Socket.prototype.write
  net.Socket.prototype.write = function write(chunk, ...rest) {
    if (typeof chunk === "string" || Buffer.isBuffer(chunk)) {
      const match = PROXY_REQUEST.exec(chunk.slice(0, 2048).toString("latin1"))
      if (match) {
        const authority = (match[1] ?? match[2]).split("@").pop()
        const host = authority.startsWith("[") ? authority.slice(1).split("]")[0] : authority.replace(/:\d+$/, "")
        if (!isLoopback(host)) {
          const error = refusal("proxy-request", host, "ENETUNREACH")
          this.destroy(error)
          return false
        }
      }
    }
    return realWrite.call(this, chunk, ...rest)
  }

  const realLookup = dns.lookup
  dns.lookup = function lookup(hostname, options, callback) {
    const done = typeof options === "function" ? options : callback
    if (!isLoopback(hostname)) {
      const error = refusal("dns", hostname, "ENOTFOUND")
      process.nextTick(done, error)
      return {}
    }
    return realLookup.call(this, hostname, options, callback)
  }
  const realPromiseLookup = dns.promises.lookup
  dns.promises.lookup = async function lookup(hostname, options) {
    if (!isLoopback(hostname)) throw refusal("dns", hostname, "ENOTFOUND")
    return realPromiseLookup.call(this, hostname, options)
  }
  const queries = ["resolve", "resolve4", "resolve6", "resolveAny", "resolveCname", "resolveMx", "resolveNs", "resolveSrv", "resolveTxt", "reverse"]
  for (const name of queries) {
    for (const owner of [dns, dns.Resolver.prototype]) {
      const real = owner[name]
      owner[name] = function query(hostname, ...rest) {
        if (!isLoopback(hostname)) return process.nextTick(rest.at(-1), refusal("dns", hostname, "ENOTFOUND"))
        return real.call(this, hostname, ...rest)
      }
    }
    for (const owner of [dns.promises, dns.promises.Resolver.prototype]) {
      const real = owner[name]
      owner[name] = async function query(hostname, ...rest) {
        if (!isLoopback(hostname)) throw refusal("dns", hostname, "ENOTFOUND")
        return real.call(this, hostname, ...rest)
      }
    }
  }

  for (const name of ["send", "connect"]) {
    const real = dgram.Socket.prototype[name]
    dgram.Socket.prototype[name] = function datagram(...args) {
      // the destination address is the only string argument (after the message for send, after the port for connect)
      const address = args.slice(1).find((value) => typeof value === "string")
      if (address !== undefined && !isLoopback(address)) throw refusal(`udp-${name}`, address, "ENETUNREACH")
      return real.apply(this, args)
    }
  }

  // Prove it before anything else runs. The probe is a stand-in object, not a socket: if the guard were missing, nothing could be sent.
  const before = state.attempts.length
  const log = process.env.OFFLINE_GUARD_LOG
  delete process.env.OFFLINE_GUARD_LOG
  let effective = false
  try {
    net.Socket.prototype.connect.call({ destroy() {} }, 9, "192.0.2.1")
    effective = state.attempts.length === before + 1
  } catch {
    effective = false
  }
  state.attempts.length = before
  if (log) process.env.OFFLINE_GUARD_LOG = log
  if (!effective) throw new Error("the offline Node guard is not effective; refusing to run")
  return state
}

module.exports = { MARKER, isLoopback, install, state: install() }
