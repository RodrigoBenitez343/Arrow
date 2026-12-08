// seed.js - turning files already on disk into a seeder, and nothing else.
//
// An install that came from an installer zip holds no drive blocks, so the
// release peer had nothing to serve and the machine was a permanent leecher.
// Its bytes are on the disk though (Downloads, the extracted installer folder),
// and the signed manifest already names them by size and sha256. These two
// helpers are that decision: hash a candidate, match it against one asset.
//
// Pure enough to check without a peer, which is why they are not in peer.js.

const fs = require('fs')
const crypto = require('crypto')

// 1 MiB: a 4.5 GB installer must not be read into memory to be hashed.
const READ = 1 << 20

/** sha256 of a file, read in chunks. Throws only when the file cannot be read. */
function sha256File (file) {
  const hash = crypto.createHash('sha256')
  const fd = fs.openSync(file, 'r')
  const buf = Buffer.allocUnsafe(READ)
  // The position is tracked here and passed in every call: under Bare a `null`
  // position does NOT advance the read, so `readSync(fd, buf, 0, n, null)`
  // returns the first chunk forever and a 8-byte file hashes as a hung process.
  let pos = 0
  try {
    for (;;) {
      const read = fs.readSync(fd, buf, 0, READ, pos)
      if (!read) break
      hash.update(buf.subarray(0, read))
      pos += read
    }
  } finally {
    try { fs.closeSync(fd) } catch (err) {}
  }
  return hash.digest('hex')
}

/**
 * The asset a local file IS, or null.
 *
 * `assets` is what the signed manifest lists (`[{name, size, sha256, kind}]`).
 * Size first: hashing every candidate on a machine is the expensive part, and a
 * size that matches nothing cannot be the file.
 */
function matchAsset (assets, { size, sha256 }) {
  if (!Array.isArray(assets) || !size) return null
  for (const asset of assets) {
    if (!asset || asset.size !== size) continue
    if (asset.sha256 && String(asset.sha256).toLowerCase() !== String(sha256 || '').toLowerCase()) continue
    return asset
  }
  return null
}

module.exports = { sha256File, matchAsset }
