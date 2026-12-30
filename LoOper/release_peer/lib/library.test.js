// library.test.js — the chain library simulated on one machine, no LAN involved.
//
// What this covers: two Library instances ("two users") meet over a plain
// duplex stream, gossip their records, merge and dedupe; a published chain's
// bytes are kept and resolvable; a tampered record never enters the store; a
// withdrawal hides the record on both sides; the record cap drops the oldest
// records this peer did not sign.  No second machine, no DHT: the stream here
// stands in for the hyperswarm socket the release peer already holds (same
// approach as pool.test.js).
//
//   node --test LoOper/release_peer/lib/library.test.js

const test = require('node:test')
const assert = require('node:assert')
const fs = require('fs')
const os = require('os')
const path = require('path')
const { Duplex } = require('stream')
const sodium = require('sodium-native')

const { Library, LIBRARY_PROTOCOL, CHAIN_FORMAT, verifyChain, decodeChain, signChain } = require('./library')

const WAIT_MS = 3000

function keyPair () {
  const publicKey = Buffer.alloc(sodium.crypto_sign_PUBLICKEYBYTES)
  const secretKey = Buffer.alloc(sodium.crypto_sign_SECRETKEYBYTES)
  sodium.crypto_sign_keypair(publicKey, secretKey)
  return { publicKey, secretKey }
}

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
  // Protomux.from() reuse one mux per socket (catalog + pool + library together).
  stream.userData = null
  stream._peer = null
  return stream
}

function pair () {
  const a = keyPair()
  const b = keyPair()
  const streamA = fakeStream(b4aHex(b.publicKey))
  const streamB = fakeStream(b4aHex(a.publicKey))
  streamA._peer = streamB
  streamB._peer = streamA
  return [streamA, streamB, a, b]
}

function b4aHex (buf) {
  return buf.toString('hex')
}

function tempRoot () {
  return fs.mkdtempSync(path.join(os.tmpdir(), 'arrow-library-'))
}

function makeLibrary (root, kp, extra) {
  return new Library(Object.assign({
    root,
    selfKey: kp.publicKey.toString('hex'),
    keyPair: kp,
    app: 'arrow',
    platform: 'windows',
    arch: 'x64',
    version: '1.2.39',
    log: () => {}
  }, extra || {}))
}

function writeChain (dir, name, content) {
  const file = path.join(dir, `${name}.json`)
  fs.writeFileSync(file, JSON.stringify(content, null, 1))
  return file
}

async function waitFor (predicate, what) {
  const deadline = Date.now() + WAIT_MS
  while (Date.now() < deadline) {
    if (predicate()) return
    await new Promise((resolve) => setTimeout(resolve, 10))
  }
  throw new Error(`timed out waiting for ${what}`)
}

function connect (a, b) {
  const [streamA, streamB] = pair()
  a.attach(streamA)
  b.attach(streamB)
  return { streamA, streamB }
}

test('two libraries meet and gossip what each knows', async (t) => {
  const rootA = tempRoot()
  const rootB = tempRoot()
  t.after(() => {
    try { fs.rmSync(rootA, { recursive: true, force: true }) } catch (err) {}
    try { fs.rmSync(rootB, { recursive: true, force: true }) } catch (err) {}
  })
  const kpA = keyPair()
  const kpB = keyPair()
  const a = makeLibrary(rootA, kpA)
  const b = makeLibrary(rootB, kpB)

  const fileA = writeChain(rootA, 'alpha', { description: 'fetch the weather' })
  const fileB = writeChain(rootB, 'beta', { description: 'book a train ticket' })
  a.publish({ file: fileA, name: 'alpha', description: 'fetch the weather', tags: ['weather'] })
  b.publish({ file: fileB, name: 'beta', description: 'book a train ticket' })

  const link = connect(a, b)
  t.after(() => {
    try { a.close() } catch (err) {}
    try { b.close() } catch (err) {}
    try { link.streamA.destroy() } catch (err) {}
    try { link.streamB.destroy() } catch (err) {}
  })

  // Both sides learn the other's record without being told which is which.
  await waitFor(() => a.records.size === 2 && b.records.size === 2,
    'both sides to know both chains')

  const fromA = a.records_list().find((entry) => entry.payload.name === 'beta')
  assert.ok(fromA, 'a knows beta')
  assert.strictEqual(fromA.payload.description, 'book a train ticket')
  assert.strictEqual(fromA.mine, false)
  const own = a.records_list().find((entry) => entry.payload.name === 'alpha')
  assert.strictEqual(own.mine, true)

  // The merge is idempotent: re-gossiping changes nothing.
  const before = a.records.size
  b._broadcast({ t: 'records', records: [b.records.get([...b.records.keys()][0])] })
  await new Promise((resolve) => setTimeout(resolve, 50))
  assert.strictEqual(a.records.size, before)
})

