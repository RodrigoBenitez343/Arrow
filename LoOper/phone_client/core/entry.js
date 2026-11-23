'use strict'

/*
 * LoOper phone client — entry point.
 *
 * Runs on Bare (inside the bare-kit worklet) or on Node.js (desktop testing).
 * Reads the host public key, starts the core pipe, and reports readiness over
 * BareKit.IPC / stdout.
 *
 * IMPORTANT: error handlers are registered BEFORE any require that can fail.
 * A worklet runs inside the host process, so an uncaught JS error aborts the
 * HOST (the whole Android app) unless a listener is attached first. A module
 * that fails to load would otherwise take the app down on connect.
 */

// Report to the native shell (IPC) and to stdout/logcat.  Self-contained so it
// still works when a dependency failed to load.
function emit (obj) {
  const line = JSON.stringify(obj) + '\n'
  try { process.stdout.write(line) } catch (_) {}
  try {
    const ipc = (typeof BareKit !== 'undefined' && BareKit.IPC) ||
                (typeof Bare !== 'undefined' && Bare.IPC)
    if (ipc && typeof ipc.write === 'function') {
      let payload = line
      try { payload = require('b4a').from(line) } catch (_) {}
      ipc.write(payload)
    }
  } catch (_) {}
}

// Never let a JS error/refusal abort the host app.
if (typeof Bare !== 'undefined') {
  Bare.on('uncaughtException', (err) => {
    emit({ type: 'error', msg: String((err && err.message) || err) })
  })
  Bare.on('unhandledRejection', (reason) => {
    emit({ type: 'error', msg: String(reason) })
  })
}

// The worklet arguments (mobile) or process args (desktop).
function argv () {
  if (typeof Bare !== 'undefined' && Bare.argv) return Bare.argv
  return process.argv.slice(2)
}

let core = null
try {
  core = require('./connect')
} catch (err) {
  // Delay so the native IPC channel exists before the host reads this.
  const msg = 'module load failed: ' + String((err && err.message) || err)
  try { setTimeout(() => emit({ type: 'error', msg }), 300) }
  catch (_) { emit({ type: 'error', msg }) }
}

if (core) {
  const hostKey = core.parseHostKey(argv())
  if (!hostKey) {
    emit({ type: 'error', msg: 'missing host key - pass the 64-char public key as an argument' })
  } else {
    let port = core.DEFAULT_PORT
    for (const a of argv()) {
      const m = /^--port=(\d+)$/.exec(a)
      if (m) port = parseInt(m[1], 10)
    }
    emit({ type: 'connecting', port })
    try {
      core.start({
        hostKey,
        port,
        onReady: ({ port }) => emit({ type: 'ready', port }),
        onError: (err) => emit({ type: 'error', msg: String((err && err.message) || err) })
      })
    } catch (err) {
      emit({ type: 'error', msg: String((err && err.message) || err) })
    }
  }
}

// -- Peer auto-update -------------------------------------------------------
// Runs independently of the host connection: the phone updates its own APK
// from the release channel (the same channel the desktop updater uses).  A
// failure here is logged, never fatal to the connect flow above.

const path = require('path') // bare-path

let updateConfig = null
try {
  updateConfig = require('./update-config.json')
} catch (_) {
  updateConfig = null
}

function updateRoot () {
  // The native shell passes the app's filesDir as an absolute path; bare-fs
  // does not resolve relative paths, so this is the write target on Android.
  for (const a of argv()) {
    const m = /^--update-root=(.+)$/.exec(a)
    if (m && m[1]) return path.join(m[1], 'arrow-update')
  }
  try {
    if (typeof Bare !== 'undefined' && typeof Bare.cwd === 'function') {
      return path.join(Bare.cwd(), 'arrow-update')
    }
    if (typeof process !== 'undefined' && typeof process.cwd === 'function') {
      return path.join(process.cwd(), 'arrow-update')
    }
  } catch (_) {}
  return 'arrow-update'
}

async function runUpdate () {
  if (!updateConfig || !updateConfig.driveKey || !updateConfig.signer) {
    emit({ type: 'update', status: 'disabled', msg: 'no channel descriptor' })
    return
  }
  let UpdateChecker = null
  try {
    UpdateChecker = require('./update').UpdateChecker
  } catch (err) {
    emit({ type: 'update', status: 'error', msg: 'update module failed to load: ' + String((err && err.message) || err) })
    return
  }
  const checker = new UpdateChecker({
    root: updateRoot(),
    driveKey: updateConfig.driveKey,
    signer: updateConfig.signer,
    platform: 'android',
    arch: 'arm64'
  })
  try {
    await checker.open()
    const info = await checker.check(updateConfig.version || '0.0.0')
    if (info.status === 'available') {
      const dest = path.join(updateRoot(), 'update.apk')
      const file = await checker.download(info, dest)
      emit({ type: 'update', status: 'available', version: info.version })
      emit({ type: 'install', version: info.version, path: file.path })
    } else {
      emit({ type: 'update', status: info.status, version: info.version, error: info.error || '' })
    }
  } catch (err) {
    emit({ type: 'update', status: 'error', msg: String((err && err.message) || err) })
  } finally {
    try { await checker.close() } catch (_) {}
  }
}

runUpdate().catch(() => {})
