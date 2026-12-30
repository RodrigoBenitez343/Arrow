// Release peer control loop.
//
// One process, one line of JSON in, one line of JSON out — the same shape the
// Agent Mode sidecar uses, so the Python side talks to it the same way.
//
//   bare main.js --root <data dir> --channel <channel.json> [--publish]
//
// Commands (stdin, one JSON object per line):
//   {"id":1,"cmd":"check","version":"1.2.0"}
//   {"id":2,"cmd":"download","dir":"C:/.../1.2.0"}       (after a check found one)
//   {"id":3,"cmd":"claim","version":"1.2.9"}            (seed what this machine runs)
//   {"id":4,"cmd":"publish","version":"1.2.0","notes":"...","files":[...]}
//   {"id":5,"cmd":"status"}
//   {"id":6,"cmd":"pool","enabled":true,"capacity":{...}}
//   {"cmd":"quit"}
//
// Events (stdout): {"event":"ready",...} once, {"event":"progress",...} during a
// transfer, then exactly one {"id":N,"ok":...} per command.
//
// `--publish` attaches the drive as its writer; without it the process only
// reads and seeds. A publish only writes the descriptor when it has no channel
// key yet (the first publish): rewriting a live descriptor on every publish is
// how a channel silently forks under the builds that already shipped its key.

const fs = require('fs')
const path = require('path')
const crypto = require('crypto')
const b4a = require('b4a')
const runtime = require('./lib/runtime')
const { ReleasePeer } = require('./lib/peer')
const { compareVersions } = require('./lib/manifest')
const { Control } = require('./control')

const CHANNEL_FORMAT = 'arrow-channel/1'
// A replica the peer cannot use is reported by leaving this file in the root:
// the driver (updater.py) rebuilds the store before the next spawn.
const STALE_FILE = 'stale-replica.json'
// How long the updater may sit with no control client before it exits. The app
// holds its socket for the whole session, so this is a shutdown delay, not an
// idle timeout; it is short enough that the MSI is not blocked by a leftover
// process after the app closed.
const IDLE_EXIT_MS = 10_000
// A daemon nobody ever drove is not needed either - but give a slow start room.
const STARTUP_GRACE_MS = 120_000

function parseArgs (argv) {
  const flags = {
    root: null,
    channel: null,
    driveKey: null,
    signer: null,
    app: 'arrow',
    platform: null,
    arch: null,
    // The build this install runs; it is the one it offers other peers.
    version: null,
    // `--listen <port>` turns this process into the BACKGROUND UPDATER: it
    // serves the control channel on loopback and runs with no parent. 0 asks
    // the OS for a free port.
    listen: null,
    // Where control.json (port + token) is written. Defaults to the root.
    control: null,
    // Where the daemon records its own lines. A detached process has no console,
    // so without a file every reason it failed is lost to the machine.
    log: null,
    // Minutes between unattended checks; 0 disables. A daemon that never
    // checks is only half an updater.
    autoCheck: null,
    publish: false,
    writeChannel: false,
    // The app tree this machine runs. An update replaces files here and the file
    // channel serves every byte it holds from here, so it must be the real
    // install directory whatever the caller does with it.
    install: null,
    // `--bootstrap <host:port>` pins discovery to one DHT node instead of the
    // public list. The test suite runs a local one; the app never sets it.
    bootstrap: null
  }
  for (let i = 0; i < argv.length; i++) {
    const arg = argv[i]
    const next = () => {
      const value = argv[++i]
      if (value === undefined) throw new Error(`${arg} needs a value`)
      return value
    }
    if (arg === '--root') flags.root = next()
    else if (arg === '--channel') flags.channel = next()
    else if (arg === '--drive-key') flags.driveKey = next()
    else if (arg === '--signer') flags.signer = next()
    else if (arg === '--app') flags.app = next()
    else if (arg === '--platform') flags.platform = next()
    else if (arg === '--arch') flags.arch = next()
    else if (arg === '--version') flags.version = next()
    else if (arg === '--install') flags.install = next()
    else if (arg === '--bootstrap') flags.bootstrap = next()
    else if (arg === '--listen') flags.listen = Number(next())
    else if (arg === '--control') flags.control = next()
    else if (arg === '--log') flags.log = next()
    else if (arg === '--auto-check') flags.autoCheck = Number(next())
    else if (arg === '--publish') flags.publish = true
    else if (arg === '--write-channel') flags.writeChannel = true
    else throw new Error(`Unknown argument: ${arg}`)
  }
  return flags
}

