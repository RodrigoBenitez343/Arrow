'use strict';
/**
 * pool_coverage_benchmark.js — distributed ComoRAG probe sweep with the REAL
 * bundled models: llama-3.2-3b (generation) + embeddinggemma-300M (peer-side
 * embedding), each peer holding a DIFFERENT private document.
 *
 * The question needs facts from all three peers; the origin must assemble a
 * complete grounded answer without any document leaving its peer. Reports
 * per-fact coverage.
 *
 *   node pool_coverage_benchmark.js
 *
 * Env: ARROW_BENCH_SERVER, ARROW_BENCH_MODEL, ARROW_EMBED_MODEL,
 *      ARROW_BENCH_PORT, ARROW_EMBED_PORT.
 */
const { spawn } = require('node:child_process');
const { PoolNode } = require('./src/pool/node');
const { PoolEngine } = require('./src/pool/engine');
const { OpenAIBackend } = require('./src/pool/backend');

const SERVER = process.env.ARROW_BENCH_SERVER || 'd:/Arrow/LoOper/AI/bin/llama-server.exe';
const MODEL = process.env.ARROW_BENCH_MODEL || 'd:/Arrow/LoOper/AI/models/llama-3.2-3b-instruct-q8_0.gguf';
const EMBED_MODEL = process.env.ARROW_EMBED_MODEL || 'd:/Arrow/LoOper/AI/models/embeddinggemma-300M-Q8_0.gguf';
const PORT = Number(process.env.ARROW_BENCH_PORT || 18096);
const EMBED_PORT = Number(process.env.ARROW_EMBED_PORT || 18097);
const BASE = `http://127.0.0.1:${PORT}`;
const EMBED_URL = `http://127.0.0.1:${EMBED_PORT}/v1/embeddings`;

const SWARM = {
  k_min: 1, k_max: 1, max_concurrency: 4,
  timeout_ms: 180000, hedge_fallback_ms: 90000,
  probe_rounds: 3, context_chunk_size: 1000, context_overlap: 200,
  context_top_k: 2, probe_max_tokens: 48, temperature: 0,
};

function sleep(ms) { return new Promise((r) => setTimeout(r, ms)); }

async function waitHealth(url, ms) {
  const s = Date.now();
  while (Date.now() - s < ms) {
    try { if ((await fetch(url + '/health')).ok) return true; } catch { /* not yet */ }
    await sleep(300);
  }
  return false;
}

// Real peer-side embedder over llama.cpp's OpenAI-compatible /v1/embeddings.
function llamaEmbedder(url) {
  return async (texts) => {
    const res = await fetch(url, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ input: texts, model: 'embedding' }),
    });
    if (!res.ok) throw new Error(`embedding endpoint ${res.status}`);
    const body = await res.json();
    return (body.data || []).map((d) => d.embedding || []);
  };
}

const DOCS = [
  { id: 'd0', kind: 'doc', text: 'The kettle boils in four minutes.' },
  { id: 'd1', kind: 'doc', text: 'The toaster takes two minutes.' },
  { id: 'd2', kind: 'doc', text: 'The oven preheats in ten minutes.' },
];
const QUESTION = 'How long does the kettle take, how long does the toaster take, and how long does the oven take?';
const CHECKS = [
  ['kettle', /(four|4)\s*minutes?/i],
  ['toaster', /(two|2)\s*minutes?/i],
  ['oven', /(ten|10)\s*minutes?/i],
];

(async () => {
  const gen = spawn(SERVER, ['-m', MODEL, '--port', String(PORT), '--host', '127.0.0.1', '-c', '4096'], { stdio: 'ignore' });
  const emb = spawn(SERVER, ['-m', EMBED_MODEL, '--port', String(EMBED_PORT), '--host', '127.0.0.1', '--embeddings', '-c', '512'], { stdio: 'ignore' });
  const okGen = await waitHealth(BASE, 120000);
  const okEmb = await waitHealth(`http://127.0.0.1:${EMBED_PORT}`, 120000);
  if (!okGen || !okEmb) {
    console.log(JSON.stringify({ error: 'servers failed to start', okGen, okEmb }));
    gen.kill(); emb.kill(); process.exit(1);
  }

  const backend = new OpenAIBackend({ baseUrl: BASE, model: 'local', timeoutMs: 180000 });
  const origin = new PoolNode({ capacity: { cores: 1 }, heartbeatInterval: 50, gossipInterval: 50 });
  const peers = [0, 1, 2].map(() => new PoolNode({ capacity: { cores: 4, models: ['llama-3.2-3b'] }, heartbeatInterval: 50, gossipInterval: 50 }));
  await origin.start();
  for (const p of peers) await p.start();

  const originEngine = new PoolEngine(origin, {
    answerFn: (a, o) => backend.generate(a, o), backend, config: { swarm: SWARM },
  });
  const peerEngines = peers.map((p) => new PoolEngine(p, {
    answerFn: (a, o) => backend.generate(a, o), backend, config: { swarm: SWARM },
  }));
  origin.setEngine(originEngine);
  peers.forEach((p, i) => p.setEngine(peerEngines[i]));
  const embedder = llamaEmbedder(EMBED_URL);
  peerEngines.forEach((e) => e.setEmbedder(embedder)); // peer-side embedding (bundled Gemma)

  try {
    for (const p of peers) await origin.connect(p.host, p.port);
    // wait until all three peers are known
    const t = Date.now();
    while (origin.peers().length < 3 && Date.now() - t < 10000) await sleep(100);
    const peerCount = origin.peers().length;

    const t0 = Date.now();
    const answer = await originEngine.probeRun(QUESTION, { documents: DOCS });
    const ms = Date.now() - t0;

    const coverage = {};
    for (const [name, re] of CHECKS) coverage[name] = re.test(String(answer));

    console.log(JSON.stringify({
      peerCount,
      ms,
      answer: String(answer),
      coverage,
      covered: Object.values(coverage).filter(Boolean).length,
      total: CHECKS.length,
    }, null, 2));
    process.exitCode = Object.values(coverage).every(Boolean) ? 0 : 2;
  } finally {
    origin.stop();
    for (const p of peers) p.stop();
    gen.kill(); emb.kill();
  }
})();
