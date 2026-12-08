'use strict';
/**
 * pool/context.js — ephemeral context lease for the distributed probe sweep.
 *
 * The origin owns the context; a peer holds a transient, RAM-only copy for the
 * duration of the probes that need it, then zeroes it. A document is chunked
 * on the origin (it owns the embedding model), shipped encrypted (AES-256-GCM
 * per session) together with its vectors, retrieved locally by the peer via
 * cosine, and destroyed on CONTEXT_CLEAR or TTL expiry. Nothing is written to
 * disk and the session key is crypto-shredded on clear/stop.
 */

const { TaskCipher } = require('./crypto');

const DEFAULT_CHUNK_SIZE = 1000;
const DEFAULT_OVERLAP = 200;

/** Overlapping character chunks (same shape as LoOper consolidation_chunk_size). */
function chunkText(text, size = DEFAULT_CHUNK_SIZE, overlap = DEFAULT_OVERLAP) {
  const body = String(text || '').trim();
  if (!body) return [];
  if (body.length <= size) return [body];
  const chunks = [];
  let start = 0;
  while (start < body.length) {
    // Skip a tail already fully covered by the previous chunk's overlap.
    if (start > 0 && start + overlap >= body.length) break;
    chunks.push(body.slice(start, start + size));
    const next = start + size - overlap;
    if (next <= start) break;
    start = next;
  }
  return chunks;
}

/** Turn a document into { id, kind, chunks:[{id,text}] } (no vectors yet). */
function normaliseDocument(doc, opts = {}) {
  const size = opts.chunkSize || DEFAULT_CHUNK_SIZE;
  const overlap = opts.overlap || DEFAULT_OVERLAP;
  const id = String((doc && doc.id) || 'doc');
  const text = String((doc && doc.text) || '');
  const chunks = chunkText(text, size, overlap)
    .map((t, i) => ({ id: `${id}#${i}`, text: t }));
  return { id, kind: (doc && doc.kind) || 'doc', chunks };
}

function cosine(a, b) {
  let dot = 0;
  let na = 0;
  let nb = 0;
  for (let i = 0; i < a.length; i += 1) {
    dot += a[i] * b[i];
    na += a[i] * a[i];
    nb += b[i] * b[i];
  }
  return (na && nb) ? dot / (Math.sqrt(na) * Math.sqrt(nb)) : 0;
}

/** Top-k chunk indices by cosine(query, vectors[i]), skipping `seen`. */
function topK(chunks, vectors, query, k = 2, seen = new Set()) {
  const scored = [];
  for (let i = 0; i < (vectors || []).length; i += 1) {
    if (seen.has(i)) continue;
    scored.push({ index: i, score: cosine(query, vectors[i]) });
  }
  scored.sort((a, b) => b.score - a.score || a.index - b.index);
  return scored.slice(0, k).map((s) => ({
    index: s.index,
    chunk: chunks[s.index],
    score: s.score,
  }));
}

/**
 * RAM-only store of received leases, keyed by session id then doc id. Each
 * session carries one TaskCipher that is shredded when the session is cleared.
 */
class ContextLeaseStore {
  constructor({ ttlMs = 10 * 60 * 1000, sweepIntervalMs = 30000 } = {}) {
    this.ttlMs = ttlMs;
    this._docs = new Map(); // sessionId -> Map<docId, {chunks, vectors, kind, expiresAt}>
    this._keys = new Map(); // sessionId -> TaskCipher
    this._timer = setInterval(() => this.sweep(), sweepIntervalMs);
    if (this._timer.unref) this._timer.unref();
  }

  /**
   * Peer side: decrypt one CONTEXT_PUSH payload, embed its chunks with the
   * peer's LOCAL embedding model, and hold the result in RAM. `embed` is a
   * (texts: string[]) => number[][]; without one the chunks stay unembedded.
   */
  put(sessionId, docId, ciphertext, keyHex, ttlMs, embed) {
    let cipher = this._keys.get(sessionId);
    if (!cipher) {
      cipher = new TaskCipher(Buffer.from(keyHex, 'hex'));
      this._keys.set(sessionId, cipher);
    }
    const plaintext = cipher.decrypt(Buffer.from(ciphertext, 'hex')).toString('utf8');
    const doc = JSON.parse(plaintext); // {chunks:[{id,text}], kind}
    const chunks = Array.isArray(doc.chunks) ? doc.chunks : [];
    const vectors = (typeof embed === 'function' && chunks.length)
      ? embed(chunks.map((c) => c.text))
      : [];
    if (!this._docs.has(sessionId)) this._docs.set(sessionId, new Map());
    this._docs.get(sessionId).set(docId, {
      chunks,
      vectors,
      kind: doc.kind,
      expiresAt: Date.now() + (Number(ttlMs) > 0 ? Number(ttlMs) : this.ttlMs),
    });
  }

  /** Return the live lease, or null when absent or expired (expiry deletes). */
  get(sessionId, docId) {
    const session = this._docs.get(sessionId);
    if (!session) return null;
    const doc = session.get(docId);
    if (!doc) return null;
    if (Date.now() > doc.expiresAt) {
      session.delete(docId);
      return null;
    }
    return doc;
  }

  /** Delete one session and shred its key (idempotent). */
  clear(sessionId) {
    this._docs.delete(sessionId);
    const cipher = this._keys.get(sessionId);
    if (cipher) {
      cipher.shred();
      this._keys.delete(sessionId);
    }
  }

  /** Number of live sessions (for diagnostics/tests). */
  get size() {
    return this._docs.size;
  }

  /** Expire dead docs; shred sessions left with nothing. */
  sweep() {
    const now = Date.now();
    const empty = [];
    for (const [sid, session] of this._docs) {
      for (const [docId, doc] of session) {
        if (now > doc.expiresAt) session.delete(docId);
      }
      if (session.size === 0) empty.push(sid);
    }
    for (const sid of empty) this.clear(sid);
  }

  /** Shred every session key and drop all leases. */
  stop() {
    if (this._timer) clearInterval(this._timer);
    for (const sid of [...this._keys.keys()]) this.clear(sid);
    this._docs.clear();
  }
}

module.exports = {
  DEFAULT_CHUNK_SIZE,
  DEFAULT_OVERLAP,
  chunkText,
  normaliseDocument,
  cosine,
  topK,
  ContextLeaseStore,
};
