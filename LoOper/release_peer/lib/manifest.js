// Signed release manifests for Arrow.
//
// Ported from PeerHub (src/lib/server/updates.ts) so both apps verify a release
// the same way: a small JSON payload, canonicalised by ONE function and signed
// detached with the publisher's ed25519 device key. Signing and verifying share
// that function, so the two can never disagree about field order.
//
// Two differences from PeerHub, both because Arrow ships more than one file per
// build:
//   * `app` names the product, so one peer can carry arrow, peerhub and the
//     phone build without their manifests being confused for each other.
//   * every asset carries `kind`: `installer` is the file a machine runs,
//     `payload` is a file that must sit beside it (the MSI's external cabinets).

const b4a = require('b4a')
const sodium = require('sodium-native')

const RELEASE_FORMAT = 'arrow-release/1'
// A manifest is a small JSON blob. Anything bigger is not one.
const MAX_MANIFEST = 256 * 1024
const HEX64 = /^[0-9a-f]{64}$/i
const SIGNATURE_BYTES = 64
const KINDS = ['installer', 'payload']

function withinPath (value) {
  if (typeof value !== 'string' || !value.startsWith('/')) return null
  if (value.includes('\0') || value.split('/').includes('..')) return null
  return value
}

function plainName (value) {
  if (typeof value !== 'string') return null
  // Spaces are kept: installers are named "arrow.msi" / "Arrow Setup 1.2.0.exe".
  if (!/^[A-Za-z0-9._ -]{1,128}$/.test(value) || value === '.' || value === '..') return null
  return value
}

function assetOf (raw) {
  const path = withinPath(raw && raw.path)
  const name = plainName(raw && raw.name)
  const sha = typeof (raw && raw.sha256) === 'string' ? raw.sha256.toLowerCase() : ''
  if (!path || !name || !HEX64.test(sha)) return null
  if (typeof raw.platform !== 'string' || typeof raw.arch !== 'string') return null
  const kind = KINDS.includes(raw.kind) ? raw.kind : 'installer'
  const size = Math.round(Number(raw.size))
  if (!Number.isFinite(size) || size <= 0) return null
  return { platform: raw.platform, arch: raw.arch, kind, path, name, size, sha256: sha }
}

/**
 * The exact bytes a signature covers.
 *
 * One function for signing and for verifying, so the two can never disagree
 * about field order or optional fields.
 */
function payloadBytes (payload) {
  return Buffer.from(
    JSON.stringify({
      format: payload.format || RELEASE_FORMAT,
      app: payload.app,
      version: payload.version,
      notes: payload.notes == null ? '' : payload.notes,
      publishedAt: Math.round(Number(payload.publishedAt) || 0),
      assets: (payload.assets || []).map((asset) => ({
        platform: asset.platform,
        arch: asset.arch,
        kind: asset.kind || 'installer',
        path: asset.path,
        name: asset.name,
        size: Math.round(Number(asset.size) || 0),
        sha256: String(asset.sha256 || '').toLowerCase()
      }))
    }),
    'utf8'
  )
}

function signRelease (keyPair, payload) {
  const bytes = payloadBytes(payload)
  const signature = b4a.alloc(SIGNATURE_BYTES)
  sodium.crypto_sign_detached(signature, bytes, b4a.from(keyPair.secretKey))
  return {
    format: RELEASE_FORMAT,
    payload: bytes.toString('base64'),
    signer: b4a.toString(keyPair.publicKey, 'hex'),
    signature: b4a.toString(signature, 'hex')
  }
}

/**
 * Check a manifest's signature and shape.
 *
 * `expectedSigner` is the publisher this peer already trusts. The signer inside
 * the envelope is only used to pick the key that verifies it: a manifest that
 * says who signed it is not evidence of anything on its own.
 */
