// Arrow's release peer: one corestore, one release Hyperdrive, one swarm topic.
//
// This is PeerHub's self-update mechanism (src/lib/server/updates.ts) without the
// web server: the releases live in a Hyperdrive, the manifest is signed with this
// peer's device key, and the bytes are read back through the content drive, so a
// peer pulls them from the publisher OR from any other peer that already holds
// the blocks. Nothing is fetched from a web host.
//
// A peer that downloaded a release keeps the blocks in its corestore, and this
// module keeps the drive open and joined for as long as the process lives â€” that
// is what makes the NEXT machine's download come from a neighbour instead of the
// publisher. Callers stop it with close().

const fs = require('fs')
const path = require('path')
const crypto = require('crypto')
const Corestore = require('corestore')
const Hyperdrive = require('hyperdrive')
const Hyperswarm = require('hyperswarm')
const b4a = require('b4a')
const Protomux = require('protomux')
const c = require('compact-encoding')
const runtime = require('./runtime')
const {
  MAX_MANIFEST,
  signRelease,
  verifyRelease,
  compareVersions,
  nextPatch,
  assetsFor
} = require('./manifest')

const MANIFEST_FILE = '/release/channel.json'
const ASSETS_DIR = '/release/assets'
const VERSIONS_DIR = '/release/versions'
// Retention: the channel carries ONE release - the one the owner published last
// - and a copy runs ONE build, so everything else in a store is history. Nothing
// used to drop the old ones, so every publish wrote another installer into the
// channel's corestore and every download left its blocks behind: a machine that
// updated five times held five copies. prune() keeps the newest release plus the
// build this machine runs, and frees the rest.
// Which versions this peer actually pulled, kept beside the corestore: it is
// what lets the UI say "this machine can seed 1.2.9" instead of guessing.
const SEEDED_FILE = 'seeded.json'
// A guest's replica starts empty: the entry only appears once the core has
// replicated a few blocks from a peer, so the first read is given a window.
const ENTRY_TIMEOUT_MS = 30_000
// A hard cap on the WHOLE download.  A release is large (the desktop MSI + its
// external cabinets, or a tens-of-MB APK) and can take minutes over the DHT, so
// this must be generous - 60 s was too short and made a slow-but-moving
// transfer report "stalled".
const DOWNLOAD_TIMEOUT_MS = 30 * 60 * 1000
const PUBLISHER_KEY_NAME = 'arrow-release'
// This install's SWARM identity, pinned in its own corestore.
//
// A fresh key pair every launch - which is what `new Hyperswarm()` without a
// keyPair gives - leaves the DHT holding announcements for a peer that no
// longer exists. Other machines dial those dead addresses, sit in a connect
// that never completes and drop the connection 13 s later with
// "connection timed out": exactly the connect/disconnect churn on both
// machines. PeerHub pins one key pair in the corestore and hands it to
// Hyperswarm; a restart then comes back as the same peer.
const PEER_KEY_NAME = 'arrow-peer'
// A CONSTANT topic every install joins, beside the channel's own discovery
// topic.
//
// PeerHub does exactly this (src/lib/server/app.ts joins a hashed
// 'ghostdrive/directory' topic once) and it is why its peers always find each
// other: the topic only has to find a peer, `store.replicate(connection)` then
// carries every core - drive, blobs and catalog - over that one socket. The
// channel topic is derived from the drive key, so it only exists once a drive
// is attached and only ever pairs peers that both got there; a peer that is
// still starting, or whose drive join failed, is invisible on it. This topic
// needs nothing but the app: two installs meet, exchange catalogs and replicate
// whatever they hold.
// sha256('arrow/release-peer/1'). A literal, not a hash at startup: the topic
// has to be the same 32 bytes in every build that ever shipped, and a peer tree
// is copied whole (native addons included), so the fewer modules a peer needs
// before it can join, the fewer ways a stale tree fails to start.
const APP_TOPIC = '74ffeaa01c395bd51f9155f49dcd844cf3cadba85ce7fabb63002351720722ca'
// Holdings - who can hand over which version - travel on their own protomux
// channel beside replication, over the same encrypted socket.
const CATALOG_PROTOCOL = 'arrow-release/catalog/1'
const CATALOG_EVERY_MS = 60 * 1000
// PeerDiscovery re-runs its topic lookup only every 10-12 min (REFRESH_INTERVAL
// + jitter), and a DHT announce does NOT wake peers that already looked the
// topic up. So a reader that joins before the publisher comes online is blind
// for ten minutes, and relaunching the app restarts that clock - which is why a
// launch check inside that window makes the whole funnel look broken.
// ~20 s while the room is empty, one a minute once somebody is there (what
// PeerHub's 60 s refreshDirectory does), and two warm-ups after boot so a
// machine that starts seconds after another still meets it.
const DISCOVERY_RETRY_MS = 20 * 1000
const DISCOVERY_RETRY_SLOW_MS = 60 * 1000
const DISCOVERY_EAGER_ATTEMPTS = 15
const DISCOVERY_WARMUP_MS = [5 * 1000, 25 * 1000]

/** The constant topic every Arrow install joins. */
function appTopic () {
  return b4a.from(APP_TOPIC, 'hex')
}

function wait (ms) {
  return new Promise((resolve) => {
    const timer = setTimeout(resolve, ms)
    if (timer.unref) timer.unref()
  })
}

/**
 * Block ranges of `[0, length)` that no range in `ranges` covers.
 *
 * `prune()` uses it to find storage nobody references any more: a block range
 * that no kept release's entry points at can never be read again, so it is pure
 * disk. Overlapping/adjacent ranges are merged first - two versions sharing one
 * blob (a re-publish of the same file) must not read as a hole between them.
 */
function gaps (ranges, length) {
  const sorted = (ranges || [])
    .filter((r) => r && r[1] > r[0])
    .sort((a, b) => a[0] - b[0])
  const out = []
  let cursor = 0
  for (const [start, end] of sorted) {
    if (start > cursor) out.push([cursor, Math.min(start, length)])
    if (end > cursor) cursor = end
  }
  if (cursor < length) out.push([cursor, length])
  return out.filter(([start, end]) => end > start)
}

function withTimeout (promise, ms, message) {
  let timer = null
  const timeout = new Promise((resolve, reject) => {
    timer = setTimeout(() => reject(new Error(message)), ms)
    if (timer.unref) timer.unref()
  })
  return Promise.race([promise, timeout]).finally(() => {
    if (timer) clearTimeout(timer)
  })
}

