'use strict';
/**
 * pool/probe_engine.test.js — end-to-end distributed probe sweep over WS:
 * origin embeds + pushes a document to a peer, the peer retrieves evidence
 * from the lease and returns a finding, origin verifies + composes, then the
 * lease is cleared. Fake embedder + fake backend (no real model needed).
 */
const test = require('node:test');
const assert = require('node:assert');

const { PoolNode } = require('./node');
const { PoolEngine } = require('./engine');

const SWARM = {
  k_min: 1, k_max: 1, max_concurrency: 4,
  timeout_ms: 5000, hedge_fallback_ms: 2000,
  probe_rounds: 3, context_chunk_size: 1000, context_overlap: 200,
  context_top_k: 2, probe_max_tokens: 64, temperature: 0.2,
};

function waitFor(predicate, timeout = 3000) {
  return new Promise((resolve) => {
    const started = Date.now();
    const timer = setInterval(() => {
      if (predicate() || Date.now() - started > timeout) {
        clearInterval(timer);
        resolve(predicate());
      }
    }, 20);
  });
}

// Deterministic bag-of-words embedder (content words -> hashed buckets, L2-normalised).
function fakeEmbedder(dim = 64) {
  return (texts) => texts.map((t) => {
    const v = new Array(dim).fill(0);
    for (const w of String(t).toLowerCase().match(/[a-z0-9]+/g) || []) {
      if (w.length <= 2) continue;
      let h = 0;
      for (let i = 0; i < w.length; i += 1) h = (h * 31 + w.charCodeAt(i)) >>> 0;
      v[h % dim] += 1;
    }
    const n = Math.sqrt(v.reduce((s, x) => s + x * x, 0)) || 1;
    return v.map((x) => x / n);
  });
}

test('probe: context is pushed, probed from the lease, assembled, then cleared', async () => {
  const origin = new PoolNode({ capacity: { cores: 1 }, heartbeatInterval: 50, gossipInterval: 50 });
  const worker = new PoolNode({ capacity: { cores: 4, models: ['llama3.2:3b'] }, heartbeatInterval: 50, gossipInterval: 50 });
  await origin.start();
  await worker.start();

  const workerBackend = {
    model: 'fake-model',
    async generate(prompt) {
      if (prompt.includes('kettle')) return 'Four minutes.';
      return 'Unknown.';
    },
  };
  const engine = new PoolEngine(origin, {
    answerFn: async () => '', // origin never composes further: a single fact suffices
    backend: { model: 'fake', async generate() { return ''; } },
    config: { swarm: SWARM },
  });
  const peerEngine = new PoolEngine(worker, {
    answerFn: async () => '',
    backend: workerBackend,
    config: { swarm: SWARM },
  });
  origin.setEngine(engine);
  worker.setEngine(peerEngine);
  // Embedding is peer-side (bundled embedding Gemma): the WORKER embeds.
  peerEngine.setEmbedder(fakeEmbedder());

  try {
    await origin.connect(worker.host, worker.port);
    assert.strictEqual(await waitFor(() => origin.peers().length >= 1), true);

    const doc = { id: 'manual', kind: 'doc', text: 'The kettle boils in four minutes.' };
    const out = await engine.probeRun('How long does the kettle take?', { documents: [doc] });
    assert.match(out, /four minutes/i);

    // The peer must have cleared the lease after the sweep (CONTEXT_CLEAR).
    assert.strictEqual(await waitFor(() => peerEngine.leases.size === 0), true);
  } finally {
    origin.stop();
    worker.stop();
  }
});

test('probe: a peer without an embedding model serves no facts', async () => {
  const origin = new PoolNode({ capacity: { cores: 1 }, heartbeatInterval: 50, gossipInterval: 50 });
  const worker = new PoolNode({ capacity: { cores: 4 }, heartbeatInterval: 50, gossipInterval: 50 });
  await origin.start();
  await worker.start();

  const engine = new PoolEngine(origin, {
    answerFn: async () => '',
    backend: { model: 'fake', async generate() { return ''; } },
    config: { swarm: SWARM },
  });
  const peerEngine = new PoolEngine(worker, {
    answerFn: async () => '',
    backend: { model: 'fake', async generate() { return 'Four minutes.'; } },
    config: { swarm: SWARM },
  });
  origin.setEngine(engine);
  worker.setEngine(peerEngine);
  // Neither node has an embedder: the peer refuses and the sweep yields no facts.
  try {
    await origin.connect(worker.host, worker.port);
    assert.strictEqual(await waitFor(() => origin.peers().length >= 1), true);
    const out = await engine.probeRun('How long does the kettle take?', {
      documents: [{ id: 'd', text: 'The kettle boils in four minutes.' }],
    });
    assert.strictEqual(out, '');
  } finally {
    origin.stop();
    worker.stop();
  }
});
