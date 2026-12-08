// stale.test.js - the replica invariant, checked without a corestore.
//
//   node --test LoOper/release_peer/lib/stale.test.js

const test = require('node:test')
const assert = require('node:assert')

const { staleReplicaReason } = require('./stale')

test('a store with no index yet is new, not stale', () => {
  assert.strictEqual(
    staleReplicaReason({ writable: false, blobBlock: null, blobHead: 0, peers: 3 }), '')
})

test('a head past the manifest block is healthy', () => {
  assert.strictEqual(staleReplicaReason({
    writable: false, blobBlock: { blockOffset: 10 }, blobHead: 11, peers: 1
  }), '')
})

test('a head behind the manifest block, with a peer, is stale', () => {
  assert.match(staleReplicaReason({
    writable: false, blobBlock: { blockOffset: 498995 }, blobHead: 451129, peers: 1
  }), /498995.*451129/)
})

test('alone, the same replica is left alone - there is nothing to re-sync from', () => {
  assert.strictEqual(staleReplicaReason({
    writable: false, blobBlock: { blockOffset: 498995 }, blobHead: 451129, peers: 0
  }), '')
})

test('a publisher is never rebuilt', () => {
  assert.strictEqual(staleReplicaReason({
    writable: true, blobBlock: { blockOffset: 498995 }, blobHead: 451129, peers: 1
  }), '')
})
