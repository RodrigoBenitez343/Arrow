// blobs.js - release bytes by hash, on the release socket.
//
// Why this exists: a corestore cannot be shipped. `device-file` binds it to the
// store file's inode and creation time, so a copied or pre-seeded store is
// refused ("Invalid device file, was modified"). An install that came from an
// installer zip therefore holds no drive blocks and cannot serve anybody, even
// though every byte of the release sits on its disk.
//
// So the bytes travel by their hash instead of by block index: ask a peer for
// bytes [offset, offset+length) of the file whose sha256 is named in the signed
// manifest, and serve them straight off disk. Identity is the hash - any holder
// is a valid source, which is the whole point: a torrent, not a mirror.
//
// One protomux channel on the socket the release peer already holds, next to
// the catalog and the pool: no second runtime, no second corestore, no new
// deployment.

const fs = require('fs')
const path = require('path')
const crypto = require('crypto')
const b4a = require('b4a')
const Protomux = require('protomux')
const c = require('compact-encoding')

const PROTOCOL = 'arrow-blobs/1'
// 1 MiB per request: a 1.3 GB release is ~1250 round trips, which a LAN or the
// DHT both carry in seconds, and it bounds memory on both ends.
const CHUNK = 1 << 20
// One chunk that never arrives means that source is gone; the next one is tried.
const CHUNK_TIMEOUT_MS = 30 * 1000
const EMPTY = b4a.alloc(0)

// One request, one reply, both carrying their id: two files can be pulled at
// once (the desktop installer and the phone APK) without mixing chunks up.
const Request = {
  preencode (state, m) {
    c.uint.preencode(state, m.id)
    c.string.preencode(state, m.sha256)
    c.uint.preencode(state, m.offset)
    c.uint.preencode(state, m.length)
  },
  encode (state, m) {
    c.uint.encode(state, m.id)
    c.string.encode(state, m.sha256)
    c.uint.encode(state, m.offset)
    c.uint.encode(state, m.length)
  },
  decode (state) {
    return {
      id: c.uint.decode(state),
      sha256: c.string.decode(state),
      offset: c.uint.decode(state),
      length: c.uint.decode(state)
    }
  }
}

const Reply = {
  preencode (state, m) {
    c.uint.preencode(state, m.id)
    c.uint.preencode(state, m.offset)
    c.string.preencode(state, m.error || '')
    c.buffer.preencode(state, m.data || EMPTY)
  },
  encode (state, m) {
    c.uint.encode(state, m.id)
    c.uint.encode(state, m.offset)
    c.string.encode(state, m.error || '')
    c.buffer.encode(state, m.data || EMPTY)
  },
  decode (state) {
    return {
      id: c.uint.decode(state),
      offset: c.uint.decode(state),
      error: c.string.decode(state),
      data: c.buffer.decode(state)
    }
  }
}

class Blobs {
  /**
   * `resolve(sha256)` answers the absolute path of a file this peer can serve,
   * or null. The peer owns that knowledge (seeded.json); this class owns the
   * wire.
   */
  constructor ({ selfKey = '', resolve = null, log = null } = {}) {
    this.selfKey = String(selfKey || '')
    this.resolve = resolve
    this.log = log
    this.channels = new Set()
    this._pending = new Map()
    this._ids = 0
    // One open fd per served file: a release is ~1250 chunks and reopening the
    // file for each is what an antivirus loves and a disk hates.
    this._fds = new Map()
  }

  _log (level, message) {
    if (!this.log) return
    try {
      this.log(level, message)
    } catch (err) {}
  }

