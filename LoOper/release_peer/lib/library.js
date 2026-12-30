// library.js — the public chain library: signed records, gossip, blob resolve.
//
// Why here and not a second process: the release peer already holds a pinned
// swarm keypair, a joined constant topic and one encrypted socket per peer, and
// it lives for the whole session.  The library is one more protomux channel on
// that socket, next to the catalog, the pool and the blobs - so there is no
// second runtime, no second corestore lock and no new deployment (same reasoning
// as lib/pool.js).
//
// The library is NOT a Hyperdrive.  The release channel is single-writer (the
// owner publishes, everyone reads); a PUBLIC library is multi-writer - every
// user signs their own chains with their own identity.  So a chain travels as:
//
//   * a RECORD: small signed JSON (arrow-chain/1, the manifest.js pattern -
//     canonicalised payload, detached ed25519 signature), gossiped between peers
//     on the arrow-chains/1 channel;
//   * BYTES: the chain JSON itself, fetched by sha256 over arrow-blobs/1 from
//     ANY peer that holds it - the torrent semantics lib/blobs.js already has.
//
// A machine that fetches a chain keeps its bytes in its own library store, so
// every install that ever pulled a chain seeds it to the next one.  Identity is
// the hash: any holder is a valid source.
//
// Signing key: the peer's PINNED identity (PEER_KEY_NAME in the corestore).  It
// is stable per install, and the noise handshake has already authenticated both
// ends of every socket this rides on.

const fs = require('fs')
const path = require('path')
const b4a = require('b4a')
const Protomux = require('protomux')
const c = require('compact-encoding')
const sodium = require('sodium-native')
const { sha256File } = require('./seed')

const LIBRARY_PROTOCOL = 'arrow-chains/1'
const CHAIN_FORMAT = 'arrow-chain/1'
// A chain is a JSON workflow: kilobytes, not gigabytes.  Anything past this is
// not a chain but a mistake (a bundle, a log dump).
const MAX_CHAIN_BYTES = 4 * 1024 * 1024
// The record store is capped so gossip stays bounded: the oldest records this
// peer did NOT sign are dropped first (what this machine published is the part
// of the library it is responsible for).
const MAX_RECORDS = 10_000
// Records travel in batches: one open connection never sends a multi-megabyte
// message, and a peer that dies mid-batch costs one gossip round, not the store.
const GOSSIP_BATCH = 128
const MAX_NAME_LEN = 200
const MAX_DESC_LEN = 2000
const MAX_TAGS = 16
const MAX_TAG_LEN = 64
const SIGNATURE_BYTES = 64
const HEX64 = /^[0-9a-f]{64}$/i

function short (key) {
  return String(key || '').slice(0, 8)
}

// ---------------------------------------------------------------------------
// Signed chain records (the manifest.js pattern, for chains instead of builds)
// ---------------------------------------------------------------------------

/**
 * The exact bytes a signature covers.
 *
 * One function for signing and for verifying, so the two can never disagree
 * about field order (same contract as manifest.js payloadBytes).
 */
function chainPayloadBytes (payload) {
  return Buffer.from(
    JSON.stringify({
      format: CHAIN_FORMAT,
      name: String(payload.name || ''),
      description: String(payload.description || ''),
      tags: (payload.tags || []).map(String),
      sha256: String(payload.sha256 || '').toLowerCase(),
      size: Math.round(Number(payload.size) || 0),
      app: String(payload.app || ''),
      platform: String(payload.platform || ''),
      arch: String(payload.arch || ''),
      version: String(payload.version || ''),
      publishedAt: Math.round(Number(payload.publishedAt) || 0)
    }),
    'utf8'
  )
}

function signChain (keyPair, payload) {
  const bytes = chainPayloadBytes(payload)
  const signature = b4a.alloc(SIGNATURE_BYTES)
  sodium.crypto_sign_detached(signature, bytes, b4a.from(keyPair.secretKey))
  return {
    format: CHAIN_FORMAT,
    payload: bytes.toString('base64'),
    signer: b4a.toString(keyPair.publicKey, 'hex'),
    signature: b4a.toString(signature, 'hex')
  }
}

/**
 * Check a record's signature, shape and self-consistency.
 *
 * The sha256 in the payload must be the hash OF THE BYTES THE RECORD NAMES -
 * verifying a signature alone would let a record claim any content hash.  The
 * bytes themselves are checked by whoever fetches them (blobs.js hashes every
 * chunk), so this is the cheap half: it stops tampered gossip, not tampered
 * downloads.
 */