test('a published chain keeps its bytes and resolves for the blob channel', (t) => {
  const root = tempRoot()
  t.after(() => {
    try { fs.rmSync(root, { recursive: true, force: true }) } catch (err) {}
  })
  const lib = makeLibrary(root, keyPair())
  const content = { description: 'summarise my inbox', sequences: [] }
  const file = writeChain(root, 'gamma', content)

  const envelope = lib.publish({ file, name: 'gamma', description: content.description })
  const sha = decodeChain(envelope).sha256

  assert.ok(lib.holds(sha), 'the bytes are kept')
  const resolved = lib.resolve(sha)
  assert.strictEqual(resolved, lib.blobPath(sha))
  assert.deepStrictEqual(JSON.parse(fs.readFileSync(resolved, 'utf8')), content)

  // The record verifies and carries the content hash of the bytes.
  const verified = verifyChain(envelope)
  assert.strictEqual(verified.payload.sha256, sha)
  assert.strictEqual(verified.signer, lib.selfKey)
  assert.strictEqual(fs.readFileSync(file).length, verified.payload.size)
})

test('a tampered record never enters the store', (t) => {
  const root = tempRoot()
  t.after(() => {
    try { fs.rmSync(root, { recursive: true, force: true }) } catch (err) {}
  })
  const lib = makeLibrary(root, keyPair())
  const file = writeChain(root, 'delta', { description: 'x' })
  const envelope = lib.publish({ file, name: 'delta' })

  // Flip one bit of the signature: the record must not verify, let alone merge.
  const tampered = JSON.parse(JSON.stringify(envelope))
  const sig = tampered.signature.split('')
  sig[0] = sig[0] === 'a' ? 'b' : 'a'
  tampered.signature = sig.join('')
  assert.strictEqual(lib.ingest(tampered), false)
  assert.strictEqual(lib.records.size, 1, 'only the genuine record is held')

  // A record whose payload claims a different content hash is rejected too.
  const liar = JSON.parse(JSON.stringify(envelope))
  const payload = JSON.parse(Buffer.from(liar.payload, 'base64').toString('utf8'))
  payload.sha256 = 'f'.repeat(64)
  liar.payload = Buffer.from(JSON.stringify(payload), 'utf8').toString('base64')
  assert.strictEqual(lib.ingest(liar), false)
})

test('a withdrawal hides the record on both sides', async (t) => {
  const rootA = tempRoot()
  const rootB = tempRoot()
  t.after(() => {
    try { fs.rmSync(rootA, { recursive: true, force: true }) } catch (err) {}
    try { fs.rmSync(rootB, { recursive: true, force: true }) } catch (err) {}
  })
  const kpA = keyPair()
  const kpB = keyPair()
  const a = makeLibrary(rootA, kpA)
  const b = makeLibrary(rootB, kpB)
  const file = writeChain(rootA, 'epsilon', { description: 'retract me' })
  const envelope = a.publish({ file, name: 'epsilon' })
  const sha = decodeChain(envelope).sha256

  const link = connect(a, b)
  t.after(() => {
    try { a.close() } catch (err) {}
    try { b.close() } catch (err) {}
    try { link.streamA.destroy() } catch (err) {}
    try { link.streamB.destroy() } catch (err) {}
  })
  await waitFor(() => b.records.has(sha), 'b to learn the chain')

  // Only the author may withdraw; a stranger is refused.
  assert.throws(() => b.remove(sha), /only the author/)

  a.remove(sha)
  assert.ok(!a.records.has(sha), 'the author drops it')
  assert.ok(a.deleted.has(sha), 'with a tombstone')
  await waitFor(() => !b.records.has(sha) && b.deleted.has(sha),
    'the gossip to withdraw it on the other side')
})

