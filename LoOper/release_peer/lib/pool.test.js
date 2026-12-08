// pool.test.js — the pool channel simulated on one machine, no LAN involved.
//
// What this covers: two Pool instances ("two devices") meet over a plain
// duplex stream, say hello, acknowledge, register, ping, announce capacity,
// re-announce on change and disappear when sharing stops.  No second machine,
// no DHT, no mDNS/SSDP/UDP broadcast: the stream here stands in for the
// hyperswarm socket the release peer already holds, so the same logic runs on
// a LAN-only setup and on two links that share no network at all (the
// machines find each other on the DHT topic, see the last test).
//
//   node --test LoOper/release_peer/lib/pool.test.js

const test = require('node:test')
const assert = require('node:assert')
const fs = require('fs')
const path = require('path')
const { Duplex } = require('stream')

const { Pool } = require('./pool')

const KEY_A = 'a1'.repeat(32)
const KEY_B = 'b2'.repeat(32)
const WAIT_MS = 3000

function fakeStream (remoteHex) {
  const stream = new Duplex({
    read () {},
    write (chunk, _enc, done) {
      // The peer's readable side. Scoped lookup on purpose: `peer` is assigned
      // once both ends exist, and nothing is written before that.
      stream._peer.push(chunk)
      done()
    }
  })
  stream.remotePublicKey = Buffer.from(remoteHex, 'hex')
  // Hyperswarm's connection carries userData === null, which is what lets
  // Protomux.from() reuse one mux per socket (catalog + pool together).
  stream.userData = null
  stream._peer = null
  return stream
}

function pair () {
  const a = fakeStream(KEY_B)
  const b = fakeStream(KEY_A)
  a._peer = b
  b._peer = a
  return [a, b]
}

function makePool (key, cores, ramMb, models) {
  const pool = new Pool({
    selfKey: key,
    app: 'arrow',
    platform: 'windows',
    arch: 'x64',
    version: '1.2.39',
    log: () => {}
  })
  pool.setCapacity({ cores, ramMb, gpu: null, models, engine: 'llamacpp' })
  return pool
}

async function waitFor (predicate, what) {
  const deadline = Date.now() + WAIT_MS
  while (Date.now() < deadline) {
    if (predicate()) return
    await new Promise((resolve) => setTimeout(resolve, 10))
  }
  throw new Error(`timed out waiting for ${what}`)
}

function connect () {
  const [streamA, streamB] = pair()
  const a = makePool(KEY_A, 4, 8192, ['a-model.gguf'])
  const b = makePool(KEY_B, 8, 16384, ['b-model.gguf', 'shared.gguf'])
  a.attach(streamA)
  b.attach(streamB)
  return { a, b, streamA, streamB }
}

function teardown ({ a, b, streamA, streamB }) {
  try { a.close() } catch (err) {}
  try { b.close() } catch (err) {}
  try { streamA.destroy() } catch (err) {}
  try { streamB.destroy() } catch (err) {}
}

test('two peers meet, acknowledge and register what each holds', async (t) => {
  const link = connect()
  t.after(() => teardown(link))
  const { a, b } = link

  await waitFor(() => a.snapshot().peers.length === 1 && b.snapshot().peers.length === 1,
    'both sides to register the other')

  const seenByA = a.snapshot().peers[0]
  assert.strictEqual(seenByA.key, KEY_B.slice(0, 8))
  assert.strictEqual(seenByA.cores, 8)
  assert.strictEqual(seenByA.ramMb, 16384)
  assert.deepStrictEqual(seenByA.models, ['b-model.gguf', 'shared.gguf'])
  assert.strictEqual(seenByA.engine, 'llamacpp')
  assert.strictEqual(seenByA.platform, 'windows')
  assert.strictEqual(seenByA.version, '1.2.39')

  const seenByB = b.snapshot().peers[0]
  assert.strictEqual(seenByB.key, KEY_A.slice(0, 8))
  assert.strictEqual(seenByB.cores, 4)

  // Totals are summed once, here, so the UI only renders.
  const totals = a.snapshot().totals
  assert.strictEqual(totals.machines, 2)
  assert.strictEqual(totals.cores, 12)
  assert.strictEqual(totals.ramMb, 8192 + 16384)
  assert.strictEqual(totals.models, 3)   // a-model, b-model, shared
})

test('every announcement carries a probe and the answer becomes an RTT', async (t) => {
  const link = connect()
  t.after(() => teardown(link))
  const { a } = link

  await waitFor(() => {
    const rows = a.snapshot().peers
    return rows.length === 1 && rows[0].rtt !== null
  }, 'a pong to come back')
  const rtt = a.snapshot().peers[0].rtt
  assert.ok(Number.isFinite(rtt) && rtt >= 0, `rtt ${rtt}`)
})