function readChannel (file) {
  if (!file) return {}
  try {
    const raw = JSON.parse(fs.readFileSync(file, 'utf8'))
    return {
      driveKey: typeof raw.driveKey === 'string' ? raw.driveKey : null,
      signer: typeof raw.signer === 'string' ? raw.signer : null
    }
  } catch (err) {
    // No descriptor yet: a first publish creates the channel.
    return {}
  }
}

// `--bootstrap 127.0.0.1:49737` -> the {host, port} list Hyperswarm expects.
function bootstrapOf (text) {
  const [host, port] = String(text).split(':')
  return [{ host: host || '127.0.0.1', port: Number(port) }]
}

function writeChannel (file, channel) {
  if (!file) return
  const body = {
    format: CHANNEL_FORMAT,
    app: channel.app,
    driveKey: channel.driveKey,
    signer: channel.signer,
    updatedAt: new Date().toISOString()
  }
  fs.mkdirSync(path.dirname(file), { recursive: true })
  const tmp = `${file}.tmp`
  fs.writeFileSync(tmp, JSON.stringify(body, null, '\t') + '\n')
  fs.renameSync(tmp, file)
}

// Set once the control channel is up; every unsolicited line is mirrored to it.
let control = null
// Decision lines (logs, errors, ready) also go to a file when running detached.
let logFd = null
let logBytes = 0
let logFile = null
const LOG_LIMIT = 4 * 1024 * 1024

/**
 * Append one line to the daemon log, rotating once it passes LOG_LIMIT.
 *
 * Heartbeats are deliberately not recorded: one every 10 s forever would push
 * the reason this machine cannot connect out of a 4 MB file within a day.
 */
function fileLog (level, message) {
  if (logFd === null) return
  try {
    const line = `${new Date().toISOString()} [${level}] ${message}\n`
    fs.writeSync(logFd, line)
    logBytes += line.length
    if (logBytes > LOG_LIMIT) {
      // One rename, then reopen: the old file is what gets inspected.
      const file = logFile
      try { logFd.close() } catch (err) {}
      try { fs.renameSync(file, `${file}.1`) } catch (err) { try { fs.unlinkSync(file) } catch (err2) {} }
      openLog(file)
    }
  } catch (err) {
    logFd = null
  }
}

function openLog (file) {
  logFile = file
  try {
    fs.mkdirSync(path.dirname(file), { recursive: true })
    logFd = fs.openSync(file, 'a')
    try { logBytes = fs.statSync(file).size } catch (err) { logBytes = 0 }
  } catch (err) {
    logFd = null
  }
}

function send (payload) {
  // Written with fs.writeSync on fd 1 on purpose: bare's stdout STREAM could
  // lose a write issued right after a long await - the reply to `download`
  // never reached the parent while the event sent just before it did, and
  // every command after it went silent. A line protocol needs every line out.
  //
  // A detached daemon has no console: fd 1 may not be writable at all, and that
  // must never be the reason an update fails.
  try {
    fs.writeSync(1, JSON.stringify(payload) + '\n')
  } catch (err) {}
  if (payload.event === 'log' || payload.event === 'ready') {
    fileLog(payload.level || 'info', payload.message || `ready as ${payload.mode}`)
  } else if (payload.event === 'error') {
    fileLog('error', payload.stack || payload.error)
  }
  if (control) control.broadcast(payload)
}

/** What this machine can hand to others, for the UI and the heartbeat. */
function seedingOf (peer) {
  // One definition of "what this machine seeds": the catalog it broadcasts on
  // its swarm channels. Read from seeded.json directly and the peer would
  // advertise one set of versions and report another.
  return peer.catalog().versions.map((entry) => ({
    version: entry.version,
    at: Date.now(),
    files: entry.files
  }))
}

