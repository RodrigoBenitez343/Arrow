'use strict'

/*
 * LoOper phone client — peer auto-update.
 *
 * Joins the release Hyperdrive (the same channel the desktop updater uses),
 * verifies the signed manifest, and, when a newer android build exists,
 * downloads the APK to disk and asks the native shell to install it.
 *
 * Mirrors LoOper/release_peer/lib/peer.js (check + download), trimmed to what
 * the phone needs: one platform (android), one asset (the APK), no seeding —
 * the phone does not hold blocks for the next device.
 */

const fs = require('fs')           // bare-fs (see package.json "imports")
const path = require('path')       // bare-path
const crypto = require('crypto')   // bare-crypto
const Corestore = require('corestore')
const Hyperdrive = require('hyperdrive')
const Hyperswarm = require('hyperswarm')
const b4a = require('b4a')
const { verifyRelease, assetsFor, compareVersions, MAX_MANIFEST } = require('./manifest')

const MANIFEST_FILE = '/release/channel.json'
const ENTRY_TIMEOUT_MS = 30_000
// A hard cap on the WHOLE download.  A release APK is tens of MB and can take
// minutes over the DHT, so this must be generous - 60 s was too short and made
// a slow-but-moving transfer report "stalled".
const DOWNLOAD_TIMEOUT_MS = 30 * 60 * 1000

function wait (ms) {
  return new Promise((resolve) => {
    const t = setTimeout(resolve, ms)
    if (t.unref) t.unref()
  })
}

function withTimeout (promise, ms, message) {
  let timer = null
  const timeout = new Promise((_, reject) => {
    timer = setTimeout(() => reject(new Error(message)), ms)
    if (timer.unref) timer.unref()
  })
  return Promise.race([promise, timeout]).finally(() => {
    if (timer) clearTimeout(timer)
  })
}

class UpdateChecker {
  constructor (opts) {
    this.root = opts.root
    this.driveKey = opts.driveKey
    this.signer = opts.signer
    this.platform = opts.platform || 'android'
    this.arch = opts.arch || 'arm64'
    this.store = null
    this.drive = null
    this.swarm = null
  }

  async open () {
    const storeDir = path.join(this.root, 'store')
    fs.mkdirSync(storeDir, { recursive: true })
    this.store = new Corestore(storeDir)
    await this.store.ready()
    this.swarm = new Hyperswarm()
    this.swarm.on('connection', (connection) => {
      // corestore.replicate() returns a stream, not a promise (same guard the
      // desktop peer uses so an error never takes the worklet down).
      const pipe = this.store.replicate(connection)
      if (pipe && typeof pipe.catch === 'function') pipe.catch(() => {})
      else if (pipe && typeof pipe.on === 'function') pipe.on('error', () => {})
    })
    this.swarm.on('error', () => {})
    return this
  }

  async attach () {
    if (this.drive) return this.drive
    if (!this.driveKey) throw new Error('No release channel key: this build carries no channel descriptor')
    this.drive = new Hyperdrive(this.store, b4a.from(this.driveKey, 'hex'))
    await this.drive.ready()
    this.swarm.join(this.drive.discoveryKey, { server: true, client: true })
    return this.drive
  }

  async check (runningVersion) {
    const drive = await this.attach()
    // A phone is always a reader, so a swarm answer is what proves the check;
    // a timeout means only a possibly-stale LOCAL copy can answer below.
    let reachable = false
    try {
      await withTimeout(
        drive.update({ wait: true }),
        ENTRY_TIMEOUT_MS,
        'The release channel did not answer - no peer is serving it'
      )
      reachable = true
    } catch (err) {
      reachable = false
    }

    const raw = await this._readManifest(drive, !reachable)
    const { payload, signer } = verifyRelease(raw, this.signer)
    if (payload.app && payload.app !== 'arrow') {
      throw new Error(`This channel carries ${payload.app} releases, not arrow`)
    }
    const assets = assetsFor(payload, this.platform, this.arch)
    if (compareVersions(payload.version, runningVersion) <= 0) {
      if (!reachable) {
        // Only the local copy answered, and it may predate the current
        // release: "up to date" would be a guess, so say what happened.
        return {
          status: 'error',
          version: payload.version,
          signer,
          assets: [],
          error: `No peer is serving the release channel (${this.swarm ? this.swarm.peers.size : 0} peer(s) connected), ` +
            `so this check cannot tell whether ${runningVersion} is the latest release. ` +
            `This phone only holds a local copy of channel version ${payload.version}.`
        }
      }
      return { status: 'current', version: payload.version, signer, assets: [] }
    }
    if (assets.length === 0) {
      return {
        status: 'error',
        version: payload.version,
        signer,
        error: `Release ${payload.version} has no android build`
      }
    }
    return {
      status: 'available',
      version: payload.version,
      notes: payload.notes,
      signer,
      assets
    }
  }

  async _readManifest (drive, localOnly = false) {
    const deadline = Date.now() + ENTRY_TIMEOUT_MS
    for (;;) {
      const raw = await withTimeout(
        drive.get(MANIFEST_FILE).catch(() => null),
        // With nobody on the wire only the local replica can answer; ask it
        // once, briefly, instead of waiting out a second full window.
        localOnly ? 2000 : Math.max(1000, deadline - Date.now()),
        'No peer answered with the release manifest'
      ).catch(() => null)
      if (raw) {
        if (raw.byteLength > MAX_MANIFEST) throw new Error('Release manifest is larger than a manifest can be')
        return raw
      }
      if (localOnly || Date.now() >= deadline) {
        throw new Error('No release manifest in the channel — no peer is serving it')
      }
      await wait(500)
    }
  }

  async download (info, dest) {
    const drive = await this.attach()
    const asset = info.assets[0]
    const buf = await withTimeout(
      drive.get(asset.path),
      DOWNLOAD_TIMEOUT_MS,
      `${asset.name} stalled - no peer is serving it`
    )
    if (!buf) throw new Error(`${asset.name}: the channel does not hold this file`)
    if (buf.byteLength !== asset.size) {
      throw new Error(`${asset.name}: got ${buf.byteLength} of ${asset.size} bytes`)
    }
    const sha256 = crypto.createHash('sha256').update(buf).digest('hex')
    if (sha256 !== asset.sha256) {
      throw new Error(`${asset.name}: checksum mismatch`)
    }
    fs.mkdirSync(path.dirname(dest), { recursive: true })
    fs.writeFileSync(dest, buf)
    return { name: asset.name, path: dest, size: buf.byteLength, sha256 }
  }

  async close () {
    for (const resource of [this.drive, this.swarm]) {
      if (!resource) continue
      try { await resource.close() } catch (_) {}
    }
    this.drive = null
    this.swarm = null
    if (this.store) {
      try { await this.store.close() } catch (_) {}
      this.store = null
    }
  }
}

module.exports = { UpdateChecker }