test('a capacity change is announced immediately, not on the next tick', async (t) => {
  const link = connect()
  t.after(() => teardown(link))
  const { a, b } = link
  await waitFor(() => b.snapshot().peers.length === 1, 'the first announcement')

  a.setCapacity({ cores: 16, ramMb: 32768, gpu: { name: 'RTX 4090', mb: 24564 },
    models: ['a-model.gguf', 'new.gguf'], engine: 'llamacpp' })
  a.broadcastNow()

  await waitFor(() => (b.snapshot().peers[0] || {}).cores === 16, 'the new capacity')
  const row = b.snapshot().peers[0]
  assert.strictEqual(row.ramMb, 32768)
  assert.deepStrictEqual(row.models, ['a-model.gguf', 'new.gguf'])
  assert.strictEqual(row.gpu.name, 'RTX 4090')
})

test('sharing off drops the channel and the neighbour forgets the peer', async (t) => {
  const link = connect()
  t.after(() => teardown(link))
  const { a, b } = link
  await waitFor(() => a.snapshot().peers.length === 1, 'the first announcement')

  b.setEnabled(false)
  assert.strictEqual(b.snapshot().enabled, false)
  assert.strictEqual(b.snapshot().peers.length, 0)
  assert.strictEqual(b.snapshot().totals.machines, 0)

  await waitFor(() => a.snapshot().peers.length === 0,
    'the departed peer to leave the other side')
  assert.strictEqual(a.snapshot().totals.machines, 1)
})

test('a peer that went silent is swept instead of counted forever', async (t) => {
  const link = connect()
  t.after(() => teardown(link))
  const { a } = link
  await waitFor(() => a.peers.size === 1, 'the first announcement')

  // Nothing said for longer than the staleness window (45 s): age the row.
  const [key, row] = [...a.peers.entries()][0]
  a.peers.set(key, Object.assign({}, row, { seen: Date.now() - 60_000 }))
  a._broadcast()
  assert.strictEqual(a.snapshot().peers.length, 0)
})

test('attaching twice does not open a second channel for the same peer', async (t) => {
  const link = connect()
  t.after(() => teardown(link))
  const { a, streamA } = link
  await waitFor(() => a.channels.size === 1, 'the first channel')

  a.attach(streamA)
  a.attach(streamA)
  assert.strictEqual(a.channels.size, 1)
})

test('a disabled pool attaches nothing at all', (t) => {
  const [streamA, streamB] = pair()
  t.after(() => {
    try { streamA.destroy() } catch (err) {}
    try { streamB.destroy() } catch (err) {}
  })
  const pool = makePool(KEY_A, 4, 8192, [])
  pool.setEnabled(false)
  pool.attach(streamA)
  assert.strictEqual(pool.channels.size, 0)
  assert.strictEqual(pool.snapshot().peers.length, 0)
  assert.strictEqual(pool.snapshot().totals.machines, 0)
})

// --- P2P, not LAN ---------------------------------------------------------
// The point of the pool is that two machines meet WITHOUT sharing a local
// network: discovery is the constant DHT topic (hyperswarm), never mDNS,
// SSDP, Bonjour or a UDP broadcast.  A test that only passes on a LAN would
// prove the opposite of the requirement, so the guard is explicit.

test('discovery is the DHT topic, and no LAN-only mechanism is present', () => {
  const lib = path.join(__dirname)
  const sources = ['pool.js', 'peer.js', '..' + path.sep + 'main.js']
    .map((name) => fs.readFileSync(path.join(lib, name), 'utf8'))
    .join('\n')

  const lanOnly = [/mdns/i, /ssdp/i, /bonjour/i, /255\.255\.255\.255/,
    /udp[-_]?broadcast/i, /multicast/i]
  for (const pattern of lanOnly) {
    assert.ok(!pattern.test(sources), `LAN-only discovery slipped in: ${pattern}`)
  }

  // Every peer joins one constant topic, announcing AND looking up - the
  // pair of roles hole punching needs when the two machines are on different
  // networks.  The topic is a literal 32-byte hex string, identical in every
  // build.
  assert.match(sources, /APP_TOPIC = '[0-9a-f]{64}'/)
  assert.match(sources, /server:\s*true,\s*client:\s*true/)
  // The pool adds no discovery of its own: it rides the socket it is given.
  const pool = fs.readFileSync(path.join(lib, 'pool.js'), 'utf8')
  assert.ok(!/require\(['"](hyperswarm|dgram)['"]\)|swarm\.join\(/.test(pool),
    'the pool must not open its own discovery/topic')
  assert.match(pool, /POOL_PROTOCOL = 'arrow-pool\/capacity\/1'/)
})