/**
 * Publish reads the file whole.
 *
 * hyperblobs' put() only takes a Buffer (`b4a.from(buf)`: a ReadStream throws,
 * an async iterator is stored as a zero-byte blob and publish then fails with
 * "<file> is empty"), and `drive.createWriteStream()` closed after the first
 * 64 KiB chunk in this build. The publisher is one machine, publishing once per
 * release, so reading the installer into memory is the reliable path; the
 * digest below is computed over exactly the bytes handed to the drive.
 */
function measuredBuffer (file, onProgress) {
  const buf = fs.readFileSync(file)
  if (onProgress) onProgress(buf.byteLength)
  return {
    buf,
    digest: () => ({ size: buf.byteLength, sha256: crypto.createHash('sha256').update(buf).digest('hex') })
  }
}

class ReleasePeer {
  constructor (options) {
    this.root = options.root
    this.app = options.app || 'arrow'
    this.platform = options.platform || runtime.getPlatform()
    this.arch = options.arch || runtime.getArch()
    this.driveKey = options.driveKey || null
    this.signer = options.signer || null
    // The version this install RUNS. That is the one it offers the network:
    // staying on an older build is a choice, and it is that choice the other
    // machines should see.
    this.version = options.version ? String(options.version) : null
    this.onProgress = options.onProgress || null
    this.onLog = options.onLog || null
    this.store = null
    this.drive = null
    this.swarm = null
    this.discovery = null
    // The constant-topic join every install makes, attached in open() so two
    // peers meet before either of them has a drive.
    this.appDiscovery = null
    // One lookup watcher per peer, however many topics it ends up on.
    this._watching = false
    this.keyPair = null
    this.selfKey = ''
    // One entry per LIVE peer that told us what it holds, keyed by its swarm
    // key. This is what the UI reads to answer "who has which version".
    this.remotes = new Map()
    this._channels = new Set()
    this._catalogTimer = null
  }

  /** One diagnostic line to the parent process.  Never throws. */
  _log (level, message) {
    if (!this.onLog) return
    try {
      this.onLog({ level, message: String(message) })
    } catch (err) {}
  }

  /** Assets are stored per release, never under the bare file name. */
  _assetPath (version, name) {
    return `${ASSETS_DIR}/${version}/${name}`
  }

  _seededPath () {
    return path.join(this.root, SEEDED_FILE)
  }

  /** `{ '<version>': { files: [...], at: <ms> } }` for the versions pulled here. */
  readSeeded () {
    try {
      const data = JSON.parse(fs.readFileSync(this._seededPath(), 'utf8'))
      return data && typeof data === 'object' && data.versions ? data : { versions: {} }
    } catch (err) {
      return { versions: {} }
    }
  }

  recordSeeded (version, files) {
    const data = this.readSeeded()
    data.versions[version] = {
      files: (files || []).map((f) => ({ name: f.name, size: f.size })),
      at: Date.now()
    }
    this._writeSeeded(data)
  }

  _writeSeeded (data) {
    try {
      fs.writeFileSync(this._seededPath(), JSON.stringify(data, null, '\t') + '\n')
    } catch (err) {
      this._log('warn', `could not write ${SEEDED_FILE}: ${err.message}`)
    }
  }

  async open () {
    const storeDir = path.join(this.root, 'store')
    fs.mkdirSync(storeDir, { recursive: true })
    this.store = new Corestore(storeDir)
    await this.store.ready()

    this.keyPair = await this.store.createKeyPair(PEER_KEY_NAME)
    this.selfKey = b4a.toString(this.keyPair.publicKey, 'hex')

    this.swarm = new Hyperswarm({ keyPair: this.keyPair })
    this.swarm.on('connection', (connection) => {
      // A socket that arrived while close() was tearing the store down has
      // nobody left to replicate with: drop it instead of throwing out of the
      // swarm's connection event.
      if (!this.store) {
        try { connection.destroy() } catch (err) {}
        return
      }
      // Under Bare corestore.replicate() hands back a replication STREAM, not a
      // promise - calling .catch() on it threw "not a function" on the first
      // connection, so no blocks ever replicated and every check() timed out.
      const pipe = this.store.replicate(connection)
      if (pipe && typeof pipe.catch === 'function') pipe.catch(() => {})
      else if (pipe && typeof pipe.on === 'function') pipe.on('error', () => {})
      this._attachCatalog(connection)
      const peers = this.connected()
      this._log('info', `swarm: peer connected (${peers} in the room)`)
      const drop = () => this._log('info', `swarm: peer left (${this.connected()} left)`)
      if (typeof connection.on === 'function') {
        connection.on('close', () => {
          // protomux does not always fire the channel's own close, so a peer
          // that went away could stay counted as "connected" forever - the
          // dialog showed peers that were not there. The socket closing is the
          // fact to trust.
          if (connection._catalogChannel) this._channels.delete(connection._catalogChannel)
          this._forgetRemote(connection._catalogRemote)
          drop()
        })
        connection.on('error', (err) => this._log('warn', `swarm: connection error: ${err && err.message ? err.message : err}`))
      }
    })
    this.swarm.on('error', (err) => this._log('warn', `swarm: ${err && err.message ? err.message : err}`))
    // Join the constant topic NOW, not on the first attach(): a peer that is
    // still opening its store, or one whose channel descriptor is missing, is
    // still somebody the others can exchange catalogs with - and replication
    // over that socket carries every core either side holds.
    const topic = appTopic()
    this.appDiscovery = this.swarm.join(topic, { server: true, client: true })
    this.appDiscovery.flushed?.()?.catch?.(() => {})
    this._log('info', `channel: joined the app topic ${b4a.toString(topic, 'hex').slice(0, 12)}... ` +
      `(every install is here, not only the channel's own peers)`)
    // The lookup watcher starts with the topic it was joined on and picks up the
    // channel's own topic once a drive is attached (_discoveries()).
    this._watchDiscovery()
    this._catalogTimer = setInterval(() => this._broadcastCatalog(), CATALOG_EVERY_MS)
    if (this._catalogTimer && this._catalogTimer.unref) this._catalogTimer.unref()
    return this
  }

  /** What this machine can hand to another peer right now. */
  catalog () {
    const seeded = this.readSeeded().versions || {}
    // EVERYTHING this peer holds, not only the build it runs.
    //
    // Advertising just the running version made a peer that already pulled a
    // newer release announce "holds nothing": the dialog said nobody in the
    // room had the release the channel offered, and two machines that could
    // hand each other bytes looked empty to one another. Retention is what
    // decides which releases stay in this store (prune), so seeded.json IS the
    // truth of what can be served - `running` says which one this machine runs.
    const versions = Object.keys(seeded)
      .sort(compareVersions)
      .map((version) => {
        const files = seeded[version].files || []
        return {
          version,
          files: files.map((f) => f.name),
          size: files.reduce((total, f) => total + (f.size || 0), 0),
          running: this.version === version
        }
      })
    return {
      v: 1,
      key: this.selfKey,
      app: this.app,
      platform: this.platform,
      arch: this.arch,
      drive: this.driveKey,
      versions,
      at: Date.now()
    }
  }