function verifyRelease (raw, expectedSigner) {
  let envelope
  try {
    envelope = JSON.parse(typeof raw === 'string' ? raw : raw.toString('utf8'))
  } catch (err) {
    throw new Error('Release manifest is not JSON')
  }
  if (!envelope || envelope.format !== RELEASE_FORMAT) {
    throw new Error('Not an Arrow release manifest')
  }

  const signer = typeof envelope.signer === 'string' ? envelope.signer.toLowerCase() : ''
  const signature = typeof envelope.signature === 'string' ? envelope.signature : ''
  const encoded = typeof envelope.payload === 'string' ? envelope.payload : ''
  if (!HEX64.test(signer) || !/^[0-9a-f]{128}$/i.test(signature) || !encoded) {
    throw new Error('Release manifest is malformed')
  }
  if (expectedSigner && signer !== String(expectedSigner).toLowerCase()) {
    throw new Error(`Release was signed by ${shortKey(signer)} but this peer trusts ${shortKey(expectedSigner)}`)
  }

  const bytes = Buffer.from(encoded, 'base64')
  const ok = sodium.crypto_sign_verify_detached(
    Buffer.from(signature, 'hex'),
    bytes,
    Buffer.from(signer, 'hex')
  )
  if (!ok) throw new Error('Release signature does not verify')

  let data
  try {
    data = JSON.parse(bytes.toString('utf8'))
  } catch (err) {
    throw new Error('Release payload is not JSON')
  }
  if (!data || data.format !== RELEASE_FORMAT) throw new Error('Release payload has the wrong format')
  if (typeof data.version !== 'string' || !/^[0-9A-Za-z][0-9A-Za-z.+-]{0,63}$/.test(data.version)) {
    throw new Error(`Release version is not usable: ${data && data.version}`)
  }
  if (!Array.isArray(data.assets) || data.assets.length === 0) {
    throw new Error('Release manifest lists no files')
  }

  const assets = []
  for (const entry of data.assets) {
    const asset = assetOf(entry)
    if (!asset) throw new Error('Release manifest has an unusable asset entry')
    assets.push(asset)
  }

  return {
    signer,
    payload: {
      format: RELEASE_FORMAT,
      app: typeof data.app === 'string' ? data.app : '',
      version: data.version,
      notes: typeof data.notes === 'string' ? data.notes : '',
      publishedAt: Math.round(Number(data.publishedAt) || 0),
      assets
    }
  }
}

function parseVersion (value) {
  const text = String(value == null ? '' : value).trim()
  const dash = text.indexOf('-')
  const core = dash === -1 ? text : text.slice(0, dash)
  const pre = dash === -1 ? '' : text.slice(dash + 1)
  const nums = core.split('.').map((part) => {
    const parsed = Number.parseInt(part, 10)
    return Number.isFinite(parsed) ? parsed : 0
  })
  while (nums.length < 3) nums.push(0)
  return { nums, pre }
}

/**
 * Compare two versions the way an updater has to: numerically, so 0.10.0 is not
 * "older" than 0.9.0 the way a string comparison claims, and a pre-release sorts
 * before its release.
 */
function compareVersions (a, b) {
  const left = parseVersion(a)
  const right = parseVersion(b)
  for (let i = 0; i < Math.max(left.nums.length, right.nums.length); i++) {
    const l = left.nums[i] || 0
    const r = right.nums[i] || 0
    if (l !== r) return l < r ? -1 : 1
  }
  if (left.pre === right.pre) return 0
  if (!left.pre) return 1
  if (!right.pre) return -1
  return left.pre < right.pre ? -1 : 1
}

/**
 * The next patch above a version: 1.2.12 -> 1.2.13.
 *
 * The test publish path needs a number the channel does not have yet. A value
 * derived from the app's own version only moves when a BUILD runs, so publishing
 * twice from the same build would re-announce the very version every peer already
 * has - and every check would correctly answer "current", which looks like a
 * broken funnel.
 */
function nextPatch (version) {
  const { nums } = parseVersion(version)
  while (nums.length < 3) nums.push(0)
  nums.length = 3
  nums[2] += 1
  return nums.join('.')
}

/** The files this machine runs, in the order the installer wants them. */
function assetsFor (payload, platform, arch) {
  return payload.assets.filter((asset) => asset.platform === platform && asset.arch === arch)
}

function installerFor (payload, platform, arch) {
  const all = assetsFor(payload, platform, arch)
  return all.find((asset) => asset.kind === 'installer') || all[0] || null
}

function shortKey (key) {
  return `${String(key).slice(0, 8)}…`
}

module.exports = {
  RELEASE_FORMAT,
  MAX_MANIFEST,
  KINDS,
  payloadBytes,
  signRelease,
  verifyRelease,
  compareVersions,
  nextPatch,
  assetsFor,
  installerFor,
  plainName,
  withinPath,
  shortKey
}
