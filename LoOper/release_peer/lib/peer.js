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
const { Pool } = require('./pool')
const { Blobs } = require('./blobs')
const { Library } = require('./library')
const { ModelRegistry } = require('./models')
const { staleReplicaReason } = require('./stale')
const { sha256File } = require('./seed')
const {
  MAX_MANIFEST,
  signRelease,
  verifyRelease,
  compareVersions,
  nextPatch,
  assetsFor
} = require('./manifest')

const MANIFEST_FILE = '/release/channel.json'
const VERSIONS_DIR = '/release/versions'
// Robocopy copies and never deletes, so a staged tree also carries the names
// this release DROPS: one relative path per line, deleted before the copy.
const REMOVED_FILE = '_removed.txt'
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
 * Every file under `dir`, as publish entries with `/`-separated names.
 *
 * An Arrow install is the build tree copied verbatim, so a directory walk IS
 * the release: names are relative to its root, which is where an update writes
 * them back to.
 */
function walkTree (dir) {
  const out = []
  const visit = (base) => {
    let names = []
    try {
      names = fs.readdirSync(base)
    } catch (err) {
      return
    }
    for (const name of names) {
      const full = path.join(base, name)
      let stat
      try {
        stat = fs.statSync(full)
      } catch (err) {
        continue
      }
      if (stat.isDirectory()) visit(full)
      else if (stat.isFile()) out.push({ name: path.relative(dir, full).split(path.sep).join('/'), src: full })
    }
  }
  visit(dir)
  out.sort((a, b) => (a.name < b.name ? -1 : 1))
  return out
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
    // The app tree this machine RUNS. An update replaces files here, and this
    // is where every byte the file channel hands out is read from - so an
    // install that arrived as a zip seeds the release it holds, with no pull
    // and no blocks of its own.
    this.installDir = options.installDir || ''
    // Discovery bootstrap: null = the public DHT node list (what the app uses),
    // or one {host, port} entry pinned by the caller. The test suite runs its
    // own DHT, so two peers on one machine do not need the internet to find
    // each other.
    this.bootstrap = options.bootstrap || null
    this._manifestAssets = null
    this._manifestTag = ''
    this._servableMap = null
    this._servableAt = ''
    this._seededData = null
    this._seededDirty = false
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
    // The compute pool's control plane: one more protomux channel on every
    // socket, created in open() once this peer's key exists (see lib/pool.js).
    this.pool = null
    // The public chain library: signed chain records gossiped on one more
    // protomux channel, bytes served by the blob channel (see lib/library.js).
    this.library = null
    // Decentralized model distribution: signed model records gossip on one
    // more protomux channel, bytes ride the blob channel, and seeding is
    // IN-PLACE from AI/models - the file on disk is the seeder (see lib/models.js).
    this.models = null
  }

  /** One diagnostic line to the parent process.  Never throws. */
  _log (level, message) {
    if (!this.onLog) return
    try {
      this.onLog({ level, message: String(message) })
    } catch (err) {}
  }

  _seededPath () {
    return path.join(this.root, SEEDED_FILE)
  }

  /**
   * What this machine can hand over.
   *
   * The bytes never enter the drive: the signed manifest is a file LIST, and
   * every install serves the files it holds by sha256 on the file channel. This
   * index is what makes that possible - name -> {size, mtimeMs, sha256, file} -
   * so a check compares records instead of re-hashing 5 GB, and `_servable()`
   * turns it into the sha256 -> path map the channel answers from.
   */
  readSeeded () {
    try {
      const data = JSON.parse(fs.readFileSync(this._seededPath(), 'utf8'))
      if (!data || typeof data !== 'object') return { files: {}, versions: {} }
      return { files: data.files || {}, versions: data.versions || {} }
    } catch (err) {
      return { files: {}, versions: {} }
    }
  }

  _seeded () {
    if (!this._seededData) this._seededData = this.readSeeded()
    return this._seededData
  }

  _writeSeeded (data) {
    try {
      fs.writeFileSync(this._seededPath(), JSON.stringify(data) + '\n')
    } catch (err) {
      this._log('warn', `could not write ${SEEDED_FILE}: ${err.message}`)
    }
  }

  _flushSeeded () {
    if (!this._seededDirty) return
    this._seededDirty = false
    this._writeSeeded(this._seeded())
  }

  /** Where a release file name lives in the install tree. */
  _installPath (name) {
    return path.join(this.installDir || '', ...String(name || '').split('/'))
  }

  _present (file) {
    try {
      return fs.statSync(file).isFile()
    } catch (err) {
      return false
    }
  }

  /**
   * The sha256 of a file on this disk, remembered per size+mtime.
   *
   * Hashing the whole install once is the price of knowing what this machine
   * can serve; remembering (size, mtime) turns every later check into a map
   * lookup, and an update is the only thing that changes either.
   */
  _localSha (name, file) {
    let stat
    try {
      stat = fs.statSync(file)
      if (!stat.isFile()) return ''
    } catch (err) {
      return ''
    }
    const known = this._seeded().files[name]
    if (known && known.size === stat.size && known.mtimeMs === stat.mtimeMs) return known.sha256
    let sha256 = ''
    try {
      sha256 = sha256File(file)
    } catch (err) {
      return ''
    }
    this._seeded().files[name] = { size: stat.size, mtimeMs: stat.mtimeMs, sha256, file }
    this._seededDirty = true
    return sha256
  }

  /**
   * sha256 -> the file holding those bytes, for the channel that serves them.
   *
   * Built from the manifest this machine last read plus what is on its disk, so
   * the answer is "what this install already has", never a download. Rebuilt
   * only when the manifest changes.
   */
  _servable () {
    if (this._servableMap && this._servableAt === this._manifestTag) return this._servableMap
    const map = new Map()
    const known = this._seeded().files
    for (const asset of this._manifestAssets || []) {
      const entry = known[asset.name]
      if (entry && entry.sha256 === asset.sha256 && entry.file && this._present(entry.file)) {
        map.set(asset.sha256, entry.file)
        continue
      }
      const file = this._installPath(asset.name)
      if (!this.installDir) continue
      try {
        if (!fs.statSync(file).isFile() || fs.statSync(file).size !== asset.size) continue
      } catch (err) {
        continue
      }
      map.set(asset.sha256, file)
    }
    this._servableMap = map
    this._servableAt = this._manifestTag
    return map
  }

  _seedPathFor (sha256) {
    return this._servable().get(String(sha256 || '').toLowerCase()) || null
  }

  /**
   * Does this machine hold every file of a release, right now?
   *
   * Cheap on purpose: the catalog answers with it on every connection, so it
   * compares the index and the file sizes on disk and never hashes. A receiver
   * verifies each chunk's sha256 anyway, so a wrong answer costs a retry, not a
   * corrupt install.
   */
  _hasAll (assets) {
    const cacheable = assets === this._manifestAssets
    if (cacheable && this._completeAt === this._manifestTag) return this._complete
    const known = this._seeded().files
    let ok = (assets || []).length > 0
    for (const asset of assets || []) {
      const entry = known[asset.name]
      const file = (entry && entry.file) || this._installPath(asset.name)
      let size = -1
      try {
        size = fs.statSync(file).size
      } catch (err) {
        ok = false
        break
      }
      if (size !== asset.size) {
        ok = false
        break
      }
    }
    if (cacheable) {
      this._complete = ok
      this._completeAt = this._manifestTag
    }
    return ok
  }

  /** Remember which release's file list this machine has synced. */
  _noteVersion (version, complete) {
    this._seeded().versions[String(version)] = { at: Date.now(), complete: !!complete }
    this._seededDirty = true
  }

  /** Accept a manifest as the one this peer talks about from now on. */
  _useManifest (payload) {
    this._manifestAssets = assetsFor(payload, this.platform, this.arch)
    this._manifestVersion = payload.version
    this._manifestTag = `${payload.version}:${payload.publishedAt}`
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

    this.swarm = new Hyperswarm({ keyPair: this.keyPair, bootstrap: this.bootstrap || undefined })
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
      this._attachPool(connection)
      if (this.blobs) this.blobs.attach(connection)
      if (this.library) this.library.attach(connection)
      if (this.models) this.models.attach(connection)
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
          // Same fact for the pool: the socket closing un-counts the peer even
          // when protomux never fires the channel's own close.
          if (this.pool && connection._poolChannel) this.pool.forget(connection._poolChannel._poolRemote)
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
    // Introductions, pings and capacity ride the same sockets.  Nothing is
    // routed to the pool yet - this is the connection baseline.
    this.pool = new Pool({
      selfKey: this.selfKey,
      app: this.app,
      platform: this.platform,
      arch: this.arch,
      version: this.version,
      log: (level, message) => this._log(level, message)
    })
    this.pool.start()
    // The public chain library: signed records gossip on their own channel;
    // the chain BYTES ride the blob channel below, so the library resolve hook
    // is chained behind the release files (a sha256 is a sha256, whoever holds
    // it is a valid source).
    this.library = new Library({
      root: this.root,
      selfKey: this.selfKey,
      keyPair: this.keyPair,
      app: this.app,
      platform: this.platform,
      arch: this.arch,
      version: this.version,
      log: (level, message) => this._log(level, message)
    })
    // The decentralized model registry: same shape as the library, but
    // publish() seeds IN PLACE - a GGUF is gigabytes and already sits in
    // AI/models, so the absolute path is kept as a local source hint instead
    // of copying the bytes into a blob store (see lib/models.js).
    this.models = new ModelRegistry({
      root: this.root,
      selfKey: this.selfKey,
      keyPair: this.keyPair,
      app: this.app,
      platform: this.platform,
      arch: this.arch,
      version: this.version,
      log: (level, message) => this._log(level, message)
    })
    // Release bytes by hash: one more channel on the same socket, and the only
    // way an install that never held drive blocks can serve its own copy.
    // The resolve chain is release files -> library chains -> model registry:
    // a sha256 is a sha256, whoever holds it is a valid source.
    this.blobs = new Blobs({
      selfKey: this.selfKey,
      resolve: (sha256) => this._seedPathFor(sha256) ||
        (this.library ? this.library.resolve(sha256) : null) ||
        (this.models ? this.models.resolve(sha256) : null),
      log: (level, message) => this._log(level, message)
    })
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
    // EVERY version this machine can still serve, not only the build it runs.
    //
    // The manifest is the file list and the install tree holds the bytes, so
    // "holds 1.2.42" means every file it names is on this disk - a zip install
    // qualifies the moment its manifest arrives, which is the whole point.
    // Names are NOT advertised: a release is tens of thousands of files, and
    // the catalog travels on every connection.
    const versions = []
    const known = this._seeded().versions || {}
    if (this._manifestAssets && this._hasAll(this._manifestAssets) && this._manifestVersion) {
      const assets = this._manifestAssets
      versions.push({
        version: this._manifestVersion,
        files: assets.length,
        size: assets.reduce((total, a) => total + (a.size || 0), 0),
        running: this.version === this._manifestVersion
      })
    }
    for (const [version, entry] of Object.entries(known)) {
      if (!entry || !entry.complete) continue
      if (versions.some((v) => v.version === version)) continue
      versions.push({ version, files: 0, size: 0, running: this.version === version })
    }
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

  /**
   * Pool announcement: what this machine offers, and whether it says so.
   *
   * Idempotent - the app may send it at launch and on every toggle change.
   * Turning it off drops the channels (nothing announced, nothing seen); new
   * connections get no pool channel while it stays off.
   */
  setPoolConfig ({ enabled = true, capacity = null } = {}) {
    if (!this.pool) return null
    if (capacity) this.pool.setCapacity(capacity)
    this.pool.setEnabled(enabled)
    // Turning it back on must reach the peers already in the room, not only
    // the ones that connect after the toggle.
    if (enabled && this.swarm && this.swarm.connections) {
      for (const connection of this.swarm.connections) this.pool.attach(connection)
    }
    // A capacity change is sent NOW, not on the next 10 s beat: the dialog
    // just changed what this machine offers.
    this.pool.broadcastNow()
    return this.poolSnapshot()
  }

  poolSnapshot () {
    if (!this.pool) {
      return { enabled: false, self: null, peers: [], totals: { machines: 0, cores: 0, ramMb: 0, gpu: 0, models: 0 } }
    }
    return this.pool.snapshot()
  }

  /** One pool channel per connection: same pairing rule as the catalog. */
  _attachPool (connection) {
    if (this.pool) this.pool.attach(connection)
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

    let raw
    try {
      raw = await this._readManifest(drive, !reachable)
    } catch (err) {
      // A manifest that cannot be read is either a quiet channel or a replica
      // that can never answer again. Only the second one is worth acting on.
      await this._failIfStale(drive)
      throw err
    }
    const { payload, signer } = verifyRelease(raw, this.signer)
    this._useManifest(payload)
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

  /** The blob the live manifest entry points at, or null while unknown. */
  async _manifestBlob (drive) {
    const entry = await drive.entry(MANIFEST_FILE, { wait: false }).catch(() => null)
    return entry && entry.value && entry.value.blob ? entry.value.blob : null
  }

  /**
   * Throw ARROW_REPLICA_STALE when this store can never answer again.
   *
   * Called only after the manifest read actually failed, so a store that is
   * simply still syncing is retried by the caller instead of wiped. The
   * replacement itself belongs to the driver (it owns the directory); the
   * error code is how it learns to do it.
   */
  async _failIfStale (drive) {
    const stale = staleReplicaReason({
      writable: drive.writable,
      blobBlock: await this._manifestBlob(drive),
      blobHead: drive.blobs && drive.blobs.core ? drive.blobs.core.length : 0,
      peers: this.connected()
    })
    if (!stale) return
    const err = new Error(`This machine's release replica is unusable (${stale}) - ` +
      'it is rebuilt and the channel re-synced on the next start')
    err.code = 'ARROW_REPLICA_STALE'
    this._log('error', err.message)
    throw err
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
      const assets = assetsFor(payload, this.platform, this.arch)
      out.push({
        version: payload.version,
        notes: payload.notes,
        publishedAt: payload.publishedAt,
        files: assets.length,
        bytes: assets.reduce((total, a) => total + (a.size || 0), 0),
        // "Held here" means every file the manifest names is on this disk, so
        // this machine can hand those bytes over. `running` is a different
        // fact: this is the build installed here.
        seeded: this._hasAll(assets),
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
   * Keep the newest release and the build this machine runs; drop the rest.
   *
   * The channel now carries only manifests - the bytes stay in each install
   * tree - so a dropped release costs one small entry, and compaction is what
   * reclaims the payload blocks a store still holds from before that changed.
   *
   * Two releases survive, never more: the newest on the channel (what a lagging
   * peer pulls) and the build THIS machine runs.
   *
   * Never throws: retention is housekeeping and must not take a check, a
   * download or a publish down with it.
   */
  async prune () {
    try {
      // The channel carries manifests and nothing else now, so retention is
      // purely local bookkeeping: which releases this machine still claims to
      // serve. Reading the drive to decide that was wrong twice over - a write
      // that has not reached readdir() yet looked like "the newest is older" -
      // and the manifests themselves are small enough to keep as history.
      const data = this._seeded()
      const known = Object.keys(data.versions)
      if (known.length === 0) return { dropped: [], kept: [], bytes: 0 }
      known.sort((a, b) => compareVersions(b, a))
      const newest = this._manifestVersion || known[0]
      const kept = [newest]
      if (this.version && this.version !== newest) kept.push(this.version)
      const dropped = known.filter((version) => !kept.includes(version))
      for (const version of dropped) delete data.versions[version]
      if (dropped.length) {
        this._seededDirty = true
        this._flushSeeded()
        this._log('info', `prune: kept ${kept.join(', ')}, dropped ${dropped.join(', ')}`)
      }
      return { dropped, kept, bytes: 0 }
    } catch (err) {
      this._log('warn', `prune: ${err.message}`)
      return { dropped: [], kept: [], bytes: 0 }
    }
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
   * Make this machine able to serve one release it does not fully hold.
   *
   * Seeding is no longer a separate act: an install serves every file it has,
   * by hash, as soon as it reads the manifest. "Claiming" is therefore just
   * "fetch whatever is missing", which is what download() already does.
   */
  async claim (version) {
    const want = String(version)
    const info = await this.releaseInfo(want)
    const dest = path.join(this.root, 'claim', want)
    const result = await this.download(info, dest)
    if (!result.staged) {
      this._log('info', `claim: ${want} is already fully held here - nothing to pull`)
    }
    return {
      version: want,
      claimed: true,
      alreadySeeded: result.staged === 0,
      bytes: result.bytes,
      files: result.files.map((f) => ({ name: f.name, size: f.size }))
    }
  }

  /**
   * Files this install holds that the release being downloaded no longer ships.
   *
   * Only names from a PUBLISHED manifest can be on this list - the running
   * release's own manifest plus what this peer pulled - so a model, a log or
   * anything else the user put in the install dir can never be deleted by it.
   */
  async _removedBetween (assets) {
    const keep = new Set((assets || []).map((asset) => asset.name))
    const old = new Set(Object.keys(this._seeded().files))
    for (const version of [this.version, this._manifestVersion]) {
      if (!version) continue
      try {
        const info = await this.releaseInfo(version)
        for (const asset of info.assets) old.add(asset.name)
      } catch (err) {} // never published from here: nothing to go on
    }
    return [...old].filter((name) => !keep.has(name)).sort()
  }

  /**
   * Bring this machine up to one release, moving only what it lacks.
   *
   * The manifest is the list, the install tree is the comparison: a file whose
   * sha256 already sits here is NOT transferred (an update moves the build's
   * delta, not 5.5 GB), and every file that does arrive is verified against
   * the signed sha256 before it is written. What lands in `dir` is therefore
   * exactly the set of files to replace.
   */
  async download (info, dir) {
    fs.mkdirSync(dir, { recursive: true })
    const assets = info.assets || []
    if (!this.blobs || this.blobs.channels.size === 0) {
      throw new Error(`No peer is serving ${info.version} - nobody in the room holds its files`)
    }
    const total = assets.reduce((sum, a) => sum + (a.size || 0), 0)
    const files = []
    const missing = []
    for (const asset of assets) {
      // No install tree (a bare publisher) means nothing is "already here":
      // comparing against a relative path would read the peer's own cwd.
      const local = this.installDir ? this._installPath(asset.name) : ''
      if (local && this._localSha(asset.name, local) === asset.sha256) {
        files.push({ name: asset.name, kind: asset.kind, file: local, size: asset.size, sha256: asset.sha256 })
      } else {
        missing.push(asset)
      }
    }
    this._flushSeeded()
    // The swap script cannot work these out: it copies a tree. What the new
    // release drops travels with the tree, in backslashes because it is read
    // by a batch file.
    const removed = await this._removedBetween(assets)
    const listFile = path.join(dir, REMOVED_FILE)
    if (removed.length) {
      fs.writeFileSync(listFile, removed.map((name) => name.split('/').join('\\')).join('\n') + '\n')
      this._log('info', `download: ${removed.length} file(s) this build drops will be deleted`)
    } else {
      try { fs.unlinkSync(listFile) } catch (err) {}
    }
    const moving = missing.reduce((sum, a) => sum + (a.size || 0), 0)
    this._log('info', `download: ${info.version} - ${files.length} file(s) already here, ` +
      `${missing.length} to move (${(moving / 1048576).toFixed(1)} MB of ` +
      `${(total / 1048576).toFixed(1)} MB) from ${this.connected()} peer(s)`)
    let staged = 0
    let bytes = 0
    for (const asset of missing) {
      const dest = path.join(dir, ...String(asset.name).split('/'))
      fs.mkdirSync(path.dirname(dest), { recursive: true })
      const started = Date.now()
      const got = await withTimeout(
        this.blobs.fetch(asset.sha256, asset.size, dest, {
          onProgress: (progress) => { if (this.onProgress) this.onProgress(progress) }
        }),
        DOWNLOAD_TIMEOUT_MS,
        `${asset.name} stalled - no peer served it`
      )
      const stat = fs.statSync(dest)
      this._seeded().files[asset.name] = { size: stat.size, mtimeMs: stat.mtimeMs, sha256: got.sha256, file: dest }
      this._seededDirty = true
      staged++
      bytes += asset.size || 0
      if (staged % 25 === 0 || staged === missing.length) {
        this._log('info', `download: ${staged}/${missing.length} file(s) moved ` +
          `(${asset.name}, ${((Date.now() - started) / 1000).toFixed(1)} s)`)
      }
      files.push({ name: asset.name, kind: asset.kind, file: dest, size: asset.size, sha256: got.sha256, staged: true })
    }
    // The manifest now describes what this machine holds, both installed and
    // staged, so the very next request can be served from here.
    this._manifestAssets = assets
    this._manifestVersion = info.version
    this._manifestTag = `${info.version}:${info.publishedAt}`
    this._completeAt = ''
    this._servableAt = ''
    this._noteVersion(info.version, this._hasAll(assets))
    this._flushSeeded()
    this._log('info', `download: ${info.version} ${staged ? 'ready' : 'already complete'} - ` +
      `${(bytes / 1048576).toFixed(1)} MB moved`)
    return { version: info.version, files, dir, staged, bytes, removed }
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

    const entries = input.dir ? walkTree(input.dir) : []
    for (const file of input.files || []) entries.push(file)
    if (!entries.length) throw new Error('nothing to publish')

    const assets = []
    let bytes = 0
    let skipped = 0
    for (const entry of entries) {
      let stat
      try {
        stat = fs.statSync(entry.src)
      } catch (err) {
        throw new Error(`${entry.name}: ${err.message}`)
      }
      if (!stat.isFile()) continue
      // A model is not part of a build: it is fetched once by the app on the
      // machine that needs it, and shipping it would put gigabytes into every
      // manifest for a file that never changes.
      if (stat.size >= 2147483648) { skipped++; continue }
      const sha256 = sha256File(entry.src)
      assets.push({
        platform: entry.platform || this.platform,
        arch: entry.arch || this.arch,
        kind: entry.kind || 'file',
        name: entry.name,
        size: stat.size,
        sha256
      })
      // The publisher holds these bytes where it just read them, so it is the
      // first seeder - no copy into the drive, no copy anywhere.
      this._seeded().files[entry.name] = { size: stat.size, mtimeMs: stat.mtimeMs, sha256, file: entry.src }
      bytes += stat.size
      if (assets.length % 5000 === 0) this._log('info', `publish: hashed ${assets.length} file(s)`)
    }
    if (!assets.length) throw new Error('nothing to publish after hashing')
    this._log('info', `publish: ${assets.length} file(s), ${(bytes / 1048576).toFixed(1)} MB` +
      (skipped ? ` (${skipped} model(s) left out)` : ''))

    const payload = {
      app: this.app,
      version: input.version,
      notes: input.notes || '',
      publishedAt: Date.now(),
      assets
    }
    const keyPair = await this.publisherKeyPair()
    const signed = signRelease(keyPair, payload)
    const body = JSON.stringify(signed, null, '\t') + '\n'
    if (body.length > MAX_MANIFEST) {
      throw new Error(`the file list is ${(body.length / 1048576).toFixed(1)} MB - more than a ` +
        'manifest can carry; publish fewer files (no models, no logs)')
    }
    const manifest = Buffer.from(body, 'utf8')
    await drive.put(MANIFEST_FILE, manifest)
    // One snapshot per version beside the live manifest, so the channel keeps a
    // history of what it published instead of only the latest.
    await drive.put(`${VERSIONS_DIR}/${input.version}.json`, manifest).catch(() => {})

    this._useManifest(payload)
    this._completeAt = ''
    this._servableAt = ''
    this._noteVersion(payload.version, this._hasAll(this._manifestAssets))
    this._flushSeeded()
    this._log('info', `publish: ${input.version} signed and on the channel ` +
      `(${assets.length} file(s), ${this.connected()} peer(s) connected)`)

    this.signer = b4a.toString(keyPair.publicKey, 'hex')
    const info = await this.check(this.version || payload.version)
    return {
      driveKey: this.driveKey,
      signer: this.signer,
      version: payload.version,
      assets: payload.assets.length,
      bytes,
      seeding: this._hasAll(this._manifestAssets),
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
    if (this.blobs) {
      this.blobs.close()
      this.blobs = null
    }
    this._channels.clear()
    this.remotes.clear()
    if (this.pool) {
      this.pool.close()
      this.pool = null
    }
    if (this.library) {
      this.library.close()
      this.library = null
    }
    if (this.models) {
      this.models.close()
      this.models = null
    }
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

module.exports = { ReleasePeer, MANIFEST_FILE, VERSIONS_DIR, gaps, walkTree }