async function main () {
  const flags = parseArgs(runtime.argv())
  if (!flags.root) throw new Error('--root is required (where this peer keeps its corestore)')

  // Open the daemon log FIRST.  The commonest failure a login-started updater
  // hits is "the app already owns the corestore", and peer.open() throws before
  // anything else runs - logging afterwards meant that failure left no trace at
  // all.  A detached process has no console to fall back on.
  if (flags.listen !== null) {
    openLog(flags.log || path.join(flags.root, 'updater.log'))
  }

  const descriptor = readChannel(flags.channel)
  const peer = new ReleasePeer({
    root: flags.root,
    app: flags.app,
    platform: flags.platform || undefined,
    arch: flags.arch || undefined,
    driveKey: flags.driveKey || descriptor.driveKey || null,
    signer: flags.signer || descriptor.signer || null,
    // The build this install runs: the catalog it broadcasts and the retention
    // anchor both come from it (see ReleasePeer.catalog / prune).
    version: flags.version || null,
    installDir: flags.install || '',
    bootstrap: flags.bootstrap ? bootstrapOf(flags.bootstrap) : null,
    onProgress: (progress) => send(Object.assign({ event: 'progress' }, progress)),
    // Every peer-side decision reaches the parent as one line, so the update
    // dialog can show the funnel live instead of an opaque button.
    onLog: (entry) => send({ event: 'log', level: entry.level, message: entry.message })
  })
  // A publisher that has never had a key pair still needs its identity on screen
  // before anything is signed, so the first publish can be recognised.
  await peer.open()
  const publisher = await peer.publisherKey()
  // Whether this process is actually ON the channel.  A build with no
  // descriptor joins nothing and can never update or seed, so the parent is
  // told instead of left to guess why nothing happens.
  let joined = false
  if (flags.publish) {
    await peer.attach(true)
    joined = true
  } else {
    // Everyone is a peer: a reader joins the channel topic at STARTUP and keeps
    // serving whatever blocks it already holds, instead of only while a
    // command happens to be running.
    try {
      await peer.attach(false)
      joined = true
    } catch (err) {
      send({ event: 'log', level: 'warn', message: `channel: not joined - ${err.message}` })
    }
  }

  send({
    event: 'ready',
    app: peer.app,
    platform: peer.platform,
    arch: peer.arch,
    driveKey: peer.driveKey,
    publisher,
    signer: peer.signer,
    writable: !!flags.publish,
    joined,
    mode: flags.publish ? 'publisher' : 'reader',
    version: peer.version
  })

  // Unsolicited "still here, still holding N versions" line: the parent uses it
  // for the peer counter and to notice that a seeder went quiet.
  const heartbeat = setInterval(() => {
    send({
      event: 'heartbeat',
      peers: peer.connected(),
      // How many the DHT has told us about, connected or not: the gap between
      // this and `peers` is exactly what made "7 peers" look plausible.
      known: peer.knownPeers(),
      peerIds: peer.peerIds(),
      // What each live peer SAYS it holds. This is the answer to "who has
      // which version" - read off the connection, not off the drive.
      remotes: peer.remoteSummary(),
      seeding: seedingOf(peer),
      // Who is in the compute pool and what they announced (Phase 1).
      pool: peer.poolSnapshot(),
      writable: !!flags.publish,
      joined
    })
  }, 10_000)
  if (heartbeat.unref) heartbeat.unref()

  let checked = null
  let pending = null // the check result a later `download` installs

  // One prune at a time: two runs on one corestore would compute their kept
  // ranges against a store the other is clearing.
  let pruning = null
  function pruneNow (why) {
    if (pruning) return pruning
    pruning = peer.prune()
      .then((result) => {
        if (result.dropped.length) {
          send({ event: 'log', level: 'info', message:
            `retention (${why}): dropped ${result.dropped.join(', ')} - ` +
            `${(result.bytes / 1048576).toFixed(1)} MB freed` })
        }
        return result
      })
      .finally(() => { pruning = null })
    return pruning
  }
  // A store that already grew past the limit is trimmed on the way in, before
  // any download can add to it. NOT awaited: prune can wait on the network (a
  // reader whose store has no local versions and an offline publisher), and the
  // daemon must still answer its control channel. pruneNow() serializes, so a
  // later download/claim prune chains onto this one instead of racing it.
  pruneNow('launch').catch(() => {})

  async function handle (command) {
    const id = command.id

    if (command.cmd === 'check') {
      const running = String(command.version || '0.0.0')
      const info = await peer.check(running)
      checked = info
      pending = info.status === 'available' ? info : null
      return Object.assign({ id, ok: true }, info)
    }

    if (command.cmd === 'download') {
      if (command.dir === undefined || command.dir === '') throw new Error('download needs a directory')
      // A named version is read from ITS OWN manifest, so any release on the
      // channel can be pulled - not only the one the last check offered.
      const info = command.version ? await peer.releaseInfo(String(command.version)) : pending
      if (!info) throw new Error('Nothing to download - run a check that found a newer version first')
      const result = await peer.download(info, command.dir)
      // Retention is bookkeeping only now - the bytes stay in the install tree.
      const retention = await pruneNow('download')
      return { id, ok: true, version: info.version, files: result.files, dir: result.dir,
        staged: result.staged, moved: result.bytes, removed: result.removed,
        kept: retention.kept, freed: retention.bytes }
    }

    if (command.cmd === 'claim') {
      if (!command.version) throw new Error('claim needs the version this machine runs')
      const result = await peer.claim(String(command.version))
      // A claim is one more full release in this store.
      const retention = await pruneNow('claim')
      // Straight away, not on the next 10 s tick: the parent's dialog should
      // show this machine as a seeder the moment it becomes one.
      send({ event: 'heartbeat', peers: peer.connected(), known: peer.knownPeers(),
        peerIds: peer.peerIds(), remotes: peer.remoteSummary(),
        seeding: seedingOf(peer), writable: !!flags.publish, joined })
      return Object.assign({ id, ok: true, kept: retention.kept, freed: retention.bytes }, result)
    }

    if (command.cmd === 'versions') {
      return {
        id,
        ok: true,
        versions: await peer.versions(),
        peers: peer.connected(),
        known: peer.knownPeers(),
        peerIds: peer.peerIds(),
        remotes: peer.remoteSummary(),
        seeding: seedingOf(peer)
      }
    }

    if (command.cmd === 'publish') {
      if (!flags.publish) throw new Error('This peer is a reader; start it with --publish to write releases')
      // `dir` publishes a whole install tree (its files ARE the release);
      // `files` is for something that is not one, like the phone build.
      if (!command.version || (!command.dir && (!Array.isArray(command.files) || command.files.length === 0))) {
        throw new Error('publish needs a version and a directory (or a list of files)')
      }
      const result = await peer.publish({
        version: String(command.version),
        notes: command.notes || '',
        dir: command.dir || '',
        files: command.files || []
      })
      // The channel is only real once its key is on disk where the next build
      // can ship it, so a first publish records what it created. Later publishes
      // must NOT rewrite it: the shipped builds pin this key, and the peer has
      // already refused to publish into any other drive.
      if (!descriptor.driveKey) {
        writeChannel(flags.channel, { app: peer.app, driveKey: result.driveKey, signer: result.signer })
      }
      // Manifests are small now, so the only release worth keeping is the newest
      // plus the build this machine runs.
      const retention = await pruneNow('publish')
      return { id, ok: true, version: result.version, driveKey: result.driveKey, signer: result.signer,
        assets: result.assets, bytes: result.bytes, seeding: result.seeding,
        kept: retention.kept, freed: retention.bytes }
    }

    if (command.cmd === 'pool') {
      // Phase 1 of the compute pool: announce what this machine holds (and
      // whether it announces at all).  Idempotent - the app sends it at
      // launch and on every toggle change.
      const snapshot = peer.setPoolConfig({
        enabled: command.enabled !== false,
        capacity: command.capacity || null
      })
      send({ event: 'heartbeat', peers: peer.connected(), known: peer.knownPeers(),
        peerIds: peer.peerIds(), remotes: peer.remoteSummary(),
        seeding: seedingOf(peer), pool: peer.poolSnapshot(),
        writable: !!flags.publish, joined })
      return { id, ok: true, pool: snapshot }
    }

    // --- the public chain library (see lib/library.js) -------------------
    // Records gossip peer-to-peer on their own protomux channel; the chain
    // BYTES ride the blob channel, so a fetch is "any peer that holds this
    // sha256" - the same torrent semantics the release files use.

    if (command.cmd === 'chains_list') {
      if (!peer.library) throw new Error('The chain library is not available')
      return {
        id,
        ok: true,
        library: peer.library.snapshot(),
        records: peer.library.records_list()
      }
    }

    if (command.cmd === 'chains_publish') {
      if (!peer.library) throw new Error('The chain library is not available')
      if (!command.path) throw new Error('chains_publish needs the path of the chain file')
      // The app has already sanitised the file at `path`: whatever is on disk
      // there is what travels, hash included.
      const record = peer.library.publish({
        file: String(command.path),
        name: command.name || '',
        description: command.description || '',
        tags: command.tags || []
      })
      return { id, ok: true, record }
    }

    if (command.cmd === 'chains_fetch') {
      if (!peer.library) throw new Error('The chain library is not available')
      const sha256 = String(command.sha256 || '').toLowerCase()
      const size = Math.round(Number(command.size) || 0)
      if (!/^[0-9a-f]{64}$/.test(sha256)) throw new Error('chains_fetch needs a sha256')
      if (!size) throw new Error('chains_fetch needs the size from the record')
      let file = peer.library.resolve(sha256)
      if (!file) {
        // blobs.fetch tries every connected peer until one serves the bytes;
        // it verifies the checksum and writes atomically, so the file only
        // appears once complete.  Keeping it here makes this machine a seeder
        // for the chain it installed.
        file = peer.library.blobPath(sha256)
        await peer.blobs.fetch(sha256, size, file)
      }
      return { id, ok: true, path: file, sha256, size }
    }

    if (command.cmd === 'chains_delete') {
      if (!peer.library) throw new Error('The chain library is not available')
      peer.library.remove(String(command.sha256 || ''))
      return { id, ok: true }
    }

    // --- the decentralized model registry (see lib/models.js) --------------
    // Same torrent semantics as the chain library: records gossip peer-to-peer
    // on their own channel, the GGUF BYTES ride the blob channel from any peer
    // that holds them - except seeding is IN PLACE: a machine that publishes a
    // model seeds it straight from its AI/models folder, no copy.

    if (command.cmd === 'models_list') {
      if (!peer.models) throw new Error('The model registry is not available')
      return {
        id,
        ok: true,
        registry: peer.models.snapshot(),
        records: peer.models.records_list()
      }
    }

    if (command.cmd === 'models_publish') {
      if (!peer.models) throw new Error('The model registry is not available')
      if (!command.path) throw new Error('models_publish needs the path of the model file')
      // The app has already sanitised the file at `path`: only .gguf files
      // under AI/models ever reach here, and what is on disk there is what
      // travels (the registry seeds it in place, no copy).
      const record = peer.models.publish({
        file: String(command.path),
        name: command.name || '',
        description: command.description || '',
        quant: command.quant || '',
        family: command.family || ''
      })
      return { id, ok: true, record }
    }

    if (command.cmd === 'models_fetch') {
      if (!peer.models) throw new Error('The model registry is not available')
      const sha256 = String(command.sha256 || '').toLowerCase()
      const size = Math.round(Number(command.size) || 0)
      if (!/^[0-9a-f]{64}$/.test(sha256)) throw new Error('models_fetch needs a sha256')
      if (!size) throw new Error('models_fetch needs the size from the record')
      let file = peer.models.resolve(sha256)
      if (!file) {
        // blobs.fetch tries every connected peer until one serves the bytes;
        // it hashes every download against the record's sha256, so in-place
        // sources are safe: a source that went stale simply fails on that
        // channel and the next peer is tried.  A fetch WITHOUT an explicit
        // destination lands in the blob store, making this machine a seeder
        // for the model it installed.
        file = command.dest ? String(command.dest) : peer.models.blobPath(sha256)
        await peer.blobs.fetch(sha256, size, file)
        // With an explicit destination the bytes landed in AI/models: remember
        // the path so the next resolve serves it in place.
        if (command.dest) peer.models.noteSource(sha256, file)
      }
      return { id, ok: true, path: file, sha256, size }
    }

    if (command.cmd === 'models_delete') {
      if (!peer.models) throw new Error('The model registry is not available')
      peer.models.remove(String(command.sha256 || ''))
      return { id, ok: true }
    }

    if (command.cmd === 'stats') {
      // Who is actually in the room, not how many the DHT gossiped about.
      return {
        id,
        ok: true,
        connected: peer.connected(),
        known: peer.knownPeers(),
        peerIds: peer.peerIds(),
        self: peer.swarm && peer.swarm.keyPair
          ? b4a.toString(peer.swarm.keyPair.publicKey, 'hex').slice(0, 8)
          : null,
        joined,
        writable: !!flags.publish,
        seeding: seedingOf(peer)
      }
    }

    if (command.cmd === 'status') {
      return {
        id,
        ok: true,
        app: peer.app,
        platform: peer.platform,
        arch: peer.arch,
        driveKey: peer.driveKey,
        signer: peer.signer,
        publisher,
        writable: !!flags.publish,
        peers: await peer.peers(),
        known: peer.knownPeers(),
        peerIds: peer.peerIds(),
        remotes: peer.remoteSummary(),
        seeding: seedingOf(peer),
        pool: peer.poolSnapshot(),
        // The public chain library's holdings, so a client can tell "the
        // library is empty" from "the library never loaded".
        library: peer.library ? peer.library.snapshot() : null,
        // Same question for the decentralized model registry (lib/models.js).
        registry: peer.models ? peer.models.snapshot() : null,
        // A client has to know whether this process is ON the channel: a
        // daemon that answers but joined nothing can never update anybody.
        joined,
        runningVersion: peer.version,
        root: flags.root,
        channel: flags.channel,
        checked: checked ? { status: checked.status, version: checked.version } : null
      }
    }

    if (command.cmd === 'version') {
      // The app that started this daemon may have been replaced by an update
      // while the daemon kept running. Which build this machine RUNS is what
      // the catalog must advertise, so a client may correct it here.
      if (command.version) peer.version = String(command.version)
      return { id, ok: true, version: peer.version }
    }

    if (command.cmd === 'quit') {
      // A client may ask the daemon to stop; drop the connections and flush the
      // corestore on the way out.
      setTimeout(() => shutdown(0), 50).unref?.()
      return { id, ok: true, quitting: true }
    }

    throw new Error(`Unknown command: ${command.cmd}`)
  }

  // The parent going away (app closed, build finished) must not leave a swarm
  // process behind; its corestore is flushed on the way out. A daemon has no
  // parent, so it only stops when a client asks it to.
  let closing = false
  function shutdown (code) {
    if (closing) return
    closing = true
    if (control) control.close()
    peer.close().then(() => runtime.exit(code || 0), () => runtime.exit(code || 0))
    setTimeout(() => runtime.exit(code || 0), 4000).unref()
  }

  // The store cannot answer again and has to be replaced; replacing it means
  // deleting a directory this process holds open. So say why, answer the
  // command, then exit: the driver sees the marker, wipes the store and starts
  // a fresh peer, instead of every check failing for the rest of the session.
  function staleExit (err) {
    try {
      fs.writeFileSync(path.join(flags.root, STALE_FILE),
        JSON.stringify({ at: new Date().toISOString(), reason: err.message,
          version: peer.version }, null, '\t') + '\n')
    } catch (e) {}
    setTimeout(() => shutdown(42), 50).unref?.()
  }

  function attachStdin () {
    const stdin = runtime.stdin()
    if (!stdin || typeof stdin.on !== 'function') return false
    let buffer = ''
    try {
      stdin.setEncoding('utf8')
    } catch (err) {
      // No console behind the handle: there is nothing to read commands from.
      return false
    }
    stdin.on('data', (chunk) => {
      buffer += chunk
      let index
      while ((index = buffer.indexOf('\n')) !== -1) {
        const line = buffer.slice(0, index).trim()
        buffer = buffer.slice(index + 1)
        if (!line) continue
        let command
        try {
          command = JSON.parse(line)
        } catch (err) {
          send({ ok: false, error: 'Command is not JSON' })
          continue
        }
        handle(command)
          .then((answer) => {
            send(answer)
            if (answer.quitting) shutdown(0)
          })
          .catch((err) => {
            const message = err && err.message ? err.message : String(err)
            send({ id: command.id, ok: false, error: message })
            if (err && err.code === 'ARROW_REPLICA_STALE') staleExit(err)
          })
      }
    })
    // Only a process driven by a parent stops when that parent leaves. A
    // daemon owns the corestore and must outlive every client.
    if (flags.listen === null) {
      stdin.on('end', () => shutdown(0))
      stdin.on('close', () => shutdown(0))
    }
    return true
  }

  // --- background updater ------------------------------------------------
  // `--listen` is what makes this a service: a loopback control channel the app,
  // the dialog, the build CLI and the phone all drive, so ONE process holds the
  // corestore and seeds. It lives exactly as long as a client does - see the
  // idle-exit watchdog below.
  if (flags.listen !== null) {
    const token = crypto.randomBytes(16).toString('hex')
    control = new Control({
      token,
      handle,
      log: (level, message) => send({ event: 'log', level, message })
    })
    let port
    try {
      port = await control.listen(flags.listen)
    } catch (err) {
      // The normal singleton case: another updater already owns the port.
      send({ event: 'log', level: 'info',
        message: `control: port ${flags.listen} is taken (${err.message}) - another updater is running` })
      control = null
      await peer.close().catch(() => {})
      runtime.exit(0)
      return
    }
    const descriptor = flags.control || path.join(flags.root, 'control.json')
    try {
      fs.mkdirSync(path.dirname(descriptor), { recursive: true })
      const body = {
        pid: runtime.pid(),
        port,
        token,
        root: flags.root,
        channel: flags.channel,
        version: peer.version,
        startedAt: Date.now()
      }
      fs.writeFileSync(`${descriptor}.tmp`, JSON.stringify(body, null, '\t') + '\n')
      fs.renameSync(`${descriptor}.tmp`, descriptor)
      send({ event: 'log', level: 'info',
        message: `updater: pid ${body.pid}, root ${flags.root}, channel ${flags.channel}` })
      send({ event: 'log', level: 'info', message: `control: ${descriptor} -> port ${port}` })
    } catch (err) {
      send({ event: 'log', level: 'warn',
        message: `control: could not write ${descriptor}: ${err.message}` })
    }

    // Exit when nobody is driving this process any more.
    //
    // The updater exists to serve the app that spawned it: holding the corestore
    // and its own exe open after that app is closed is what made an update
    // impossible (the MSI cannot replace files a live process owns) and left a
    // seeder running on a machine whose owner believes Arrow is off. The app
    // keeps one control socket open for its whole session, so "no client" IS
    // "the app is closed" - and a killed app closes its sockets too.
    //
    // A client that never arrives at all (a stale autostart entry, a spawn that
    // failed to attach) gets the longer startup grace and then goes as well.
    let everUsed = false
    let emptySince = Date.now()
    const watchdog = setInterval(() => {
      if (!control) return
      if (control.clients.size > 0) {
        everUsed = true
        emptySince = 0
        return
      }
      if (!emptySince) emptySince = Date.now()
      const idle = Date.now() - emptySince
      const limit = everUsed ? IDLE_EXIT_MS : STARTUP_GRACE_MS
      if (idle < limit) return
      send({ event: 'log', level: 'info',
        message: `updater: no client for ${Math.round(idle / 1000)} s - exiting` })
      clearInterval(watchdog)
      shutdown(0)
    }, 2000)
    if (watchdog.unref) watchdog.unref()
  }

  const hasStdin = attachStdin()
  if (!hasStdin && flags.listen === null) {
    throw new Error('No stdin and no --listen: this peer would have nobody to talk to')
  }

  // Unattended checks: a seeder that never looks for a new release only helps
  // the machines that already have it.
  const everyMinutes = flags.autoCheck === null
    ? (flags.listen !== null ? 60 : 0)
    : flags.autoCheck
  let autoTimer = null
  async function autoCheck () {
    try {
      const held = seedingOf(peer).map((entry) => entry.version).sort(compareVersions)
      // Compare against the newest thing this machine already holds, so a
      // daemon with no app installed still reports what the channel offers.
      const floor = held.length ? held[held.length - 1] : (peer.version || '0.0.0')
      const info = await peer.check(floor)
      checked = info
      if (info.status === 'available') pending = info
      send({ event: 'log', level: 'info',
        message: `auto-check: ${info.status === 'available' ? `the channel offers ${info.version}` : info.status}` })
      send({ event: 'heartbeat', peers: peer.connected(), known: peer.knownPeers(),
        peerIds: peer.peerIds(), remotes: peer.remoteSummary(),
        seeding: seedingOf(peer), writable: !!flags.publish, joined })
    } catch (err) {
      send({ event: 'log', level: 'warn', message: `auto-check failed: ${err.message}` })
    }
    if (everyMinutes > 0) {
      autoTimer = setTimeout(autoCheck, everyMinutes * 60 * 1000)
      if (autoTimer.unref) autoTimer.unref()
    }
  }
  if (everyMinutes > 0) {
    autoTimer = setTimeout(autoCheck, 20_000)
    if (autoTimer.unref) autoTimer.unref()
  }
}

main().catch((err) => {
  // A background updater that dies must say WHERE: nobody is watching a console.
  const detail = err && err.stack ? String(err.stack) : (err && err.message ? err.message : String(err))
  send({ event: 'error', ok: false, error: err && err.message ? err.message : String(err),
    stack: detail.split('\n').slice(0, 6).join(' | ') })
  setTimeout(() => runtime.exit(1), 200)
})