test('the cap drops the oldest records this peer did not sign', (t) => {
  const root = tempRoot()
  const otherRoot = tempRoot()
  t.after(() => {
    try { fs.rmSync(root, { recursive: true, force: true }) } catch (err) {}
    try { fs.rmSync(otherRoot, { recursive: true, force: true }) } catch (err) {}
  })
  const lib = makeLibrary(root, keyPair(), { maxRecords: 3 })
  const other = makeLibrary(otherRoot, keyPair())

  // Records are signed directly so the ages are explicit: a test that relied
  // on Date.now() would sort records published in the same millisecond by
  // accident, and the cap would drop the wrong one half of the time.
  const record = (signer, name, sha, at) => signChain(signer, {
    name, description: '', tags: [], sha256: sha, size: 10,
    app: 'arrow', platform: 'windows', arch: 'x64', version: '1.2.39',
    publishedAt: at
  })
  const mine1 = record(lib.keyPair, 'mine-1', 'a1'.repeat(32), 1000)
  const mine2 = record(lib.keyPair, 'mine-2', 'a2'.repeat(32), 4000)
  const stranger1 = record(other.keyPair, 's1', 'b1'.repeat(32), 2000)
  const stranger2 = record(other.keyPair, 's2', 'b2'.repeat(32), 3000)

  lib.ingest(mine1)
  lib.ingest(stranger1)
  lib.ingest(stranger2)
  // The cap is 3 and three records fit: nothing has gone yet.
  assert.strictEqual(lib.records.size, 3)
  assert.ok(lib.records.has('b1'.repeat(32)), 'the oldest stranger is still held at the cap')

  // A fourth record exceeds the cap: the oldest record this peer did not
  // sign (stranger1, at=2000) is what goes - own records are never dropped.
  lib.ingest(mine2)
  assert.strictEqual(lib.records.size, 3)
  assert.ok(!lib.records.has('b1'.repeat(32)), 'the oldest stranger went')
  assert.ok(lib.records.has('b2'.repeat(32)), 'the newer stranger stays')
  assert.ok(lib.records.has('a1'.repeat(32)), 'own records are never dropped')
  assert.ok(lib.records.has('a2'.repeat(32)))
})

test('the store survives a restart', (t) => {
  const root = tempRoot()
  t.after(() => {
    try { fs.rmSync(root, { recursive: true, force: true }) } catch (err) {}
  })
  const kp = keyPair()
  const lib = makeLibrary(root, kp)
  const file = writeChain(root, 'zeta', { description: 'persist me' })
  const envelope = lib.publish({ file, name: 'zeta' })
  const sha = decodeChain(envelope).sha256

  const reopened = makeLibrary(root, kp)
  assert.ok(reopened.records.has(sha), 'the record came back')
  assert.ok(reopened.holds(sha), 'and so did the bytes')
  assert.strictEqual(decodeChain(reopened.records.get(sha)).name, 'zeta')
})

// --- P2P, not LAN ---------------------------------------------------------
// Same guard as pool.test.js: the library rides the socket it is given and
// opens no discovery of its own.

test('the library adds no discovery of its own', () => {
  const source = fs.readFileSync(path.join(__dirname, 'library.js'), 'utf8')
  assert.ok(!/require\(['"](hyperswarm|dgram)['"]\)|swarm\.join\(/.test(source),
    'the library must not open its own discovery/topic')
  assert.match(source, new RegExp(`LIBRARY_PROTOCOL = '${LIBRARY_PROTOCOL.replace('/', '\\/')}'`))
  assert.match(source, new RegExp(`CHAIN_FORMAT = '${CHAIN_FORMAT.replace('/', '\\/')}'`))
  // Discovery stays the release peer's constant topic, never a library one.
  assert.ok(!/mdns/i.test(source) && !/ssdp/i.test(source) && !/bonjour/i.test(source))
})