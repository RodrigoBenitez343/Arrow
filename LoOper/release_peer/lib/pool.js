// pool.js — the compute pool's control plane, on the release socket.
//
// Phase 1 is introductions only: peers say hello, acknowledge each other,
// register, ping for RTT and announce what this machine holds (cores, RAM,
// GPU, GGUF models).  Nothing is executed remotely - task dispatch is the
// next phase (see AI/Arrow_inference_pool, whose TASK_* vocabulary rides the
// same {t: ...} envelope).
//
// Why here and not a second process: the release peer already holds a
// corestore, a pinned swarm keypair, a joined constant topic and one
// encrypted socket per peer, and it lives for the whole session.  The pool is
// one more protomux channel on that socket, next to the release catalog - so
// there is no second runtime, no second corestore lock and no new deployment.
//
// Identity: `connection.remotePublicKey` (hyperswarm's noise handshake already
// authenticated both ends).  // ponytail: signed capacity records come back
// when tasks (real compute, real money) cross the pool.

const b4a = require('b4a')
const crypto = require('crypto')
const Protomux = require('protomux')
const c = require('compact-encoding')

// One protocol, one JSON message.  A peer that does not speak this protocol
// simply pairs nothing and sees no pool.
const POOL_PROTOCOL = 'arrow-pool/capacity/1'
// How often the announcement (with its ping) goes out on every live channel.
const ANNOUNCE_EVERY_MS = 10 * 1000
// A peer that said nothing for this long is gone even if its socket lingers.
const PEER_STALE_MS = 45 * 1000

function short (key) {
  return String(key || '').slice(0, 8)
}

class Pool {
  constructor ({ selfKey = '', app = 'arrow', platform = null, arch = null, version = null, log = null } = {}) {
    this.selfKey = String(selfKey || '')
    this.app = app
    this.platform = platform
    this.arch = arch
    this.version = version
    this.log = log
    // Announcements switch off: the machine stays in the release room but
    // tells nobody what it can compute.
    this.enabled = true
    // { cores, ramMb, gpu, models: [], engine }
    this.capacity = { cores: 0, ramMb: 0, gpu: null, models: [], engine: '' }
    // key -> what that peer said + the RTT measured against it.
    this.peers = new Map()
    this.channels = new Set()
    this._pings = new Map()
    this._timer = null
  }

  _log (level, message) {
    if (!this.log) return
    try {
      this.log(level, message)
    } catch (err) {}
  }

  setCapacity (capacity) {
    const next = capacity && typeof capacity === 'object' ? capacity : {}
    this.capacity = {
      cores: Number(next.cores) || 0,
      ramMb: Number(next.ramMb) || 0,
      gpu: next.gpu && typeof next.gpu === 'object' ? next.gpu : null,
      models: Array.isArray(next.models) ? next.models.map(String) : [],
      engine: String(next.engine || ''),
      // The app measures these (it is the machine that knows), but a peer
      // started without them still reports what it can.
      platform: next.platform ? String(next.platform) : this.platform,
      arch: next.arch ? String(next.arch) : this.arch,
      version: next.version ? String(next.version) : this.version
    }
    return this.capacity
  }

  /** Send the announcement on every live channel right now (a config change). */
  broadcastNow () {
    if (!this.enabled) return
    for (const channel of this.channels) this._send(channel)
  }

  /** Forget one peer by key (the socket that carried it closed). */
  forget (key) {
    this._forget(key)
  }

  setEnabled (on) {
    const next = on !== false
    if (next === this.enabled) return this.enabled
    this.enabled = next
    if (!next) {
      this.detachAll()
      this._log('info', 'pool: sharing off - this machine announces nothing')
    } else {
      this._log('info', 'pool: sharing on - new connections carry the announcement')
      this.broadcastNow()
    }
    return this.enabled
  }

  start () {
    if (this._timer) return
    this._timer = setInterval(() => this._broadcast(), ANNOUNCE_EVERY_MS)
    if (this._timer.unref) this._timer.unref()
  }

  /** What this machine announces.  `ping` doubles as the first RTT probe. */
  body (kind = 'capacity') {
    const ping = b4a.toString(crypto.randomBytes(4), 'hex')
    this._pings.set(ping, Date.now())
    return {
      t: kind,
      v: 1,
      key: this.selfKey,
      app: this.app,
      platform: this.capacity.platform || this.platform,
      arch: this.capacity.arch || this.arch,
      version: this.capacity.version || this.version,
      cores: this.capacity.cores,
      ramMb: this.capacity.ramMb,
      gpu: this.capacity.gpu,
      models: this.capacity.models,
      engine: this.capacity.engine,
      at: Date.now(),
      ping
    }
  }