function verifyChain (raw) {
  let envelope
  if (raw && typeof raw === 'object' && typeof raw.length !== 'number') {
    // Already a parsed record (gossip carries objects, the store holds them).
    // The discriminator is `.length`: buffers and strings have one, record
    // objects do not - and `Buffer.isBuffer` is not guaranteed under Bare.
    envelope = raw
  } else {
    try {
      envelope = JSON.parse(typeof raw === 'string' ? raw : raw.toString('utf8'))
    } catch (err) {
      throw new Error('Chain record is not JSON')
    }
  }
  if (!envelope || envelope.format !== CHAIN_FORMAT) {
    throw new Error('Not an Arrow chain record')
  }
  const signer = typeof envelope.signer === 'string' ? envelope.signer.toLowerCase() : ''
  const signature = typeof envelope.signature === 'string' ? envelope.signature : ''
  const encoded = typeof envelope.payload === 'string' ? envelope.payload : ''
  if (!HEX64.test(signer) || !/^[0-9a-f]{128}$/i.test(signature) || !encoded) {
    throw new Error('Chain record is malformed')
  }
  const bytes = Buffer.from(encoded, 'base64')
  const ok = sodium.crypto_sign_verify_detached(
    Buffer.from(signature, 'hex'),
    bytes,
    Buffer.from(signer, 'hex')
  )
  if (!ok) throw new Error('Chain record signature does not verify')

  let data
  try {
    data = JSON.parse(bytes.toString('utf8'))
  } catch (err) {
    throw new Error('Chain record payload is not JSON')
  }
  if (!data || data.format !== CHAIN_FORMAT) throw new Error('Chain payload has the wrong format')
  if (!HEX64.test(String(data.sha256 || ''))) throw new Error('Chain record carries no content hash')
  const name = String(data.name || '')
  if (!name || name.length > MAX_NAME_LEN) throw new Error('Chain record name is unusable')
  const size = Math.round(Number(data.size) || 0)
  if (!Number.isFinite(size) || size < 0 || size > MAX_CHAIN_BYTES) {
    throw new Error('Chain record size is unusable')
  }
  return { signer, payload: data }
}

/** The decoded payload of a record, or null when it does not verify. */
function decodeChain (envelope) {
  try {
    return verifyChain(envelope).payload
  } catch (err) {
    return null
  }
}

// ---------------------------------------------------------------------------
// The library
// ---------------------------------------------------------------------------

class Library {
  constructor ({ root, selfKey = '', keyPair = null, app = 'arrow', platform = null,
    arch = null, version = null, log = null, maxRecords = MAX_RECORDS } = {}) {
    this.root = String(root || '')
    this.dir = path.join(this.root, 'library')
    this.blobsDir = path.join(this.dir, 'blobs')
    this.storePath = path.join(this.dir, 'library.json')
    this.selfKey = String(selfKey || '')
    this.keyPair = keyPair
    this.app = app
    this.platform = platform
    this.arch = arch
    this.version = version
    this.maxRecords = Math.max(1, Math.round(Number(maxRecords) || MAX_RECORDS))
    this.log = log
    // sha256 -> signed envelope
    this.records = new Map()
    // sha256 -> withdrawn-at: the author retracted it; the UI hides it, the
    // bytes may stay on disk (a re-publish of the same content revives it).
    this.deleted = new Map()
    this.channels = new Set()
    this._loaded = false
    this.load()
  }

  _log (level, message) {
    if (!this.log) return
    try {
      this.log(level, message)
    } catch (err) {}
  }

  // --- local store --------------------------------------------------------

  load () {
    this._loaded = true
    try {
      const data = JSON.parse(fs.readFileSync(this.storePath, 'utf8'))
      for (const [sha, envelope] of Object.entries((data && data.records) || {})) {
        const decoded = decodeChain(envelope)
        if (decoded && decoded.sha256 === sha) this.records.set(sha, envelope)
      }
      for (const [sha, at] of Object.entries((data && data.deleted) || {})) {
        this.deleted.set(sha, Number(at) || 0)
      }
    } catch (err) {
      if (err.code !== 'ENOENT') this._log('warn', `library: store unreadable, starting empty: ${err.message}`)
    }
  }

  save () {
    if (!this._loaded) return
    try {
      fs.mkdirSync(this.dir, { recursive: true })
      const body = {
        records: Object.fromEntries(this.records),
        deleted: Object.fromEntries(this.deleted)
      }
      const tmp = `${this.storePath}.tmp`
      fs.writeFileSync(tmp, JSON.stringify(body, null, '\t') + '\n')
      fs.renameSync(tmp, this.storePath)
    } catch (err) {
      this._log('warn', `library: could not write store: ${err.message}`)
    }
  }

  /** Canonical blob path for a chain's bytes (the directory is made here). */
  blobPath (sha256) {
    const sha = String(sha256 || '').toLowerCase()
    return path.join(this.blobsDir, sha.slice(0, 2), `${sha}.json`)
  }

