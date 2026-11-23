// The handful of host facts this core needs, from Bare or Node.
//
// Bare has no `process` global (that is a Node thing), and its `bare-os` module
// is not loadable from Node. This module is the single place that bridges the
// two, so every other file can stay runtime-agnostic.

let platform = 'unknown'
let arch = 'unknown'
let io = null

try {
  const os = require('bare-os')
  platform = typeof os.platform === 'function' ? os.platform() : String(os.platform || 'unknown')
  arch = typeof os.arch === 'function' ? os.arch() : String(os.arch || 'unknown')
} catch (err) {
  // Node.
  platform = process.platform
  arch = process.arch
}

try {
  io = require('bare-process')
} catch (err) {
  io = process
}

/** `win32` / `linux` / `darwin` / `android`. */
function getPlatform () {
  return platform
}

/** `x64` / `arm64` / ... */
function getArch () {
  return arch
}

/** Line-delimited command stream from the parent process, if there is one.
 *
 * A daemon started detached (or with stdin on the NUL device) has no console at
 * all, and merely touching the handle throws out of bare-pipe
 * ("illegal operation on a directory"). No parent is a normal state for the
 * background updater, so it answers null instead of taking the process down.
 */
function stdin () {
  try {
    return io.stdin || null
  } catch (err) {
    return null
  }
}

/** This script's arguments, without the runtime and the script path.
 *
 * `Bare.argv` is `[runtime, script, ...args]` when a script is passed and
 * `[runtime, ...args]` when the runtime IS the program - which is what a packed
 * updater looks like. Slicing a fixed two would eat the first flag there.
 */
function argv () {
  const all = typeof Bare !== 'undefined' ? Bare.argv : process.argv.slice(1)
  const args = all.slice(1)
  const first = args.length ? String(args[0]) : ''
  if (first && !first.startsWith('-') && /\.(js|mjs|cjs|bundle)$/.test(first)) {
    return args.slice(1)
  }
  return args
}

function stdout () {
  return io.stdout || process.stdout
}

function exit (code) {
  if (typeof io.exit === 'function') return io.exit(code)
  process.exit(code)
}

/** This process's id, for control.json and "is it still the same updater?". */
function pid () {
  return typeof io.pid === 'number' ? io.pid : null
}

module.exports = { getPlatform, getArch, stdin, argv, stdout, exit, pid }