  /**
   * Exchange holdings over the connection itself.
   *
   * This is PeerHub's directory channel (src/lib/server/directory.ts) applied to
   * releases: every connection carries a small protomux channel next to
   * replication, so two peers tell each other what they hold the moment they
   * meet. Reading it back out of the drive instead would only ever work once the
   * drive's index had replicated - which is the part that fails first.
   */
  _attachCatalog (connection) {
    let mux
    try {
      mux = Protomux.from(connection)
    } catch (err) {
      return
    }
    const remote = connection.remotePublicKey
      ? b4a.toString(connection.remotePublicKey, 'hex')
      : ''
    const open = () => {
      let channel = null
      try {
        channel = mux.createChannel({
          protocol: CATALOG_PROTOCOL,
          onopen: () => this._sendCatalog(channel, remote),
          onclose: () => {
            this._channels.delete(channel)
            this._forgetRemote(remote)
          }
        })
        if (!channel) return
        channel._catalog = channel.addMessage({
          encoding: c.json,
          onmessage: (message) => this._receiveCatalog(remote, message)
        })
        // Pinned on the CONNECTION as well: the socket closing is the only
        // close event that always fires, and it is what un-counts this peer.
        connection._catalogChannel = channel
        connection._catalogRemote = remote
        this._channels.add(channel)
        channel.open()
      } catch (err) {
        this._log('warn', `catalog: channel failed: ${err.message}`)
      }
    }
    // Exactly one side opens; the other pairs. Two opens on one socket are
    // refused by protomux, and then neither side would ever share a catalog.
    const initiate = !remote || this.selfKey < remote
    if (initiate) open()
    else mux.pair({ protocol: CATALOG_PROTOCOL }, open)
  }

  _sendCatalog (channel, remote) {
    if (!channel || channel.closed || !channel._catalog) return
    try {
      channel._catalog.send(this.catalog())
    } catch (err) {
      this._log('warn', `catalog: could not answer ${String(remote).slice(0, 8)}: ${err.message}`)
    }
  }

  _broadcastCatalog () {
    for (const channel of this._channels) this._sendCatalog(channel, '')
  }

  _receiveCatalog (remote, message) {
    if (!message || !Array.isArray(message.versions)) return
    const key = remote || message.key || ''
    if (!key) return
    this.remotes.set(key, { key, at: Date.now(), catalog: message })
    const held = message.versions.map((v) => v.version).join(', ') || 'nothing'
    this._log('info', `catalog: ${key.slice(0, 8)} holds ${held} ` +
      `(${message.platform}-${message.arch})`)
  }

  _forgetRemote (remote) {
    if (remote) this.remotes.delete(remote)
  }

  /**
   * Attach the release drive, joining its swarm topic. Reader when no writer.
   *
   * A writer opens the store's own named core - its key is NOT the descriptor's
   * and cannot be chosen. So the two must be reconciled here: a publish into a
   * drive whose key differs from the descriptor is invisible to every reader
   * (they join the descriptor's topic and wait 30 s for a manifest nobody holds),
   * which is exactly what a silently forked channel looks like. Refuse it.
   */
  async attach (writable) {
    if (this.drive) return this.drive
    if (!writable && !this.driveKey) throw new Error('No release channel key: this build carries no channel descriptor')
    const key = writable ? null : b4a.from(this.driveKey, 'hex')
    const drive = new Hyperdrive(this.store, key)
    await drive.ready()
    if (writable) {
      const own = b4a.toString(drive.key, 'hex')
      if (this.driveKey && this.driveKey !== own) {
        throw new Error(
          `This store owns release channel ${own.slice(0, 16)}... but the channel descriptor pins ` +
          `${this.driveKey.slice(0, 16)}... - publishing here would serve a drive no reader joins. ` +
          'Point the descriptor at this store\'s key, or publish from the store that owns it ' +
          '(delete arrow-channel.json only when bootstrapping a brand new channel).'
        )
      }
      this.driveKey = own
    }
    this.drive = drive
    // The drive's own growth is the clearest "blocks arrived" signal there is.
    const announce = (label) => () => {
      try {
        this._log('info', `channel: ${label} (version ${drive.version}, length ${drive.core && drive.core.length})`)
      } catch (err) {}
    }
    drive.on('update', announce('updated from the network'))
    drive.on('append', announce('grew locally'))
    this._log('info', `channel: joining topic ${b4a.toString(drive.discoveryKey, 'hex').slice(0, 12)}... ` +
      `(${writable ? 'publisher' : 'reader'}, drive ${b4a.toString(drive.key, 'hex').slice(0, 12)}...)`)
    this.discovery = this.swarm.join(this.drive.discoveryKey, {
      // Every peer announces AND looks up, which is what PeerHub's
      // `swarm.join(dirTopic)` does with its defaults. A publisher that only
      // served could never dial a peer that came online after it looked, and a
      // reader that only looked could never be dialled - both sides need to be
      // reachable for hole punching to have a lane to open.
      server: true,
      client: true
    })
    this.discovery.flushed().catch(() => {})
    this._watchDiscovery()
    return this.drive
  }

  /** Real sockets, connected or still handshaking: the "is anyone there" test. */
  sockets () {
    if (!this.swarm) return 0
    return this.swarm.connections ? this.swarm.connections.size : 0
  }

  /** The topic lookups this peer keeps warm: the app topic and the channel. */
  _discoveries () {
    const out = []
    if (this.appDiscovery) out.push(this.appDiscovery)
    if (this.discovery) out.push(this.discovery)
    return out
  }