  /** True when this machine holds the bytes and they are not withdrawn. */
  holds (sha256) {
    const sha = String(sha256 || '').toLowerCase()
    if (this.deleted.has(sha)) return false
    try {
      return fs.statSync(this.blobPath(sha)).isFile()
    } catch (err) {
      return false
    }
  }

  /** Resolve hook for arrow-blobs/1: the file serving those bytes, or null. */
  resolve (sha256) {
    const sha = String(sha256 || '').toLowerCase()
    if (!this.holds(sha)) return null
    return this.blobPath(sha)
  }

  // --- publish / remove ---------------------------------------------------

  /**
   * Publish a chain file: hash it, keep the bytes, sign the record, gossip.
   *
   * The bytes copied here ARE what every fetcher receives, so whatever the
   * caller handed in (already sanitised by the app) is what travels.
   */
  publish ({ file, name, description = '', tags = [] }) {
    if (!this.keyPair) throw new Error('library: no signing identity')
    let stat
    try {
      stat = fs.statSync(String(file || ''))
    } catch (err) {
      throw new Error(`library: chain file unreadable: ${err.message}`)
    }
    if (!stat.isFile()) throw new Error('library: not a chain file')
    if (stat.size > MAX_CHAIN_BYTES) {
      throw new Error(`library: chain is ${stat.size} bytes, the cap is ${MAX_CHAIN_BYTES}`)
    }
    const sha256 = sha256File(String(file))
    if (!HEX64.test(sha256)) throw new Error('library: could not hash the chain')

    // Keep the bytes: this machine becomes a seeder for its own publication.
    const dest = this.blobPath(sha256)
    try {
      fs.mkdirSync(path.dirname(dest), { recursive: true })
      if (!this.holds(sha256)) {
        fs.copyFileSync(String(file), dest)
      }
    } catch (err) {
      throw new Error(`library: could not keep the chain bytes: ${err.message}`)
    }

    const cleanTags = (Array.isArray(tags) ? tags : [])
      .map((tag) => String(tag).trim().slice(0, MAX_TAG_LEN))
      .filter(Boolean)
      .slice(0, MAX_TAGS)
    const chainName = String(name || path.basename(String(file), '.json')).slice(0, MAX_NAME_LEN)
    const envelope = signChain(this.keyPair, {
      name: chainName,
      description: String(description || '').slice(0, MAX_DESC_LEN),
      tags: cleanTags,
      sha256,
      size: stat.size,
      app: this.app,
      platform: this.platform || '',
      arch: this.arch || '',
      version: this.version || '',
      publishedAt: Date.now()
    })
    this.records.set(sha256, envelope)
    this.deleted.delete(sha256)
    this._enforceCap()
    this.save()
    this._log('info', `library: published "${chainName}" (${sha256.slice(0, 12)}...)`)
    this._broadcast({ t: 'records', records: [envelope] })
    return envelope
  }

  /** Withdraw a record THIS peer signed. Bytes stay (history), gossip hides. */
  remove (sha256) {
    const sha = String(sha256 || '').toLowerCase()
    const envelope = this.records.get(sha)
    if (!envelope) throw new Error('library: no such chain')
    if (String(envelope.signer || '').toLowerCase() !== this.selfKey.toLowerCase()) {
      throw new Error('library: only the author can withdraw a chain')
    }
    this.records.delete(sha)
    this.deleted.set(sha, Date.now())
    this.save()
    this._broadcast({ t: 'delete', sha256: sha, at: Date.now() })
    this._log('info', `library: withdrew ${sha.slice(0, 12)}...`)
    return true
  }

  // --- gossip -------------------------------------------------------------

