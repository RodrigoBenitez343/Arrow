// blobs.test.js - the hash-addressed file channel, two peers on one machine.
//
// What this covers: a peer with a file on disk serves it to a peer that has
// only its sha256 and size; the bytes land byte-exact, a wrong hash is refused,
// and a file nobody holds fails with an answer instead of hanging.
//
//   node --test LoOper/release_peer/lib/blobs.test.js

const test = require('node:test')
const assert = require('node:assert')
const fs = require('fs')
const os = require('os')
const path = require('path')
const crypto = require('crypto')
const { Duplex } = require('stream')

const { Blobs, CHUNK } = require('./blobs')

const KEY_A = 'a1'.repeat(32)
const KEY_B = 'b2'.repeat(32)
const WAIT_MS = 5000

function fakeStream (remoteHex) {
  const stream = new Duplex({
    read () {},
    write (chunk, _enc, done) {
      stream._peer.push(chunk)
      done()
    }
  })
  stream.remotePublicKey = Buffer.from(remoteHex, 'hex')
  // Hyperswarm's connection carries userData === null, which is what lets
  // Protomux.from() reuse one mux per socket.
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

function tmp (name) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'arrow-blobs-'))
  return path.join(dir, name)
}

function sha256Of (file) {
  return crypto.createHash('sha256').update(fs.readFileSync(file)).digest('hex')
}

function connect (files) {
  const [streamA, streamB] = pair()
  // a holds the file, b wants it.
  const a = new Blobs({ selfKey: KEY_A, log: () => {}, resolve: (sha) => files[sha] || null })
  const b = new Blobs({ selfKey: KEY_B, log: () => {} })
  a.attach(streamA)
  b.attach(streamB)
  return { a, b, streamA, streamB }
}

async function waitFor (predicate, what) {
  const deadline = Date.now() + WAIT_MS
  while (Date.now() < deadline) {
    if (predicate()) return
    await new Promise((resolve) => setTimeout(resolve, 10))
  }
  throw new Error(`timed out waiting for ${what}`)
}

function teardown ({ a, b, streamA, streamB }) {
  try { a.close() } catch (err) {}
  try { b.close() } catch (err) {}
  try { streamA.destroy() } catch (err) {}
  try { streamB.destroy() } catch (err) {}
}

test('a file is served by its hash, byte exact', async (t) => {
  const src = tmp('release.zip')
  // Bigger than one chunk, odd length: the last chunk must be short and right.
  fs.writeFileSync(src, crypto.randomBytes(CHUNK * 2 + 12345))
  const sha = sha256Of(src)
  const link = connect({ [sha]: src })
  t.after(() => teardown(link))

  await waitFor(() => link.b.channels.size === 1, 'the channel to pair')
  const dest = tmp('pulled.zip')
  const seen = []
  const got = await link.b.fetch(sha, fs.statSync(src).size, dest, {
    onProgress: (p) => seen.push(p.received)
  })

  assert.strictEqual(sha256Of(dest), sha)
  assert.strictEqual(got.size, fs.statSync(src).size)
  assert.ok(seen.length >= 2, 'progress is reported per chunk')
})

test('a wrong hash is refused, not written', async (t) => {
  const src = tmp('release.zip')
  fs.writeFileSync(src, crypto.randomBytes(4096))
  const real = sha256Of(src)
  const link = connect({ [real]: src })
  t.after(() => teardown(link))
  await waitFor(() => link.b.channels.size === 1, 'the channel to pair')

  const bogus = 'ab'.repeat(32)
  const dest = tmp('pulled.zip')
  await assert.rejects(
    link.b.fetch(bogus, fs.statSync(src).size, dest),
    /does not hold|no peer served/)
  assert.strictEqual(fs.existsSync(dest), false)
})

test('a file nobody holds fails the fetch instead of hanging', async (t) => {
  const link = connect({})
  t.after(() => teardown(link))
  await waitFor(() => link.b.channels.size === 1, 'the channel to pair')

  await assert.rejects(
    link.b.fetch('cd'.repeat(32), 1024, tmp('pulled.zip')),
    /does not hold/)
})
