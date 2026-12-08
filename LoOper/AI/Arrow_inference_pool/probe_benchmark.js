'use strict';
/**
 * probe_benchmark.js — the distributed ComoRAG probe sweep with a REAL model.
 *
 * Spawns llama-server (the bundled installer model), stands up an origin + one
 * peer (real inference backends, deterministic bag-of-words embedder standing
 * in for the peer's bundled embedding Gemma), pushes a context document, probes
 * it, and reports the assembled answer + whether it is grounded in the source.
 *
 *   node probe_benchmark.js
 *
 * Env: ARROW_BENCH_SERVER / ARROW_BENCH_MODEL / ARROW_BENCH_PORT.
 */
const { spawn } = require('node:child_process');
const { PoolNode } = require('./src/pool/node');
const { PoolEngine } = require('./src/pool/engine');
const { OpenAIBackend } = require('./src/pool/backend');

const SERVER = process.env.ARROW_BENCH_SERVER || 'd:/Arrow/LoOper/AI/bin/llama-server.exe';
const MODEL = process.env.ARROW_BENCH_MODEL || 'd:/Arrow/LoOper/AI/models/llama-3.2-3b-instruct-q8_0.gguf';
const PORT = Number(process.env.ARROW_BENCH_PORT || 18093);
const BASE = `http://127.0.0.1:${PORT}`;

const SWARM = {
  k_min: 1, k_max: 1, max_concurrency: 4,
  timeout_ms: 120000, hedge_fallback_ms: 60000,
  probe_rounds: 3, context_chunk_size: 1000, context_overlap: 200,
  context_top_k: 2, probe_max_tokens: 64, temperature: 0,
};

function waitFor(pred, ms) {
  return new Promise((resolve) => {
    const s = Date.now();
    const i = setInterval(async () => {
      let ok = false;
      try { ok = await pred(); } catch { ok = false; }
      if (ok || Date.now() - s > ms) { clearInterval(i); resolve(ok); }
    }, 100);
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

(async () => {
  const child = spawn(SERVER, ['-m', MODEL, '--port', String(PORT), '--host', '127.0.0.1', '-c', '4096'], { stdio: 'ignore' });
  const ready = await waitFor(async () => {
    try { return (await fetch(`${BASE}/health`)).ok; } catch { return false; }
  }, 90000);
  if (!ready) {
    console.log('llama-server failed to start');
    child.kill();
    process.exit(1);
  }

  const backend = new OpenAIBackend({ baseUrl: BASE, model: 'local', timeoutMs: 120000 });
  const origin = new PoolNode({ capacity: { cores: 1 }, heartbeatInterval: 50, gossipInterval: 50 });
  const peer = new PoolNode({ capacity: { cores: 4, models: ['llama-3.2-3b'] }, heartbeatInterval: 50, gossipInterval: 50 });
  await origin.start();
  await peer.start();

  const originEngine = new PoolEngine(origin, {
    answerFn: (a, o) => backend.generate(a, o), backend, config: { swarm: SWARM },
  });
  const peerEngine = new PoolEngine(peer, {
    answerFn: (a, o) => backend.generate(a, o), backend, config: { swarm: SWARM },
  });
  origin.setEngine(originEngine);
  peer.setEngine(peerEngine);
  peerEngine.setEmbedder(fakeEmbedder()); // peer-side embedding (bundled Gemma stand-in)

  try {
    await origin.connect(peer.host, peer.port);
    await waitFor(() => origin.peers().length >= 1, 5000);

    const doc = { id: 'manual', kind: 'doc', text: 'The kettle boils in four minutes.' };
    const t0 = Date.now();
    const out = await originEngine.probeRun('How long does the kettle take?', { documents: [doc] });
    const ms = Date.now() - t0;
    const grounded = /four minutes/i.test(String(out));
    console.log(JSON.stringify({ answer: String(out), ms, grounded }, null, 2));
    process.exitCode = grounded ? 0 : 2;
  } finally {
    origin.stop();
    peer.stop();
    child.kill();
  }
})();