  /** One library channel per connection, paired exactly like the pool. */
  attach (connection) {
    if (!connection) return
    // Idempotent: a second channel for the same peer is refused by protomux.
    if (connection._libraryChannel && !connection._libraryChannel.closed) return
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
          protocol: LIBRARY_PROTOCOL,
          onopen: () => this._gossipAll(channel),
          onclose: () => {
            this.channels.delete(channel)
            if (connection._libraryChannel === channel) connection._libraryChannel = null
          }
        })
        if (!channel) return
        channel._library = channel.addMessage({
          encoding: c.json,
          onmessage: (message) => this._receive(channel._libraryRemote || remote, message)
        })
        channel._libraryRemote = remote
        // Pinned on the CONNECTION too: the socket closing is the only close
        // event that always fires.
        connection._libraryChannel = channel
        this.channels.add(channel)
        channel.open()
      } catch (err) {
        this._log('warn', `library: channel failed: ${err.message}`)
      }
    }
    // Exactly one side opens; two opens on one socket are refused by protomux.
    const initiate = !remote || this.selfKey < remote
    if (initiate) open()
    else mux.pair({ protocol: LIBRARY_PROTOCOL }, open)
  }

  /** Everything this peer knows, in batches, the moment a peer meets it. */
  _gossipAll (channel) {
    if (!channel || channel.closed) return
    try {
      channel._library.send({
        t: 'hello', key: this.selfKey, count: this.records.size, at: Date.now()
      })
    } catch (err) {
      return
    }
    const all = [...this.records.values()]
    for (let i = 0; i < all.length; i += GOSSIP_BATCH) {
      this._send(channel, { t: 'records', records: all.slice(i, i + GOSSIP_BATCH) })
    }
  }

  _send (channel, message) {
    if (!channel || channel.closed || !channel._library) return
    try {
      channel._library.send(message)
    } catch (err) {
      this._log('warn', `library: could not gossip to ${short(channel._libraryRemote)}: ${err.message}`)
    }
  }

  _broadcast (message) {
    for (const channel of this.channels) this._send(channel, message)
  }

  _receive (remote, message) {
    if (!message || typeof message !== 'object') return
    if (message.t === 'hello') {
      const count = Number(message.count) || 0
      if (count > 0) {
        this._log('info', `library: ${short(remote || message.key)} knows ${count} chain(s)`)
      }
      return
    }
    if (message.t === 'records') {
      const incoming = Array.isArray(message.records) ? message.records : []
      let merged = 0
      for (const envelope of incoming) {
        if (this.ingest(envelope)) merged++
      }
      if (merged > 0) {
        this.save()
        this._log('info', `library: ${short(remote)} gossiped ${merged} new chain(s) (${this.records.size} known)`)
      }
      return
    }
    if (message.t === 'delete') {
      const sha = String(message.sha256 || '').toLowerCase()
      if (sha && this.records.has(sha) && !this.deleted.has(sha)) {
        this.records.delete(sha)
        this.deleted.set(sha, Number(message.at) || Date.now())
        this.save()
        this._log('info', `library: ${short(remote)} withdrew ${sha.slice(0, 12)}...`)
      }
      return
    }
  }

  /**
   * Merge one gossiped record. Verified before it enters the store: gossip is
   * untrusted input like any other network data. Idempotent - the same record
   * from two peers merges once.
   */
  ingest (envelope) {
    let decoded
    try {
      decoded = verifyChain(envelope).payload
    } catch (err) {
      this._log('warn', `library: dropped a record that does not verify: ${err.message}`)
      return false
    }
    const sha = String(decoded.sha256).toLowerCase()
    const existing = this.records.get(sha)
    if (existing) {
      // Same content, possibly newer metadata (a re-publish): keep the newest.
      try {
        const current = decodeChain(existing)
        if (current && Number(current.publishedAt) >= Number(decoded.publishedAt)) return false
      } catch (err) {
        // An unreadable incumbent is simply replaced.
      }
    }
    this.records.set(sha, envelope)
    this.deleted.delete(sha)
    this._enforceCap()
    return true
  }

  /** Oldest records this peer did not sign go first; its own stay. */
  _enforceCap () {
    if (this.records.size <= this.maxRecords) return
    const entries = [...this.records.entries()].sort((a, b) => {
      const pa = decodeChain(a[1])
      const pb = decodeChain(b[1])
      return (pa ? Number(pa.publishedAt) || 0 : 0) - (pb ? Number(pb.publishedAt) || 0 : 0)
    })
    let dropped = 0
    for (const [sha, envelope] of entries) {
      if (this.records.size <= this.maxRecords) break
      if (String(envelope.signer || '').toLowerCase() === this.selfKey.toLowerCase()) continue
      this.records.delete(sha)
      dropped++
    }
    if (dropped > 0) {
      this._log('info', `library: cap reached - dropped ${dropped} oldest record(s)`)
    }
  }

  // --- reads --------------------------------------------------------------

  /** Every record this peer knows, newest first (what chains_list answers). */
  records_list () {
    return [...this.records.values()]
      .map((envelope) => {
        const payload = decodeChain(envelope)
        return payload ? { envelope, payload } : null
      })
      .filter(Boolean)
      .sort((a, b) => (b.payload.publishedAt || 0) - (a.payload.publishedAt || 0))
      .map((entry) => ({ ...entry, mine: String(entry.envelope.signer || '').toLowerCase() === this.selfKey.toLowerCase() }))
  }

  snapshot () {
    let mine = 0
    for (const envelope of this.records.values()) {
      if (String(envelope.signer || '').toLowerCase() === this.selfKey.toLowerCase()) mine++
    }
    return { count: this.records.size, mine, dir: this.dir }
  }

  close () {
    for (const channel of this.channels) {
      try {
        channel.close()
      } catch (err) {}
    }
    this.channels.clear()
  }
}

module.exports = {
  Library,
  LIBRARY_PROTOCOL,
  CHAIN_FORMAT,
  MAX_CHAIN_BYTES,
  MAX_RECORDS,
  GOSSIP_BATCH,
  chainPayloadBytes,
  signChain,
  verifyChain,
  decodeChain
}