  /**
   * Keep asking both topics: quickly while this peer is alone, once a minute
   * once somebody is in the room.
   *
   * Hyperswarm's own refresh is 10-12 min away and only runs on its own clock,
   * so a publisher that starts one minute after a reader stays invisible to
   * that reader for the whole interval - and an app that is relaunched never
   * waits long enough at all. PeerHub refreshes its directory topic every 60 s
   * for the same reason (src/lib/server/app.ts); this does that, plus a ~20 s
   * cadence while the room is empty, which turns a slow start into seconds.
   */
  _watchDiscovery () {
    // One loop for both topics: attach() adds the channel's topic beside the
    // app topic rather than starting a second watcher.
    if (this._watching) return
    this._watching = true
    let attempts = 0
    let quiet = false
    const tick = async () => {
      if (!this.swarm) return
      let delay = DISCOVERY_RETRY_SLOW_MS
      // Measure SOCKETS, not catalog channels. A socket that is still
      // handshaking is somebody already in the room: re-asking the topic and
      // then waiting on `swarm.flush()` on top of it is what tore the
      // connection down after ~13 s ("connection timed out", "peer left").
      if (this.sockets() > 0) {
        if (!quiet) {
          this._log('info', `swarm: ${this.sockets()} socket(s) to peers`)
          quiet = true
        }
        attempts = 0
        delay = DISCOVERY_RETRY_SLOW_MS
      } else {
        attempts++
        delay = attempts <= DISCOVERY_EAGER_ATTEMPTS
          ? DISCOVERY_RETRY_MS
          : DISCOVERY_RETRY_SLOW_MS
      }
      for (const discovery of this._discoveries()) {
        try {
          // Explicit flags, like PeerHub's refreshDirectory(): a bare
          // refresh() reuses whatever the session had, and a session that
          // was created reader-only would stay reader-only for the whole run.
          // NOT swarm.flush(): it waits for every pending dial to settle and
          // destroys the ones that are slow, which is exactly the connection
          // that was about to work.
          await discovery.refresh({ client: true, server: true })
        } catch (err) {
          this._log('warn', `swarm: refresh failed: ${err.message}`)
        }
      }
      // Every attempt at 20 s would bury the rest of the funnel: the first
      // three explain a slow start, then one a minute is enough.
      if (this.sockets() === 0 && (attempts <= 3 || attempts % 5 === 0)) {
        this._log('info', `swarm: still alone, re-asked the release topic ` +
          `(attempt ${attempts})`)
      }
      await wait(delay)
      tick()
    }
    // Two warm-up lookups: two peers started together usually miss each other
    // on the first lookup, and this is what makes a fresh launch meet the
    // machine that has been seeding for hours.
    for (const delay of DISCOVERY_WARMUP_MS) {
      const timer = setTimeout(() => {
        for (const discovery of this._discoveries()) {
          try {
            discovery.refresh({ client: true, server: true }).catch(() => {})
          } catch (err) {}
        }
      }, delay)
      if (timer.unref) timer.unref()
    }
    tick()
  }

  /**
   * How many peers are CONNECTED right now.
   *
   * Never `swarm.peers.size`: that map also holds every peer the DHT has
   * announced and this node is still retrying or has not reached, so it
   * over-reports ("7 peers" on a two-machine network). Only `connections` is
   * a live socket.
   */
  connected () {
    // A peer is a remote that finished the handshake AND speaks this protocol,
    // which is an open catalog channel - the same way PeerHub counts its
    // directory channels. A bare socket can be half-open (that is what
    // "peer connected" followed by "connection timed out" was), so it is only
    // the fallback before the first channel opens.
    if (this._channels.size > 0) return this._channels.size
    if (!this.swarm) return 0
    if (this.swarm.connections) return this.swarm.connections.size
    return this.swarm.peers ? this.swarm.peers.size : 0
  }

  /** What each connected peer says it holds: `[{ key, versions, at }]`. */
  remoteSummary () {
    const out = []
    for (const entry of this.remotes.values()) {
      out.push({
        key: entry.key.slice(0, 8),
        versions: ((entry.catalog.versions) || []).map((v) => v.version),
        at: entry.at
      })
    }
    out.sort((a, b) => (a.key < b.key ? -1 : 1))
    return out
  }

  /** Short key per LIVE peer, so the UI can say who is actually in the room. */
  peerIds () {
    if (!this.swarm || !this.swarm.connections) return []
    const ids = []
    for (const connection of this.swarm.connections) {
      const key = connection && connection.remotePublicKey
      if (key) ids.push(b4a.toString(key, 'hex').slice(0, 8))
    }
    return ids.sort()
  }

  /** How many the DHT has told us about (connected or still being retried). */
  knownPeers () {
    return this.swarm && this.swarm.peers ? this.swarm.peers.size : 0
  }

  async peers () {
    return this.connected()
  }

  /** Its own key, used as the publisher identity of the release channel. */
  async publisherKeyPair () {
    // corestore derives (and stores) it on first use: the same peer always
    // publishes under the same key, which is what readers pin.
    return await this.store.createKeyPair(PUBLISHER_KEY_NAME)
  }

  async publisherKey () {
    const keyPair = await this.publisherKeyPair()
    return b4a.toString(keyPair.publicKey, 'hex')
  }

  /**
   * What the channel advertises, against the version running here.
   *
   * Returns `{ status: 'current' }` when this build is not older than the
   * manifest, `{ status: 'available', ... }` when it is. `error` is set when the
   * manifest could not be read at all â€” never a silent "up to date".
   */
  async check (runningVersion) {
    const drive = await this.attach(false)
    // Ask the peers for whatever is newer than what this replica holds. It is
    // bounded: a channel with nobody on the wire must answer, not hold the
    // request open forever.
    //
    // A writer's own view IS the channel, so it never asks. A reader that could
    // not reach anyone may still hold an OLD local copy of the manifest:
    // reading that back and calling it "up to date" is a lie, so the staleness
    // is tracked and surfaced below instead.
    let reachable = !!drive.writable
    const started = Date.now()
    const before = drive.core ? drive.core.length : 0
    // A peer that was in the room when the ask started is proof of contact,
    // even if it leaves before the answer lands. Reading `connected()` only
    // AFTER the wait turned a healthy channel into "no peer is serving it"
    // every time a connection came and went inside the window - the failure
    // that made a machine with a seeding neighbour report an error.
    let sawPeer = this.connected() > 0
    if (reachable) {
      this._log('info', `check: this peer owns the channel (local version ${drive.version})`)
    } else {
      const peers = this.connected()
      this._log('info', `check: asking the channel for anything past local version ${drive.version} ` +
        `(${peers} peer(s) connected)`)
      try {
        await withTimeout(
          drive.update({ wait: true }),
          ENTRY_TIMEOUT_MS,
          'The release channel did not answer - no peer is serving it'
        )
        // update() resolves at once when there is nobody to wait for, so the
        // proof of contact is a peer that was there or a core that actually
        // GREW - never the promise alone (that is how a stale local copy once
        // passed for a fresh answer).
        const grew = (drive.core ? drive.core.length : 0) > before
        sawPeer = sawPeer || this.connected() > 0
        reachable = grew || sawPeer
        if (reachable) {
          this._log('info', `check: channel answered after ${Date.now() - started} ms ` +
            `(local version ${drive.version}, ${grew ? 'new blocks' : 'nothing new'}, ` +
            `${this.connected()} peer(s))`)
        } else {
          // update() resolves at once with nobody to wait for, so this was NOT
          // an answer from the network: only this machine's copy spoke.
          this._log('info', `check: no peer connected, so only this machine's copy could answer ` +
            `(drive version ${drive.version})`)
        }
      } catch (err) {
        // A peer that was already in the room made this ask reachable; the
        // timeout only means nothing NEW arrived. Judging by `connected()`
        // now would blame the channel for a connection that merely dropped.
        reachable = sawPeer
        this._log('warn', `check: no answer after ${Date.now() - started} ms ` +
          `(${this.connected()} peer(s) connected, local version ${drive.version})`)
      }
    }

    const raw = await this._readManifest(drive, !reachable)
    const { payload, signer } = verifyRelease(raw, this.signer)
    this._log('info', `check: channel offers ${payload.version} (signed by ${signer.slice(0, 8)}...)`)
    if (this.app && payload.app && payload.app !== this.app) {
      throw new Error(`This channel carries ${payload.app} releases, not ${this.app}`)
    }

    const base = {
      app: payload.app,
      version: payload.version,
      notes: payload.notes,
      publishedAt: payload.publishedAt,
      signer,
      runningVersion,
      peers: this.connected()
    }
    const assets = assetsFor(payload, this.platform, this.arch)
    if (compareVersions(payload.version, runningVersion) <= 0) {
      if (!reachable) {
        // Only the local copy answered, and it may predate the current
        // release: "up to date" would be a guess, so say what happened.
        return Object.assign(base, {
          status: 'error',
          assets: [],
          error: `No peer is serving the release channel (${base.peers} peer(s) connected), ` +
            `so this check cannot tell whether ${runningVersion} is the latest release. ` +
            `This machine only holds a local copy of channel version ${payload.version}.`
        })
      }
      return Object.assign(base, { status: 'current', assets: [] })
    }
    if (assets.length === 0 && this.platform !== 'android') {
      return Object.assign(base, {
        status: 'error',
        assets: [],
        error: `Release ${payload.version} has no build for ${this.platform}-${this.arch}`
      })
    }
    return Object.assign(base, { status: 'available', assets })
  }

