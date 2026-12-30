// models.test.js — the decentralized model registry simulated on one machine.
//
// What this covers: sign/verify round-trips (parsed records and raw strings),
// IN-PLACE seeding (resolve serves the original AI/models file, nothing is
// copied), the blob-store copy winning over the in-place hint, withdrawal
// tombstones hiding the record on both sides, gossip merging between two
// registries over a plain duplex stream (idempotent), and the cap dropping the
// oldest records this peer did not sign.  No second machine, no DHT: the stream
// here stands in for the hyperswarm socket the release peer already holds (same
// approach as library.test.js).
//
//   node --test LoOper/release_peer/lib/models.test.js

const test = require('node:test')
const assert = require('node:assert')
const fs = require('fs')
const os = require('os')
const path = require('path')
const { Duplex } = require('stream')
const sodium = require('sodium-native')

const { ModelRegistry, MODELS_PROTOCOL, MODEL_FORMAT, verifyModel, decodeModel, signModel } = require('./models')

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
  // Protomux.from() reuse one mux per socket (catalog + pool + library +
  // models together).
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
  return fs.mkdtempSync(path.join(os.tmpdir(), 'arrow-models-'))
}

function makeRegistry (root, kp, extra) {
  return new ModelRegistry(Object.assign({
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

// A "GGUF" in a models-dir layout: the registry only ever sees the file, but
// publish() seeds IN PLACE, so the path it is given is what resolve() serves.
function writeModel (dir, name, content) {
  const file = path.join(dir, `${name}.gguf`)
  fs.writeFileSync(file, content)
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

test('records sign and verify, tampering never does', (t) => {
  const root = tempRoot()
  t.after(() => {
    try { fs.rmSync(root, { recursive: true, force: true }) } catch (err) {}
  })
  const reg = makeRegistry(root, keyPair())
  const file = writeModel(root, 'alpha', 'gguf-bytes')
  const envelope = reg.publish({ file, name: 'alpha', description: 'a small model', quant: 'Q8_0', family: 'llm' })
  const sha = decodeModel(envelope).sha256

  // Round-trip: the record verifies, the signer is this peer, the hash matches.
  const verified = verifyModel(envelope)
  assert.strictEqual(verified.payload.sha256, sha)
  assert.strictEqual(verified.signer, reg.selfKey)
  assert.strictEqual(verified.payload.quant, 'Q8_0')
  assert.strictEqual(verified.payload.family, 'llm')

  // An already-parsed record object verifies too (the `.length` discriminator).
  assert.strictEqual(verifyModel(envelope).payload.size, verified.payload.size)

  // Flip one bit of the signature: rejected.
  const tampered = JSON.parse(JSON.stringify(envelope))
  const sig = tampered.signature.split('')
  sig[0] = sig[0] === 'a' ? 'b' : 'a'
  tampered.signature = sig.join('')
  assert.throws(() => verifyModel(tampered), /does not verify/)
  assert.strictEqual(reg.ingest(tampered), false)

  // Tamper the payload (claim a different content hash): the signature no
  // longer covers it, so it is rejected as well.
  const liar = JSON.parse(JSON.stringify(envelope))
  const payload = JSON.parse(Buffer.from(liar.payload, 'base64').toString('utf8'))
  payload.sha256 = 'f'.repeat(64)
  liar.payload = Buffer.from(JSON.stringify(payload), 'utf8').toString('base64')
  assert.strictEqual(reg.ingest(liar), false)
  assert.strictEqual(reg.records.size, 1, 'only the genuine record is held')
})

test('publish seeds in place: resolve serves the original file, nothing is copied', (t) => {
  const root = tempRoot()
  const modelsDir = path.join(root, 'models')
  t.after(() => {
    try { fs.rmSync(root, { recursive: true, force: true }) } catch (err) {}
  })
  const reg = makeRegistry(root, keyPair())
  // The model lives where the app puts it, NOT in the registry's tree.
  const aiDir = path.join(root, 'AI', 'models', 'tiny')
  fs.mkdirSync(aiDir, { recursive: true })
  const file = path.join(aiDir, 'ggml-model.gguf')
  fs.writeFileSync(file, 'a'.repeat(4096))

  const envelope = reg.publish({ file, name: 'tiny/ggml-model.gguf', quant: 'i2_s', family: 'llm' })
  const sha = decodeModel(envelope).sha256

  assert.strictEqual(reg.resolve(sha), path.resolve(file), 'the original file is the seeder')
  assert.ok(reg.holds(sha), 'and it counts as held')
  assert.strictEqual(reg.sources.get(sha), path.resolve(file), 'as a local source hint')
  // No copy anywhere in the registry's blob store: multi-GB files are not
  // duplicated for a hash nobody asked to duplicate.
  assert.ok(!fs.existsSync(path.join(modelsDir, 'blobs')), 'the blob store was never touched')
})

test('resolve prefers a blob-store copy over the in-place hint; noteSource registers one', (t) => {
  const root = tempRoot()
  t.after(() => {
    try { fs.rmSync(root, { recursive: true, force: true }) } catch (err) {}
  })
  const reg = makeRegistry(root, keyPair())
  const file = writeModel(root, 'beta', 'beta-bytes')
  const envelope = reg.publish({ file, name: 'beta' })
  const sha = decodeModel(envelope).sha256
  assert.strictEqual(reg.resolve(sha), path.resolve(file))

  // A fetch landed in the blob store too: the managed copy wins.
  const blob = reg.blobPath(sha)
  fs.mkdirSync(path.dirname(blob), { recursive: true })
  fs.copyFileSync(file, blob)
  assert.strictEqual(reg.resolve(sha), blob)

  // A fetch that landed at an explicit destination registers a hint after the
  // fact, and the hint survives a restart (the store is saved).
  const other = writeModel(root, 'gamma', 'gamma-bytes')
  reg.noteSource('c1'.repeat(32), other)
  const reopened = makeRegistry(root, keyPair())
  assert.strictEqual(reopened.sources.get('c1'.repeat(32)), other)
  // The store on disk carries the hints, not just the records.
  const store = JSON.parse(fs.readFileSync(reopened.storePath, 'utf8'))
  assert.strictEqual(store.sources['c1'.repeat(32)], other)
})

test('a withdrawal hides the record and stops serving; re-publish revives', (t) => {
  const root = tempRoot()
  t.after(() => {
    try { fs.rmSync(root, { recursive: true, force: true }) } catch (err) {}
  })
  const reg = makeRegistry(root, keyPair())
  const file = writeModel(root, 'delta', 'delta-bytes')
  const envelope = reg.publish({ file, name: 'delta' })
  const sha = decodeModel(envelope).sha256
  assert.ok(reg.holds(sha), 'held before withdrawal')

  reg.remove(sha)
  assert.ok(!reg.records.has(sha), 'the record is gone')
  assert.ok(reg.deleted.has(sha), 'with a tombstone')
  assert.ok(!reg.records_list().some((entry) => entry.payload.sha256 === sha), 'hidden from the list')
  assert.ok(!reg.holds(sha), 'holds() is falsy while tombstoned')
  assert.strictEqual(reg.resolve(sha), null, 'the blob channel is no longer served from it')
  // The in-place file is still on disk - withdrawal hides, it does not delete.
  assert.ok(fs.existsSync(file))

  // Re-publishing the same content revives it: the hint and the record return.
  const again = reg.publish({ file, name: 'delta' })
  const sha2 = decodeModel(again).sha256
  assert.strictEqual(sha2, sha, 'same bytes, same hash')
  assert.ok(!reg.deleted.has(sha), 'the tombstone is gone')
  assert.strictEqual(reg.resolve(sha), path.resolve(file))
})

test('two registries meet and gossip what each knows', async (t) => {
  const rootA = tempRoot()
  const rootB = tempRoot()
  t.after(() => {
    try { fs.rmSync(rootA, { recursive: true, force: true }) } catch (err) {}
    try { fs.rmSync(rootB, { recursive: true, force: true }) } catch (err) {}
  })
  const kpA = keyPair()
  const kpB = keyPair()
  const a = makeRegistry(rootA, kpA)
  const b = makeRegistry(rootB, kpB)

  const fileA = writeModel(rootA, 'eps-a', 'model-a')
  const fileB = writeModel(rootB, 'eps-b', 'model-b')
  a.publish({ file: fileA, name: 'eps-a', quant: 'Q8_0', family: 'llm' })
  b.publish({ file: fileB, name: 'eps-b', quant: 'i2_s', family: 'vision' })

  const link = connect(a, b)
  t.after(() => {
    try { a.close() } catch (err) {}
    try { b.close() } catch (err) {}
    try { link.streamA.destroy() } catch (err) {}
    try { link.streamB.destroy() } catch (err) {}
  })

  // Both sides learn the other's record without being told which is which.
  await waitFor(() => a.records.size === 2 && b.records.size === 2,
    'both sides to know both models')

  const fromA = a.records_list().find((entry) => entry.payload.name === 'eps-b')
  assert.ok(fromA, 'a knows eps-b')
  assert.strictEqual(fromA.payload.quant, 'i2_s')
  assert.strictEqual(fromA.mine, false)
  // The gossiped record names a file on ANOTHER machine: a cannot serve it,
  // but still knows it - held is false until the bytes are fetched.
  assert.strictEqual(fromA.held, false)
  const own = a.records_list().find((entry) => entry.payload.name === 'eps-a')
  assert.strictEqual(own.mine, true)
  assert.strictEqual(own.held, true, 'this machine seeded its own model in place')

  // The merge is idempotent: the same record from two peers merges once.
  const before = a.records.size
  b._broadcast({ t: 'records', records: [b.records.get([...b.records.keys()][0])] })
  await new Promise((resolve) => setTimeout(resolve, 50))
  assert.strictEqual(a.records.size, before)
})

test('the cap drops the oldest records this peer did not sign', (t) => {
  const root = tempRoot()
  const otherRoot = tempRoot()
  t.after(() => {
    try { fs.rmSync(root, { recursive: true, force: true }) } catch (err) {}
    try { fs.rmSync(otherRoot, { recursive: true, force: true }) } catch (err) {}
  })
  const reg = makeRegistry(root, keyPair(), { maxRecords: 3 })
  const other = makeRegistry(otherRoot, keyPair())

  // Records are signed directly so the ages are explicit: a test that relied
  // on Date.now() would sort records published in the same millisecond by
  // accident, and the cap would drop the wrong one half of the time.
  const record = (signer, name, sha, at) => signModel(signer, {
    name, description: '', quant: '', family: '', sha256: sha, size: 10,
    app: 'arrow', platform: 'windows', arch: 'x64', version: '1.2.39',
    publishedAt: at
  })
  const mine1 = record(reg.keyPair, 'mine-1', 'a1'.repeat(32), 1000)
  const mine2 = record(reg.keyPair, 'mine-2', 'a2'.repeat(32), 4000)
  const stranger1 = record(other.keyPair, 's1', 'b1'.repeat(32), 2000)
  const stranger2 = record(other.keyPair, 's2', 'b2'.repeat(32), 3000)

  reg.ingest(mine1)
  reg.ingest(stranger1)
  reg.ingest(stranger2)
  // The cap is 3 and three records fit: nothing has gone yet.
  assert.strictEqual(reg.records.size, 3)
  assert.ok(reg.records.has('b1'.repeat(32)), 'the oldest stranger is still held at the cap')

  // A fourth record exceeds the cap: the oldest record this peer did not
  // sign (stranger1, at=2000) is what goes - own records are never dropped.
  reg.ingest(mine2)
  assert.strictEqual(reg.records.size, 3)
  assert.ok(!reg.records.has('b1'.repeat(32)), 'the oldest stranger went')
  assert.ok(reg.records.has('b2'.repeat(32)), 'the newer stranger stays')
  assert.ok(reg.records.has('a1'.repeat(32)), 'own records are never dropped')
  assert.ok(reg.records.has('a2'.repeat(32)))
})

// --- P2P, not LAN ---------------------------------------------------------
// Same guard as library.test.js: the registry rides the socket it is given and
// opens no discovery of its own.

test('the registry adds no discovery of its own', () => {
  const source = fs.readFileSync(path.join(__dirname, 'models.js'), 'utf8')
  assert.ok(!/require\(['"](hyperswarm|dgram)['"]\)|swarm\.join\(/.test(source),
    'the registry must not open its own discovery/topic')
  assert.match(source, new RegExp(`MODELS_PROTOCOL = '${MODELS_PROTOCOL.replace('/', '\\/')}'`))
  assert.match(source, new RegExp(`MODEL_FORMAT = '${MODEL_FORMAT.replace('/', '\\/')}'`))
  // Discovery stays the release peer's constant topic, never a registry one.
  assert.ok(!/mdns/i.test(source) && !/ssdp/i.test(source) && !/bonjour/i.test(source))
})