  attach (connection) {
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
          protocol: PROTOCOL,
          onopen: () => this._settle(channel, null),
          onclose: () => {
            this.channels.delete(channel)
            this._settle(channel, new Error('the connection closed'))
          }
        })
        if (!channel) return
        // Same order on both sides (protomux addresses messages by index).
        channel._blobReq = channel.addMessage({
          encoding: Request,
          onmessage: (request) => this._serve(channel, request)
        })
        channel._blobRep = channel.addMessage({
          encoding: Reply,
          onmessage: (reply) => this._answer(channel, reply)
        })
        channel._blobRemote = remote
        channel._blobWaiter = null
        channel._blobError = null
        this.channels.add(channel)
        channel.open()
      } catch (err) {
        this._log('warn', `blobs: channel failed: ${err.message}`)
      }
    }
    // Exactly one side opens; two opens on one socket are refused by protomux.
    const initiate = !remote || this.selfKey < remote
    if (initiate) open()
    else mux.pair({ protocol: PROTOCOL }, open)
  }

  /** Resolve once the channel is paired, so a fetch right after connect works. */
  _settle (channel, err) {
    if (channel._blobError) return
    channel._blobError = err
    const waiter = channel._blobWaiter
    channel._blobWaiter = null
    if (waiter) waiter(err)
  }

  _ready (channel, timeoutMs) {
    if (channel._blobError) return Promise.reject(channel._blobError)
    if (channel.opened) return Promise.resolve()
    return new Promise((resolve, reject) => {
      const timer = setTimeout(() => {
        channel._blobWaiter = null
        reject(new Error('the file channel did not open'))
      }, timeoutMs)
      channel._blobWaiter = (err) => {
        clearTimeout(timer)
        if (err) reject(err)
        else resolve()
      }
    })
  }

  /** Download one file from ANY peer that has it. Throws when none can serve it. */
  async fetch (sha256, size, dest, { onProgress = null, timeoutMs = CHUNK_TIMEOUT_MS } = {}) {
    const wanted = String(sha256 || '').toLowerCase()
    if (!wanted || !size) throw new Error('fetch needs the sha256 and size from the manifest')
    const channels = [...this.channels].filter((channel) => !channel.closed)
    if (!channels.length) throw new Error('no peer is serving files')
    let lastError = null
    for (const channel of channels) {
      try {
        return await this._fetchFrom(channel, wanted, size, dest, onProgress, timeoutMs)
      } catch (err) {
        lastError = err
        this._log('warn', `blobs: ${String(channel._blobRemote || '?').slice(0, 8)} could not serve ` +
          `${wanted.slice(0, 12)}: ${err.message}`)
      }
    }
    throw lastError || new Error(`no peer served ${wanted.slice(0, 12)}`)
  }

  async _fetchFrom (channel, sha256, size, dest, onProgress, timeoutMs) {
    await this._ready(channel, timeoutMs)
    fs.mkdirSync(path.dirname(dest), { recursive: true })
    const tmp = `${dest}.part`
    const hash = crypto.createHash('sha256')
    const fd = fs.openSync(tmp, 'w')
    let offset = 0
    try {
      while (offset < size) {
        const want = Math.min(CHUNK, size - offset)
        const reply = await this._ask(channel, { sha256, offset, length: want }, timeoutMs)
        if (reply.error) throw new Error(reply.error)
        const data = reply.data
        if (!data || data.byteLength === 0) throw new Error(`the file ended at ${offset} of ${size}`)
        if (reply.offset !== offset) throw new Error(`chunk ${reply.offset} arrived for ${offset}`)
        fs.writeSync(fd, data, 0, data.byteLength)
        hash.update(data)
        offset += data.byteLength
        if (onProgress) onProgress({ name: path.basename(dest), received: offset, total: size })
      }
    } catch (err) {
      try { fs.closeSync(fd) } catch (e) {}
      fs.rmSync(tmp, { force: true })
      throw err
    }
    try { fs.closeSync(fd) } catch (err) {}
    const got = hash.digest('hex')
    if (got !== sha256) {
      fs.rmSync(tmp, { force: true })
      throw new Error(`checksum mismatch (${got.slice(0, 12)}... vs ${sha256.slice(0, 12)}...)`)
    }
    fs.rmSync(dest, { force: true })
    fs.renameSync(tmp, dest)
    return { path: dest, size, sha256: got }
  }

  _ask (channel, request, timeoutMs) {
    const id = ++this._ids
    return new Promise((resolve, reject) => {
      const timer = setTimeout(() => {
        this._pending.delete(id)
        reject(new Error(`no answer at ${request.offset} of ${request.sha256.slice(0, 12)}`))
      }, timeoutMs)
      this._pending.set(id, { resolve, reject, timer })
      try {
        channel._blobReq.send(Object.assign({ id }, request))
      } catch (err) {
        clearTimeout(timer)
        this._pending.delete(id)
        reject(err)
      }
    })
  }

  _answer (channel, reply) {
    const slot = this._pending.get(reply.id)
    if (!slot) return
    this._pending.delete(reply.id)
    clearTimeout(slot.timer)
    slot.resolve(reply)
  }

  /** Serve one chunk from disk. Never throws into protomux. */
  _serve (channel, request) {
    const reply = (payload) => {
      try {
        channel._blobRep.send(Object.assign({ id: request.id }, payload))
      } catch (err) {}
    }
    let file = null
    try {
      file = this.resolve ? this.resolve(request.sha256) : null
    } catch (err) {
      file = null
    }
    if (!file) {
      return reply({ offset: request.offset, error: `this machine does not hold ${request.sha256.slice(0, 12)}` })
    }
    try {
      let open = this._fds.get(request.sha256)
      if (!open) {
        open = { fd: fs.openSync(file, 'r'), path: file }
        this._fds.set(request.sha256, open)
      }
      const buf = b4a.allocUnsafe(request.length)
      const read = fs.readSync(open.fd, buf, 0, request.length, request.offset)
      reply({ offset: request.offset, error: '', data: buf.subarray(0, read) })
    } catch (err) {
      this._forgetFd(request.sha256)
      reply({ offset: request.offset, error: err.message })
    }
  }

  _forgetFd (sha256) {
    const open = this._fds.get(sha256)
    if (!open) return
    this._fds.delete(sha256)
    try { fs.closeSync(open.fd) } catch (err) {}
  }

  close () {
    for (const id of [...this._fds.keys()]) this._forgetFd(id)
    for (const slot of this._pending.values()) {
      clearTimeout(slot.timer)
      try { slot.reject(new Error('the peer closed')) } catch (err) {}
    }
    this._pending.clear()
    for (const channel of this.channels) {
      try { channel.close() } catch (err) {}
    }
    this.channels.clear()
  }
}

module.exports = { Blobs, CHUNK, PROTOCOL }