  async _readManifest (drive, localOnly = false) {
    const deadline = Date.now() + ENTRY_TIMEOUT_MS
    let attempt = 0
    for (;;) {
      attempt++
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
      if (attempt === 1 || attempt % 5 === 0) {
        this._log('info', `check: manifest not here yet ` +
          `(attempt ${attempt}, local version ${drive.version}, ` +
          `${this.connected()} peer(s), ` +
          `${Math.max(0, Math.round((deadline - Date.now()) / 1000))} s left)`)
      }
      if (localOnly || Date.now() >= deadline) {
        throw new Error(
          `No release manifest reached this machine (${this.connected()} peer(s) connected, ` +
          `drive version ${drive.version}): the publisher is offline, or it came online ` +
          'after this peer last looked the topic up - it re-asks every 20 s'
        )
      }
      await wait(500)
    }
  }

  /** Ask the peers once for anything this replica does not hold yet. */
  async _catchUp (drive) {
    if (drive.writable) return true
    const started = Date.now()
    const before = drive.core ? drive.core.length : 0
    try {
      await withTimeout(drive.update({ wait: true }), ENTRY_TIMEOUT_MS, 'no peer answered')
      // `core.update()` only waits for the LOCAL copy to finish loading its own
      // blocks - it never asks a peer for anything. On a fresh install the drive
      // has length 0, so update() resolves in a millisecond, readdir() returns
      // nothing, and a machine with a peer sitting right there insists the
      // channel is empty. Reading a real path with `wait` REQUESTS that block
      // from the network, which is what opens replication for this core; the
      // live manifest is the one file every republished channel has.
      // ("get('/')" is not a path hyperdrive accepts - it throws
      // "Invalid filename: /".)
      if (!drive.writable) {
        try {
          await withTimeout(drive.get(MANIFEST_FILE, { wait: true }), ENTRY_TIMEOUT_MS,
            'the channel root did not arrive')
        } catch (err) {
          this._log('warn', `channel: ${err.message} - staying with what is local`)
        }
      }
      const grew = (drive.core ? drive.core.length : 0) > before
      // Same trap as check(): with nobody to wait for, update() resolves in a
      // millisecond and "caught up" would describe the local copy, not a peer.
      if (!grew && this.sockets() === 0) {
        this._log('info', `channel: no peer connected - nothing past this machine's copy ` +
          `(drive version ${drive.version})`)
        return false
      }
      this._log('info', `channel: caught up after ${Date.now() - started} ms ` +
        `(local version ${drive.version}${grew ? ', new blocks' : ''})`)
      return true
    } catch (err) {
      this._log('warn', `channel: no answer after ${Date.now() - started} ms - ` +
        `reading only what is already local (version ${drive.version})`)
      return false
    }
  }

  /**
   * Read one drive path, retrying until it replicates in.
   *
   * `drive.get` resolves null the moment a block is missing, so a single read
   * right after joining the topic always fails; the entry only appears once a
   * peer has handed over the index blocks.
   */
  async _read (drive, file, timeoutMs = ENTRY_TIMEOUT_MS) {
    const deadline = Date.now() + timeoutMs
    for (;;) {
      const raw = await withTimeout(
        drive.get(file).catch(() => null),
        Math.max(1000, deadline - Date.now()),
        `${file} did not arrive`
      ).catch(() => null)
      if (raw) return raw
      if (Date.now() >= deadline) return null
      await wait(500)
    }
  }

