// A release replica can be unusable without looking broken: its file index
// points at a blob block past the end of its own blob core. Hypercore refuses
// an index beyond its head, so every get() answers BLOCK_NOT_AVAILABLE and no
// peer can push that block in - the channel is unreadable, and the machine
// cannot seed anything, until the store is replaced.
//
// Seen in the field as `drive version 106, nothing new` for two weeks with a
// peer connected the whole time: metadata head 106, blob head 451129, live
// manifest at block 498995.
//
// Kept pure so the comparison can be checked without a store.

function staleReplicaReason ({ writable, blobBlock, blobHead, peers }) {
  // A writer owns its drive: it can always rewrite the pointer, never rebuild.
  if (writable) return ''
  if (!blobBlock || blobBlock.blockOffset === undefined) return ''
  if (blobBlock.blockOffset < blobHead) return ''
  // Nothing to re-sync from. A brand new store (no index yet) is not stale
  // either, and an offline one must not lose what it holds.
  if (!peers) return ''
  return `manifest block ${blobBlock.blockOffset} is past this store's blob head ${blobHead}`
}

module.exports = { staleReplicaReason }