  /** One pool channel per connection, paired exactly like the catalog. */
  attach (connection) {
    if (!this.enabled || !connection) return
    // Idempotent: the app re-sends the config on every toggle/refresh, and a
    // second channel for the same peer would be refused by protomux.
    if (connection._poolChannel && !connection._poolChannel.closed) return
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
          protocol: POOL_PROTOCOL,
          onopen: () => this._send(channel, 'hello'),
          onclose: () => {
            this.channels.delete(channel)
            if (connection._poolChannel === channel) connection._poolChannel = null
            this._forget(remote)
            this._forget(channel && channel._poolRemote)
          }
        })
        if (!channel) return
        channel._pool = channel.addMessage({
          encoding: c.json,
          onmessage: (message) => this._receive(channel._poolRemote || remote, message)
        })
        channel._poolRemote = remote
        // Pinned on the CONNECTION too: the socket closing is the only close
        // event that always fires.
        connection._poolChannel = channel
        this.channels.add(channel)
        channel.open()
      } catch (err) {
        this._log('warn', `pool: channel failed: ${err.message}`)
      }
    }
    // Exactly one side opens; two opens on one socket are refused by protomux.
    const initiate = !remote || this.selfKey < remote
    if (initiate) open()
    else mux.pair({ protocol: POOL_PROTOCOL }, open)
  }

  /** Drop every channel and every row: sharing off, or the process leaving. */
  detachAll () {
    for (const channel of this.channels) {
      try {
        channel.close()
      } catch (err) {}
    }
    this.channels.clear()
    this.peers.clear()
  }

  close () {
    this.detachAll()
    if (this._timer) clearInterval(this._timer)
    this._timer = null
  }

  _send (channel, kind = 'capacity') {
    if (!channel || channel.closed || !channel._pool) return
    try {
      channel._pool.send(this.body(kind))
    } catch (err) {
      this._log('warn', `pool: could not answer ${short(channel._poolRemote)}: ${err.message}`)
    }
  }

  _broadcast () {
    if (!this.enabled) return
    const now = Date.now()
    for (const channel of this.channels) this._send(channel)
    // A probe that never came back is stale; without this the map grows for
    // every announcement a dead channel swallowed.
    for (const [id, sent] of this._pings) {
      if (now - sent > PEER_STALE_MS) this._pings.delete(id)
    }
    for (const [key, peer] of this.peers) {
      if (now - peer.seen > PEER_STALE_MS) this.peers.delete(key)
    }
  }

  _receive (remote, message) {
    if (!message || typeof message !== 'object') return
    const key = String(remote || message.key || '')
    if (!key) return
    if (message.t === 'pong') {
      const sent = this._pings.get(String(message.id || ''))
      if (!sent) return
      this._pings.delete(String(message.id || ''))
      const peer = this.peers.get(key)
      if (peer) peer.rtt = Date.now() - sent
      return
    }
    if (message.t === 'ping') {
      // A peer that only probes is answered too: the protocol has a bare
      // ping/pong pair beside the ping carried by every announcement.
      if (message.id) this._answer(key, message.id)
      return
    }
    if (message.t !== 'hello' && message.t !== 'capacity') return
    const previous = this.peers.get(key)
    const peer = {
      key,
      platform: message.platform || '',
      arch: message.arch || '',
      version: message.version || '',
      cores: Number(message.cores) || 0,
      ramMb: Number(message.ramMb) || 0,
      gpu: message.gpu && typeof message.gpu === 'object' ? message.gpu : null,
      models: Array.isArray(message.models) ? message.models.map(String) : [],
      engine: String(message.engine || ''),
      rtt: previous ? previous.rtt : null,
      seen: Date.now()
    }
    this.peers.set(key, peer)
    // A ping id from that peer is answered on the same channel next tick.
    if (message.ping) this._answer(key, message.ping)
    if (!previous) {
      const gpu = peer.gpu ? ` / ${peer.gpu.name || 'gpu'}` : ''
      this._log('info', `pool: ${short(key)} says ${peer.cores} cores / ` +
        `${(peer.ramMb / 1024).toFixed(0)} GB${gpu} / ${peer.models.length} model(s)`)
    }
  }

  _answer (key, ping) {
    for (const channel of this.channels) {
      if (channel._poolRemote !== key || channel.closed || !channel._pool) continue
      try {
        channel._pool.send({ t: 'pong', id: String(ping), at: Date.now() })
      } catch (err) {}
    }
  }

  _forget (key) {
    if (!key) return
    if (this.peers.delete(key)) {
      this._log('info', `pool: ${short(key)} left (${this.peers.size} left)`)
    }
  }

  self () {
    return {
      key: this.selfKey,
      platform: this.capacity.platform || this.platform,
      arch: this.capacity.arch || this.arch,
      version: this.capacity.version || this.version,
      cores: this.capacity.cores,
      ramMb: this.capacity.ramMb,
      gpu: this.capacity.gpu,
      models: this.capacity.models,
      engine: this.capacity.engine
    }
  }

  /** ``{enabled, self, peers, totals}`` — what the AI Settings tab renders. */
  snapshot () {
    const peers = [...this.peers.values()]
      .sort((a, b) => a.key.localeCompare(b.key))
      .map((peer) => ({ ...peer, key: short(peer.key) }))
    const all = [this.self()].concat(peers)
    const models = new Set()
    for (const entry of all) for (const model of entry.models || []) models.add(model)
    const totals = {
      machines: this.enabled ? all.length : 0,
      cores: all.reduce((sum, entry) => sum + (entry.cores || 0), 0),
      ramMb: all.reduce((sum, entry) => sum + (entry.ramMb || 0), 0),
      gpu: all.filter((entry) => entry.gpu).length,
      models: models.size
    }
    return {
      enabled: this.enabled,
      self: { ...this.self(), key: short(this.selfKey) },
      peers,
      totals: this.enabled ? totals : { machines: 0, cores: 0, ramMb: 0, gpu: 0, models: 0 }
    }
  }
}

module.exports = { Pool, POOL_PROTOCOL, ANNOUNCE_EVERY_MS }