  /**
   * Every release the channel advertises, newest first.
   *
   * Reads the per-version manifests the publisher keeps beside the live one, so
   * an old build is still installable - and so a machine can say WHICH versions
   * its peers hold instead of only "there is an update".
   */
  async versions () {
    const drive = await this.attach(false)
    const caught = await this._catchUp(drive)
    const names = []
    // A directory that has not replicated yet reads as EMPTY, not as an error,
    // so an immediate answer would claim "no releases" - ask again while it
    // might still be on its way.
    const deadline = Date.now() + ENTRY_TIMEOUT_MS
    for (;;) {
      names.length = 0
      try {
        // readdir yields (it is not an array), so it must be drained before use.
        await withTimeout((async () => {
          for await (const entry of drive.readdir(VERSIONS_DIR)) {
            const name = typeof entry === 'string' ? entry : (entry && entry.name) || ''
            if (name) names.push(name)
          }
        })(), 15_000, 'the channel did not list its versions')
      } catch (err) {
        this._log('warn', `versions: ${err.message}`)
      }
      if (names.length || Date.now() >= deadline) break
      await wait(1000)
    }
    if (!names.length) {
      this._log('warn', `versions: nothing listed after ${ENTRY_TIMEOUT_MS / 1000} s ` +
        `(${this.connected()} peer(s) connected)`)
    }
    const seeded = this.readSeeded().versions
    const out = []
    for (const name of names) {
      if (!String(name).endsWith('.json')) continue
      const raw = await this._read(drive, `${VERSIONS_DIR}/${name}`, 20_000)
      if (!raw) continue
      let payload
      try {
        payload = verifyRelease(raw, this.signer).payload
      } catch (err) {
        this._log('warn', `versions: ${name} rejected: ${err.message}`)
        continue
      }
      out.push({
        version: payload.version,
        notes: payload.notes,
        publishedAt: payload.publishedAt,
        assets: assetsFor(payload, this.platform, this.arch)
          .map((a) => ({ name: a.name, size: a.size, kind: a.kind })),
        // "Held here" means the blocks are on this machine, so it can hand them
        // to somebody else. `running` is a different fact: this is the build
        // installed here. A 1.2.12 machine holding 1.2.13 is exactly the state
        // the bridge test needs.
        seeded: Object.prototype.hasOwnProperty.call(seeded, payload.version),
        running: this.version === payload.version
      })
    }
    out.sort((a, b) => compareVersions(b.version, a.version))
    // A listing served by a stale local copy is still useful, but calling it
    // "on the channel" hides that nobody answered - say which one it was. A
    // peer that joined while the listing was being read counts as live.
    const live = caught || this.connected() > 0
    this._log('info', `versions: ${out.length} release(s) ` + (live
      ? 'on the channel'
      : `known locally only, no peer answered (drive version ${drive.version})`))
    return out
  }

  /**
   * Does this store actually hold the newest kept release?
   *
   * The gate on reclaiming orphan blocks: a machine whose manifest arrived but
   * whose bytes did not (still downloading, or a reader that never pulled this
   * version) must never clear storage it might still need.
   */
  async _holdsNewest (drive, versions) {
    for (const version of versions) {
      for (const asset of await this._assetsOf(drive, version)) {
        if (await drive.has(asset.path).catch(() => false)) return true
      }
    }
    return false
  }

  /**
   * Keep the newest release and the build this machine runs; free the rest.
   *
   * Publishing used to only ever ADD: each release wrote another ~1.28 GB into
   * the drive's blob core, and each download or claim left its blocks in the
   * local corestore. Nothing removed the previous one, so a machine that
   * updated five times held five installers and the install folder under
   * %LOCALAPPDATA% grew until the disk was full.
   *
   * Two releases survive, never more: the newest one on the channel (the
   * publisher's whole reason for existing, and what a lagging peer pulls) and the
   * build THIS machine runs, so a copy that is one update behind can still hand
   * over what it is running. Everything older is history.
   *
   * Two things are freed here:
   *   * an older release's files - `drive.clear()` frees the blocks a dropped
   *     entry pointed at, `drive.del()` drops the entry (publisher only; a
   *     reader's drive is not writable);
   *   * the GAPS no kept release points at - blocks an aborted publish wrote and
   *     no entry ever named. They are unreachable, so nobody can ever ask for
   *     them again, and only clearing them gives the storage back.
   *
   * Never throws: retention is housekeeping and must not take a check, a
   * download or a publish down with it.
   */
  async prune () {
    try {
      const drive = await this.attach(false)
      if (!drive.blobs) return { dropped: [], kept: [], bytes: 0 }
      const names = []
      // A reader whose store has no local `versions` directory and cannot reach
      // the publisher blocks in readdir (it waits for the entry to replicate),
      // and prune runs BEFORE the daemon opens its control channel - so a quiet
      // moment on the network would stop the updater from ever answering. The
      // same read already has a timeout in versions(); give it one here too.
      try {
        await withTimeout((async () => {
          for await (const entry of drive.readdir(VERSIONS_DIR)) {
            const name = typeof entry === 'string' ? entry : (entry && entry.name) || ''
            if (name.endsWith('.json')) names.push(name.slice(0, -'.json'.length))
          }
        })(), 15_000, 'the channel did not list its versions')
      } catch (err) {
        this._log('warn', `prune: ${err.message}`)
        return { dropped: [], kept: [], bytes: 0 }
      }
      names.sort((a, b) => compareVersions(b, a))
      // Newest on the channel + the build this machine runs. A publisher has no
      // running build, so it keeps exactly the release it published last.
      // The running build is kept even after the owner drops it from the channel:
      // a copy that is one update behind still has to honour what it runs, and
      // wiping its own blocks would leave it seeding nothing at all.
      const kept = names.filter((name, index) => index === 0 || name === this.version)
      if (this.version && !kept.includes(this.version)) kept.push(this.version)
      const dropped = names.filter((name) => !kept.includes(name))
      const blobs = drive.blobs.core
      let droppedBytes = 0

      for (const version of dropped) {
        for (const asset of await this._assetsOf(drive, version)) {
          await drive.clear(asset.path).catch(() => {})
          if (drive.writable) await drive.del(asset.path).catch(() => {})
          droppedBytes += asset.size || 0
          this._log('info', `prune: ${version} ${asset.name} released`)
        }
        if (drive.writable) await drive.del(`${VERSIONS_DIR}/${version}.json`).catch(() => {})
      }
      // Bookkeeping follows the store: a version that is neither the newest nor
      // the running build must not stay advertised (catalog reads this file).
      const seeded = this.readSeeded()
      let changed = false
      for (const version of Object.keys(seeded.versions)) {
        if (!kept.includes(version)) {
          delete seeded.versions[version]
          changed = true
        }
      }
      if (changed) this._writeSeeded(seeded)

      // Gaps: block ranges no kept release names. BOUNDED by the lowest block a
      // kept release owns, and skipped entirely unless the newest release is
      // verified present locally. Those two rules are what make this safe on a
      // machine that has not caught up yet: a manifest that cannot be read
      // (yet) must never turn into "the whole channel is garbage".
      const ranges = await this._keptRanges(drive, kept)
      let cleared = 0
      const floor = ranges.length ? Math.min(...ranges.map((r) => r[0])) : 0
      if (floor > 0 && (await this._holdsNewest(drive, kept))) {
        for (const [start, end] of gaps(ranges.filter((r) => r[0] < floor), floor)) {
          await blobs.clear(start, end).catch(() => {})
          cleared += end - start
        }
      }

      // What was actually handed back here: the releases this machine dropped,
      // plus - on a WRITER, where compaction can rewrite the tree - the orphan
      // ranges below them. A reader's clear() only forgets blocks it never held
      // (its copy is sparse), so counting those ranges reported "25473.3 MB
      // freed" every ten minutes on a store that never changed size. The
      // number is read by the dialog and the publish CLI, so it says what it
      // means.
      let bytes = droppedBytes
      if (drive.writable) bytes += cleared * (drive.blobs.blockSize || 0)
      if (dropped.length || cleared) {
        // Clearing only TOMBSTONES the blocks; the store is rocksdb, so the
        // bytes come back when the ranges are merged. Without this the disk
        // stayed full while the channel reported the releases gone.
        await blobs.compact().catch(() => {})
        this._log('info', `prune: kept ${kept.join(', ') || 'nothing'}` +
          (dropped.length ? `, dropped ${dropped.join(', ')}` : '') +
          ` - ${(bytes / 1048576).toFixed(1)} MB freed`)
      }
      return { dropped, kept, bytes }
    } catch (err) {
      this._log('warn', `prune: ${err.message}`)
      return { dropped: [], kept: [], bytes: 0 }
    }
  }

