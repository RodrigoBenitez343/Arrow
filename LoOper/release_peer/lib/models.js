// models.js — the decentralized model registry: signed records, gossip, in-place seeding.
//
// Same shape as lib/library.js (one more protomux channel on the release socket,
// records gossiped peer-to-peer, bytes fetched by sha256 over arrow-blobs/1 from
// ANY peer that holds it), with ONE deliberate difference: publishing does NOT
// copy the file.
//
// A GGUF is gigabytes and already sits in the app's AI/models folder on every
// machine that holds it. Copying it into a blob store would double disk use for
// zero gain - the file on disk IS the seeder. So publish() hashes the file,
// signs the record and remembers the absolute path as a LOCAL hint (sources[]);
// the hint is never gossiped (gossip carries only the signed envelopes, exactly
// like library.js), and every fetcher still verifies the whole-file checksum -
// a source that went stale simply fails on that channel and the next peer is
// tried.
//
// A machine that pulls a model WITHOUT a local hint keeps the bytes in its own
// blob store (root/models/blobs/<xx>/<sha>.gguf), so any machine that ever
// fetched a model seeds it to the next one. Identity is the hash.
//
// Signing key: the peer's PINNED identity (PEER_KEY_NAME in the corestore), the
// same one the library signs with.

const fs = require('fs')
const path = require('path')
const b4a = require('b4a')
const Protomux = require('protomux')
const c = require('compact-encoding')
const sodium = require('sodium-native')
const { sha256File } = require('./seed')

const MODELS_PROTOCOL = 'arrow-models/1'
const MODEL_FORMAT = 'arrow-model/1'
// A GGUF is gigabytes, not kilobytes: 12 GiB covers the largest quantized
// models in circulation; anything past this is not a model but a mistake.
const MAX_MODEL_BYTES = 12 * 1024 ** 3
// The record store is capped so gossip stays bounded: the oldest records this
// peer did NOT sign are dropped first (what this machine published is the part
// of the registry it is responsible for).
const MAX_RECORDS = 2000
// Records travel in batches: one open connection never sends a multi-megabyte
// message, and a peer that dies mid-batch costs one gossip round, not the store.
const GOSSIP_BATCH = 64
const MAX_NAME_LEN = 200
const MAX_DESC_LEN = 2000
const MAX_QUANT_LEN = 64
const MAX_FAMILY_LEN = 64
const SIGNATURE_BYTES = 64
const HEX64 = /^[0-9a-f]{64}$/i

function short (key) {
  return String(key || '').slice(0, 8)
}

// ---------------------------------------------------------------------------
// Signed model records (the manifest.js pattern, for models instead of builds)
// ---------------------------------------------------------------------------

/**
 * The exact bytes a signature covers.
 *
 * One function for signing and for verifying, so the two can never disagree
 * about field order (same contract as library.js chainPayloadBytes).
 */
