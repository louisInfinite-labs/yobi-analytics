"use strict"
// A simulated outside world UNDERNEATH the offline Node guard, for tests: even with the guard switched off or broken, nothing leaves the machine. Preload it
// BEFORE offlineNodeGuard.cjs. It shares no code with the guard, and the guard's tests require the guard's own refusal message, so a switched-off guard
// still fails them. Each simulated refusal is appended to the file OFFLINE_SIMULATION_LOG names.

const dgram = require("node:dgram")
const dns = require("node:dns")
const fs = require("node:fs")
const net = require("node:net")

const MARKER = "simulated outside world: nothing was sent"
const local = (host) => !host || /^(localhost|.+\.localhost|127(\.\d{1,3}){3}|0\.0\.0\.0|::1?|0000(:0000){6}:000[01]|0(:0){6}:[01]|::ffff:127(\.\d{1,3}){3})$/i.test(String(host).replace(/^\[|\]$/g, ""))

function refusal(kind, host, code) {
  if (process.env.OFFLINE_SIMULATION_LOG) {
    try {
      fs.appendFileSync(process.env.OFFLINE_SIMULATION_LOG, `${process.pid}\tnode ${kind} ${host}\t\n`)
    } catch {
      // the refusal stands even if it cannot be logged
    }
  }
  return Object.assign(new Error(`${MARKER} (${kind} ${host})`), { code })
}

if (!globalThis.__offlineSimulation) {
  globalThis.__offlineSimulation = true

  const realConnect = net.Socket.prototype.connect
  net.Socket.prototype.connect = function simulatedConnect(...args) {
    const first = Array.isArray(args[0]) ? args[0][0] : args[0]
    const isObject = typeof first === "object" && first !== null
    const isPipe = isObject ? Boolean(first.path) : typeof first === "string" && Number.isNaN(Number(first))
    const host = isObject ? first.host : typeof args[1] === "string" ? args[1] : undefined
    if (!isPipe && !local(host)) {
      const error = refusal("connect", host, "ENETUNREACH")
      process.nextTick(() => this.destroy(error))
      return this
    }
    return realConnect.apply(this, args)
  }

  const realLookup = dns.lookup
  dns.lookup = function simulatedLookup(hostname, options, callback) {
    if (!local(hostname)) {
      process.nextTick(typeof options === "function" ? options : callback, refusal("dns", hostname, "ENOTFOUND"))
      return {}
    }
    return realLookup.call(this, hostname, options, callback)
  }
  const realPromiseLookup = dns.promises.lookup
  dns.promises.lookup = async function simulatedLookup(hostname, options) {
    if (!local(hostname)) throw refusal("dns", hostname, "ENOTFOUND")
    return realPromiseLookup.call(this, hostname, options)
  }
  const queries = ["resolve", "resolve4", "resolve6", "resolveAny", "resolveCname", "resolveMx", "resolveNs", "resolveSrv", "resolveTxt", "reverse"]
  for (const name of queries) {
    for (const owner of [dns, dns.Resolver.prototype]) {
      const real = owner[name]
      owner[name] = function simulatedQuery(hostname, ...rest) {
        if (!local(hostname)) return process.nextTick(rest.at(-1), refusal("dns", hostname, "ENOTFOUND"))
        return real.call(this, hostname, ...rest)
      }
    }
    for (const owner of [dns.promises, dns.promises.Resolver.prototype]) {
      const real = owner[name]
      owner[name] = async function simulatedQuery(hostname, ...rest) {
        if (!local(hostname)) throw refusal("dns", hostname, "ENOTFOUND")
        return real.call(this, hostname, ...rest)
      }
    }
  }

  for (const name of ["send", "connect"]) {
    const real = dgram.Socket.prototype[name]
    dgram.Socket.prototype[name] = function simulatedDatagram(...args) {
      const address = args.slice(1).find((value) => typeof value === "string")
      if (address !== undefined && !local(address)) throw refusal(`udp-${name}`, address, "ENETUNREACH")
      return real.apply(this, args)
    }
  }
}

module.exports = { MARKER }