  /** The assets one version's manifest lists, or [] when it cannot be read. */
  async _assetsOf (drive, version) {
    const raw = await drive.get(`${VERSIONS_DIR}/${version}.json`).catch(() => null)
    if (!raw) return []
    try {
      return verifyRelease(raw, this.signer).payload.assets
    } catch (err) {
      this._log('warn', `prune: ${version} manifest: ${err.message}`)
      return []
    }
  }

  /** Blob block ranges the given versions still point at. */
  async _keptRanges (drive, versions) {
    const ranges = []
    for (const version of versions) {
      for (const asset of await this._assetsOf(drive, version)) {
        const node = await drive.entry(asset.path).catch(() => null)
        const blob = node && node.value && node.value.blob
        if (blob) ranges.push([blob.blockOffset, blob.blockOffset + blob.blockLength])
      }
    }
    return ranges
  }

  /** Install-ready info for ONE version, read from its own manifest. */
  async releaseInfo (version) {
    const drive = await this.attach(false)
    await this._catchUp(drive)
    const raw = await this._read(drive, `${VERSIONS_DIR}/${version}.json`, ENTRY_TIMEOUT_MS)
    if (!raw) {
      // A peer in the room that does not have it means the release was never
      // published; nobody in the room means this copy may simply be behind.
      throw new Error(this.connected() > 0
        ? `Release ${version} is not in this channel`
        : `Release ${version} is not held here and nobody answered: this machine is at ` +
          `drive version ${drive.version}`)
    }
    const { payload, signer } = verifyRelease(raw, this.signer)
    const assets = assetsFor(payload, this.platform, this.arch)
    if (assets.length === 0) {
      throw new Error(`Release ${payload.version} has no build for ${this.platform}-${this.arch}`)
    }
    return {
      app: payload.app,
      version: payload.version,
      notes: payload.notes,
      publishedAt: payload.publishedAt,
      signer,
      assets,
      peers: this.connected()
    }
  }

  /**
   * Pull the blocks of ONE version into this corestore, keeping no file.
   *
   * An install that arrived as a copied MSI carries the channel descriptor but
   * no release blocks, so it could not hand its own version to anyone until it
   * happened to download a release it does not need. This claims the version
   * this machine already runs: the blocks land here and stay, the bytes are
   * never materialised, and `seeded.json` records it so the heartbeat says
   * "this machine can seed <version>".
   *
   * Integrity comes from hypercore (every block is verified against its hash
   * on arrival) plus `drive.has()`, which only answers true when EVERY block of
   * the file is local. No file is written, so the manifest's sha256 - which
   * guards an INSTALL - has nothing to check here.
   */
  async claim (version) {
    const drive = await this.attach(false)
    const want = String(version)
    if (Object.prototype.hasOwnProperty.call(this.readSeeded().versions, want)) {
      this._log('info', `claim: ${want} is already seeded here - nothing to pull`)
      return { version: want, claimed: true, alreadySeeded: true, files: [], bytes: 0 }
    }

    const info = await this.releaseInfo(want)
    const megabytes = info.assets.reduce((sum, a) => sum + (a.size || 0), 0) / 1048576
    this._log('info', `claim: pulling ${want} (${megabytes.toFixed(1)} MB) so this machine can seed it ` +
      `- ${this.connected()} peer(s) connected`)
    let bytes = 0
    // A seeder nobody can read the index from is not a seeder: take the small
    // files first, so a machine that only ever claimed this version can still
    // answer "what does the channel offer".
    for (const file of [`${VERSIONS_DIR}/${want}.json`, MANIFEST_FILE]) {
      try {
        const transfer = drive.download(file, { wait: true })
        await withTimeout(transfer.done(), ENTRY_TIMEOUT_MS, `${file} did not arrive`)
      } catch (err) {
        this._log('warn', `claim: ${file} not pulled (${err.message})`)
      }
    }
    for (const asset of info.assets) {
      const started = Date.now()
      // The directory entry itself has to replicate before its blocks can be
      // asked for, and `download([])` on a missing entry silently downloads
      // NOTHING - so wait for the entry first and refuse an empty one.
      const entry = await withTimeout(
        drive.entry(asset.path, { wait: true }).catch(() => null),
        ENTRY_TIMEOUT_MS,
        `${asset.name}: the channel did not list this file`
      )
      if (!entry || !entry.value || !entry.value.blob) {
        throw new Error(`${want}: the channel does not hold ${asset.name} (${asset.path})`)
      }
      const transfer = drive.download(asset.path, { wait: true })
      await withTimeout(
        transfer.done(),
        DOWNLOAD_TIMEOUT_MS,
        `${asset.name} stalled - no peer is serving ${want}`
      )
      if (!(await drive.has(asset.path))) {
        throw new Error(`${asset.name}: blocks are still missing after the transfer`)
      }
      bytes += asset.size || 0
      this._log('info', `claim: ${asset.name} (${((asset.size || 0) / 1048576).toFixed(1)} MB) held in ` +
        `${((Date.now() - started) / 1000).toFixed(1)} s`)
      if (this.onProgress) this.onProgress({ name: asset.name, received: asset.size, total: asset.size })
    }

    this.recordSeeded(want, info.assets)
    this._log('info', `claim: ${want} is seeded here (${(bytes / 1048576).toFixed(1)} MB)`)
    return {
      version: want,
      claimed: true,
      alreadySeeded: false,
      bytes,
      files: info.assets.map((a) => ({ name: a.name, size: a.size }))
    }
  }