function modelPayloadBytes (payload) {
  return Buffer.from(
    JSON.stringify({
      format: MODEL_FORMAT,
      name: String(payload.name || ''),
      description: String(payload.description || ''),
      quant: String(payload.quant || ''),
      family: String(payload.family || ''),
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

function signModel (keyPair, payload) {
  const bytes = modelPayloadBytes(payload)
  const signature = b4a.alloc(SIGNATURE_BYTES)
  sodium.crypto_sign_detached(signature, bytes, b4a.from(keyPair.secretKey))
  return {
    format: MODEL_FORMAT,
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
function verifyModel (raw) {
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
      throw new Error('Model record is not JSON')
    }
  }
  if (!envelope || envelope.format !== MODEL_FORMAT) {
    throw new Error('Not an Arrow model record')
  }
  const signer = typeof envelope.signer === 'string' ? envelope.signer.toLowerCase() : ''
  const signature = typeof envelope.signature === 'string' ? envelope.signature : ''
  const encoded = typeof envelope.payload === 'string' ? envelope.payload : ''
  if (!HEX64.test(signer) || !/^[0-9a-f]{128}$/i.test(signature) || !encoded) {
    throw new Error('Model record is malformed')
  }
  const bytes = Buffer.from(encoded, 'base64')
  const ok = sodium.crypto_sign_verify_detached(
    Buffer.from(signature, 'hex'),
    bytes,
    Buffer.from(signer, 'hex')
  )
  if (!ok) throw new Error('Model record signature does not verify')

  let data
  try {
    data = JSON.parse(bytes.toString('utf8'))
  } catch (err) {
    throw new Error('Model record payload is not JSON')
  }
  if (!data || data.format !== MODEL_FORMAT) throw new Error('Model payload has the wrong format')
  if (!HEX64.test(String(data.sha256 || ''))) throw new Error('Model record carries no content hash')
  const name = String(data.name || '')
  if (!name || name.length > MAX_NAME_LEN) throw new Error('Model record name is unusable')
  const size = Math.round(Number(data.size) || 0)
  if (!Number.isFinite(size) || size < 0 || size > MAX_MODEL_BYTES) {
    throw new Error('Model record size is unusable')
  }
  return { signer, payload: data }
}

/** The decoded payload of a record, or null when it does not verify. */
function decodeModel (envelope) {
  try {
    return verifyModel(envelope).payload
  } catch (err) {
    return null
  }
}

// ---------------------------------------------------------------------------
// The registry
// ---------------------------------------------------------------------------

class ModelRegistry {
  constructor ({ root, selfKey = '', keyPair = null, app = 'arrow', platform = null,
    arch = null, version = null, log = null, maxRecords = MAX_RECORDS } = {}) {
    this.root = String(root || '')
    this.dir = path.join(this.root, 'models')
    this.blobsDir = path.join(this.dir, 'blobs')
    this.storePath = path.join(this.dir, 'models.json')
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
    // sha256 -> withdrawn-at: the author retracted it; the UI hides it and
    // resolve() stops serving it, but the bytes stay on disk (a re-publish of
    // the same content revives it).
    this.deleted = new Map()
    // sha256 -> an absolute path ON THIS MACHINE holding the bytes in place.
    // An unsigned LOCAL hint: it is NEVER gossiped (gossip carries only the
    // signed envelopes), and every fetcher verifies the whole-file checksum -
    // so a hint that went stale fails on that channel and the next peer is
    // tried.
    this.sources = new Map()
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
        const decoded = decodeModel(envelope)
        if (decoded && decoded.sha256 === sha) this.records.set(sha, envelope)
      }
      for (const [sha, at] of Object.entries((data && data.deleted) || {})) {
        this.deleted.set(sha, Number(at) || 0)
      }
      for (const [sha, file] of Object.entries((data && data.sources) || {})) {
        this.sources.set(sha, String(file || ''))
      }
    } catch (err) {
      if (err.code !== 'ENOENT') this._log('warn', `models: store unreadable, starting empty: ${err.message}`)
    }
  }

  save () {
    if (!this._loaded) return
    try {
      fs.mkdirSync(this.dir, { recursive: true })
      const body = {
        records: Object.fromEntries(this.records),
        deleted: Object.fromEntries(this.deleted),
        sources: Object.fromEntries(this.sources)
      }
      const tmp = `${this.storePath}.tmp`
      fs.writeFileSync(tmp, JSON.stringify(body, null, '\t') + '\n')
      fs.renameSync(tmp, this.storePath)
    } catch (err) {
      this._log('warn', `models: could not write store: ${err.message}`)
    }
  }

  /** Canonical blob path for a model's bytes (the directory is made here). */
  blobPath (sha256) {
    const sha = String(sha256 || '').toLowerCase()
    return path.join(this.blobsDir, sha.slice(0, 2), `${sha}.gguf`)
  }

  /** True when this machine holds the bytes (in place or in the blob store) and they are not withdrawn. */
  holds (sha256) {
    return this.resolve(sha256) !== null
  }

  /**
   * Resolve hook for arrow-blobs/1: the file serving those bytes, or null.
   *
   * The blob-store copy wins when one exists (it is the managed, hash-checked
   * file); otherwise the in-place hint - the model still sitting in AI/models
   * - is served straight from where it lives.
   */
  resolve (sha256) {
    const sha = String(sha256 || '').toLowerCase()
    if (this.deleted.has(sha)) return null
    try {
      const blob = this.blobPath(sha)
      if (fs.statSync(blob).isFile()) return blob
    } catch (err) {}
    const hint = this.sources.get(sha)
    if (hint) {
      try {
        if (fs.statSync(hint).isFile()) return hint
      } catch (err) {}
    }
    return null
  }

  // --- publish / remove ---------------------------------------------------

  /**
   * Publish a model: hash it, sign the record, gossip - and seed it IN PLACE.
   *
   * Unlike library.js publish, nothing is copied: the GGUF is gigabytes and
   * already on this disk (AI/models), so the absolute path is stored as a local
   * source hint and the file itself becomes the seeder. The app has already
   * sanitised the path (only .gguf files under AI/models reach here).
   */
  publish ({ file, name, description = '', quant = '', family = '' }) {
    if (!this.keyPair) throw new Error('models: no signing identity')
    let stat
    try {
      stat = fs.statSync(String(file || ''))
    } catch (err) {
      throw new Error(`models: model file unreadable: ${err.message}`)
    }
    if (!stat.isFile()) throw new Error('models: not a model file')
    if (stat.size > MAX_MODEL_BYTES) {
      throw new Error(`models: model is ${stat.size} bytes, the cap is ${MAX_MODEL_BYTES}`)
    }
    const sha256 = sha256File(String(file))
    if (!HEX64.test(sha256)) throw new Error('models: could not hash the model')

    const modelName = String(name || path.basename(String(file))).slice(0, MAX_NAME_LEN)
    const envelope = signModel(this.keyPair, {
      name: modelName,
      description: String(description || '').slice(0, MAX_DESC_LEN),
      quant: String(quant || '').slice(0, MAX_QUANT_LEN),
      family: String(family || '').slice(0, MAX_FAMILY_LEN),
      sha256,
      size: stat.size,
      app: this.app,
      platform: this.platform || '',
      arch: this.arch || '',
      version: this.version || '',
      publishedAt: Date.now()
    })
    // In-place seeding: this machine seeds the model straight from AI/models.
    this.sources.set(sha256, path.resolve(String(file)))
    this.records.set(sha256, envelope)
    this.deleted.delete(sha256)
    this._enforceCap()
    this.save()
    this._log('info', `models: published "${modelName}" (${sha256.slice(0, 12)}...)`)
    this._broadcast({ t: 'records', records: [envelope] })
    return envelope
  }

  /**
   * Register an in-place source after a fetch landed at an explicit
   * destination (main.js calls this), so the next resolve serves it without
   * copying.  The store is saved: a hint that never reaches disk is a hint
   * lost on restart.
   */
  noteSource (sha256, dest) {
    const sha = String(sha256 || '').toLowerCase()
    if (!HEX64.test(sha) || !dest) return
    this.sources.set(sha, String(dest))
    this.save()
  }

  /** Withdraw a record THIS peer signed. Bytes stay (history), gossip hides. */
  remove (sha256) {
    const sha = String(sha256 || '').toLowerCase()
    const envelope = this.records.get(sha)
    if (!envelope) throw new Error('models: no such model')
    if (String(envelope.signer || '').toLowerCase() !== this.selfKey.toLowerCase()) {
      throw new Error('models: only the author can withdraw a model')
    }
    this.records.delete(sha)
    this.deleted.set(sha, Date.now())
    this.save()
    this._broadcast({ t: 'delete', sha256: sha, at: Date.now() })
    this._log('info', `models: withdrew ${sha.slice(0, 12)}...`)
    return true
  }

  // --- gossip -------------------------------------------------------------

  /** One registry channel per connection, paired exactly like the library. */
  attach (connection) {
    if (!connection) return
    // Idempotent: a second channel for the same peer is refused by protomux.
    if (connection._modelsChannel && !connection._modelsChannel.closed) return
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
          protocol: MODELS_PROTOCOL,
          onopen: () => this._gossipAll(channel),
          onclose: () => {
            this.channels.delete(channel)
            if (connection._modelsChannel === channel) connection._modelsChannel = null
          }
        })
        if (!channel) return
        channel._models = channel.addMessage({
          encoding: c.json,
          onmessage: (message) => this._receive(channel._modelsRemote || remote, message)
        })
        channel._modelsRemote = remote
        // Pinned on the CONNECTION too: the socket closing is the only close
        // event that always fires.
        connection._modelsChannel = channel
        this.channels.add(channel)
        channel.open()
      } catch (err) {
        this._log('warn', `models: channel failed: ${err.message}`)
      }
    }
    // Exactly one side opens; two opens on one socket are refused by protomux.
    const initiate = !remote || this.selfKey < remote
    if (initiate) open()
    else mux.pair({ protocol: MODELS_PROTOCOL }, open)
  }

  /** Everything this peer knows, in batches, the moment a peer meets it. */
  _gossipAll (channel) {
    if (!channel || channel.closed) return
    try {
      channel._models.send({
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
    if (!channel || channel.closed || !channel._models) return
    try {
      channel._models.send(message)
    } catch (err) {
      this._log('warn', `models: could not gossip to ${short(channel._modelsRemote)}: ${err.message}`)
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
        this._log('info', `models: ${short(remote || message.key)} knows ${count} model(s)`)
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
        this._log('info', `models: ${short(remote)} gossiped ${merged} new model(s) (${this.records.size} known)`)
      }
      return
    }
    if (message.t === 'delete') {
      const sha = String(message.sha256 || '').toLowerCase()
      if (sha && this.records.has(sha) && !this.deleted.has(sha)) {
        this.records.delete(sha)
        this.deleted.set(sha, Number(message.at) || Date.now())
        this.save()
        this._log('info', `models: ${short(remote)} withdrew ${sha.slice(0, 12)}...`)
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
      decoded = verifyModel(envelope).payload
    } catch (err) {
      this._log('warn', `models: dropped a record that does not verify: ${err.message}`)
      return false
    }
    const sha = String(decoded.sha256).toLowerCase()
    const existing = this.records.get(sha)
    if (existing) {
      // Same content, possibly newer metadata (a re-publish): keep the newest.
      try {
        const current = decodeModel(existing)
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
      const pa = decodeModel(a[1])
      const pb = decodeModel(b[1])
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
      this._log('info', `models: cap reached - dropped ${dropped} oldest record(s)`)
    }
  }

  // --- reads --------------------------------------------------------------

  /** Every record this peer knows, newest first (what models_list answers). */
  records_list () {
    return [...this.records.values()]
      .map((envelope) => {
        const payload = decodeModel(envelope)
        return payload ? { envelope, payload } : null
      })
      .filter(Boolean)
      .sort((a, b) => (b.payload.publishedAt || 0) - (a.payload.publishedAt || 0))
      .map((entry) => ({
        ...entry,
        mine: String(entry.envelope.signer || '').toLowerCase() === this.selfKey.toLowerCase(),
        held: this.resolve(entry.payload.sha256) !== null
      }))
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
  ModelRegistry,
  MODELS_PROTOCOL,
  MODEL_FORMAT,
  MAX_MODEL_BYTES,
  MAX_RECORDS,
  GOSSIP_BATCH,
  modelPayloadBytes,
  signModel,
  verifyModel,
  decodeModel
}