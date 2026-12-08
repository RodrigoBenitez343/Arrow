// seed.test.js - hashing a local file and matching it to a signed asset.
//
//   node --test LoOper/release_peer/lib/seed.test.js

const test = require('node:test')
const assert = require('node:assert')
const fs = require('fs')
const os = require('os')
const path = require('path')
const crypto = require('crypto')

const { sha256File, matchAsset } = require('./seed')

function scratch (name, bytes) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'arrow-seed-'))
  const file = path.join(dir, name)
  fs.writeFileSync(file, bytes)
  return file
}

test('a file is hashed in chunks, same as its bytes', () => {
  const bytes = crypto.randomBytes(3 * (1 << 20) + 7) // spans several reads
  const file = scratch('Arrow_setup.zip', bytes)
  assert.strictEqual(sha256File(file), crypto.createHash('sha256').update(bytes).digest('hex'))
})

test('the release this machine came from is recognised by size and hash', () => {
  const bytes = crypto.randomBytes(1024)
  const sha = crypto.createHash('sha256').update(bytes).digest('hex')
  const asset = matchAsset([{ name: 'Arrow_setup.zip', size: 1024, sha256: sha }],
    { size: 1024, sha256: sha })
  assert.strictEqual(asset.name, 'Arrow_setup.zip')
})

test('a same-size file with different bytes is refused', () => {
  const bytes = crypto.randomBytes(1024)
  const other = crypto.createHash('sha256').update(crypto.randomBytes(1024)).digest('hex')
  assert.strictEqual(matchAsset([{ name: 'x', size: 1024, sha256: other }],
    { size: 1024, sha256: bytes.toString('hex') }), null)
})

test('a different size is rejected before any hashing', () => {
  // sha256 is left empty on purpose: the size alone must decide.
  assert.strictEqual(matchAsset([{ name: 'x', size: 2048, sha256: 'aa' }],
    { size: 1024, sha256: '' }), null)
})