  /**
   * Download one release's files for this platform into `dir`.
   *
   * Every file is hashed and refused when it does not match the signed manifest,
   * so a peer serving different bytes cannot become an install. The blocks stay
   * in this corestore: this machine is a seeder from now on.
   *
   * Each asset is read WHOLE (`drive.get`) instead of streamed: streaming a
   * multi-asset release under bare stalled on the second file (the last chunk
   * never arrived, so the promise never resolved while the bytes on disk looked
   * complete). A release is a handful of large files pulled once per update, so
   * one read per file is both simpler and reliable, and it is still bounded by
   * `withTimeout` so a dead swarm fails loudly instead of hanging.
   */
  async download (info, dir) {
    const drive = await this.attach(false)
    fs.mkdirSync(dir, { recursive: true })
    const files = []
    this._log('info', `download: ${info.version} - ${info.assets.length} file(s) from ` +
      `${this.connected()} peer(s)`)
    for (const asset of info.assets) {
      const dest = path.join(dir, asset.name)
      const tmp = `${dest}.part`
      const started = Date.now()
      this._log('info', `download: ${asset.name} (${(asset.size / 1048576).toFixed(1)} MB) requested`)
      const buf = await withTimeout(
        drive.get(asset.path),
        DOWNLOAD_TIMEOUT_MS,
        `${asset.name} stalled - no peer is serving it`
      )
      if (!buf) throw new Error(`${asset.name}: the channel does not hold this file`)
      if (buf.byteLength !== asset.size) {
        throw new Error(`${asset.name}: got ${buf.byteLength} of ${asset.size} bytes - the channel holds a different file ` +
          `(asset ${asset.path})`)
      }
      const sha256 = crypto.createHash('sha256').update(buf).digest('hex')
      if (sha256 !== asset.sha256) {
        throw new Error(`${asset.name}: checksum mismatch (${sha256.slice(0, 12)}... vs ${asset.sha256.slice(0, 12)}...)`)
      }
      fs.writeFileSync(tmp, buf)
      fs.rmSync(dest, { force: true })
      fs.renameSync(tmp, dest)
      this._log('info', `download: ${asset.name} done in ${((Date.now() - started) / 1000).toFixed(1)} s, sha256 ok`)
      if (this.onProgress) this.onProgress({ name: asset.name, received: buf.byteLength, total: asset.size })
      files.push({ name: asset.name, kind: asset.kind, path: dest, size: buf.byteLength, sha256 })
    }
    // The blocks are in this corestore now: this machine is a seeder for this
    // version from here on, and the UI can say so.
    this.recordSeeded(info.version, files)
    this._log('info', `download: ${info.version} complete - this machine can seed it`)
    return files
  }

  /**
   * The next version above everything this channel already holds.
   *
   * Read from the drive the publisher owns, so it is immediate and it can never
   * pick a number that is already published.
   */
  async _nextVersion (drive) {
    let best = this.version || '0.0.0'
    try {
      for await (const entry of drive.readdir(VERSIONS_DIR)) {
        const name = typeof entry === 'string' ? entry : (entry && entry.name) || ''
        const version = name.replace(/\.json$/, '')
        if (version && compareVersions(version, best) > 0) best = version
      }
    } catch (err) {
      this._log('warn', `publish: could not read the version history (${err.message})`)
    }
    return nextPatch(best)
  }

  /**
   * Store a build in the channel and sign its manifest. Owner only.
   *
   * `files` is `[{platform, arch, kind, name, src}]`; the digests recorded are the
   * ones measured while the bytes were written here, so a caller cannot advertise
   * a file it did not send.
   */
  async publish (input) {
    const drive = await this.attach(true)
    if (drive.writable === false) throw new Error('This peer does not own the release channel')

    // "next" = publish the staged files under a number the channel does not
    // have yet. That is the whole point of the test path: a build is slow, but
    // proving that peers receive a release and move bytes is not. The channel's
    // own history decides the number, because a number taken from version.py
    // only moves when a build runs - publish twice and every peer would answer
    // "current" and look broken.
    if (String(input.version) === 'next') {
      input.version = await this._nextVersion(drive)
      this._log('info', `publish: next version above this channel is ${input.version}`)
    }

    const assets = []
    for (const entry of input.files) {
      // Version in the path: a re-publish must NEVER overwrite the bytes an
      // older release's manifest points at, or a peer pairing manifest@N with
      // assets@N+1 reports "the channel holds a different file" forever.
      const repoPath = this._assetPath(input.version, entry.name)
      const measured = measuredBuffer(entry.src, (sent) => {
        if (this.onProgress) this.onProgress({ name: entry.name, received: sent, total: entry.total || sent })
      })
      const { size, sha256 } = measured.digest()
      if (size === 0) throw new Error(`${entry.name} is empty`)
      await drive.put(repoPath, measured.buf)
      this._log('info', `publish: ${repoPath} stored (${(size / 1048576).toFixed(1)} MB)`)
      assets.push({
        platform: entry.platform,
        arch: entry.arch,
        kind: entry.kind || 'installer',
        path: repoPath,
        name: entry.name,
        size,
        sha256
      })
    }

    const payload = {
      app: this.app,
      version: input.version,
      notes: input.notes || '',
      publishedAt: Date.now(),
      assets
    }
    const keyPair = await this.publisherKeyPair()
    const signed = signRelease(keyPair, payload)
    const bytes = Buffer.from(JSON.stringify(signed, null, '\t') + '\n', 'utf8')
    await drive.put(MANIFEST_FILE, bytes)
    // One snapshot per version beside the live manifest, so the channel keeps a
    // history of what it published instead of only the latest.
    await drive
      .put(`${VERSIONS_DIR}/${input.version}.json`, bytes)
      .catch(() => {})

    // The publisher holds these blocks too, so it is the first seeder.
    this.recordSeeded(input.version, assets)
    this._log('info', `publish: ${input.version} signed and on the channel ` +
      `(${assets.length} file(s), ${this.connected()} peer(s) connected)`)

    this.signer = b4a.toString(keyPair.publicKey, 'hex')
    const info = await this.check(input.version)
    return {
      driveKey: this.driveKey,
      signer: this.signer,
      version: payload.version,
      assets: payload.assets,
      status: info.status
    }
  }

  async close () {
    // The discovery watcher stops with this flag: a pending wait() must not
    // re-arm it after the swarm is gone.
    this.discovery = null
    this.appDiscovery = null
    if (this._catalogTimer) {
      clearInterval(this._catalogTimer)
      this._catalogTimer = null
    }
    this._channels.clear()
    this.remotes.clear()
    for (const resource of [this.drive, this.swarm]) {
      if (!resource) continue
      try {
        await resource.close()
      } catch (err) {
        // A peer going away mid-close is normal.
      }
    }
    this.drive = null
    this.swarm = null
    if (this.store) {
      try {
        await this.store.close()
      } catch (err) {}
      this.store = null
    }
  }
}

module.exports = { ReleasePeer, MANIFEST_FILE, ASSETS_DIR, VERSIONS_DIR, gaps }
