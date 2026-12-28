'use strict';
/**
 * pool/inference.test.js — REAL inference through the full pool, end to end.
 *
 * Spawns a local llama.cpp server (llama-server) serving a real GGUF model,
 * then runs three simulated peer machines, each backed by OpenAIBackend pointed
 * at that server, and assembles a real enumerated batch on the origin.
 *
 * Environment overrides:
 *   ARROW_TEST_LLAMA_SERVER  path to llama-server.exe (default: repo bundle)
 *   ARROW_TEST_MODEL         path to a chat GGUF (default: SmolLM-135M-Instruct)
 *   ARROW_TEST_PORT          port for the test server (default: 18091)
 *
 * Skips (rather than fails) when the binary or model is absent.
 */
const test = require('node:test');
const assert = require('node:assert');
const fs = require('node:fs');
const { spawn } = require('node:child_process');

const { PoolNode } = require('./node');
const { PoolEngine } = require('./engine');
const { OpenAIBackend } = require('./backend');

const SERVER = process.env.ARROW_TEST_LLAMA_SERVER || 'd:/Arrow/LoOper/AI/bin/llama-server.exe';
const MODEL = process.env.ARROW_TEST_MODEL || 'd:/Arrow/LoOper/AI/models/SmolLM-135M-Instruct.Q8_0.gguf';
const PORT = Number(process.env.ARROW_TEST_PORT || 18091);
const BASE = `http://127.0.0.1:${PORT}`;

const SWARM = {
  k_min: 1, k_max: 2, max_concurrency: 4,
  timeout_ms: 60000, hedge_fallback_ms: 30000,
  min_items_per_fragment: 1, n_fragments_max: 4, temperature: 0,
};

let proc = null;
let available = false;

function sleep(ms) {
  return new Promise((r) => setTimeout(r, ms));
}

async function healthy() {
  try {
    const r = await fetch(`${BASE}/health`, { signal: AbortSignal.timeout(2000) });
    return r.ok;
  } catch (e) {
    return false;
  }
}

async function ensureServer() {
  if (await healthy()) return true;
  if (!fs.existsSync(SERVER) || !fs.existsSync(MODEL)) return false;
  proc = spawn(SERVER, ['-m', MODEL, '--port', String(PORT), '--host', '127.0.0.1', '-c', '2048'], { stdio: 'ignore' });
  proc.on('error', () => {});
  for (let i = 0; i < 120; i += 1) {
    if (await healthy()) return true;
    await sleep(500);
  }
  return false;
}

test.before(async () => { available = await ensureServer(); });
test.after(() => { if (proc) { try { proc.kill(); } catch (e) { /* already gone */ } } });

function waitFor(predicate, timeout = 15000) {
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

function backendFor(model) {
  return new OpenAIBackend({ baseUrl: BASE, model, timeoutMs: 120000 });
}

test('inference: the test model answers a direct OpenAI-compatible call', { timeout: 120000 }, async (t) => {
  if (!available) return t.skip('llama-server or model not available');
  const body = { model: 'smollm', messages: [{ role: 'user', content: 'Answer in one word: 2 + 2 = ?' }], max_tokens: 20, temperature: 0 };
  const res = await fetch(`${BASE}/v1/chat/completions`, {
    method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body),
  });
  const data = await res.json();
  const text = data.choices[0].message.content;
  assert.ok(text && text.trim().length > 0, 'model produced an empty answer');
});

test('inference: three peer machines answer a real batch and the origin assembles it', { timeout: 180000 }, async (t) => {
  if (!available) return t.skip('llama-server or model not available');

  const origin = new PoolNode({ capacity: { cores: 1 }, heartbeatInterval: 100, gossipInterval: 100 });
  const m1 = new PoolNode({ capacity: { cores: 4, models: ['llama3.2:3b'] }, heartbeatInterval: 100, gossipInterval: 100 });
  const m2 = new PoolNode({ capacity: { cores: 4, models: ['qwen2.5:3b'] }, heartbeatInterval: 100, gossipInterval: 100 });
  const m3 = new PoolNode({ capacity: { cores: 4, models: ['smollm:135m'] }, heartbeatInterval: 100, gossipInterval: 100 });
  await origin.start();
  await m1.start();
  await m2.start();
  await m3.start();

  const originEngine = new PoolEngine(origin, {
    answerFn: (a, o) => backendFor('smollm').generate(a, o),
    backend: backendFor('smollm'),
    config: { swarm: SWARM },
  });
  const e1 = new PoolEngine(m1, { answerFn: (a, o) => backendFor('llama3.2:3b').generate(a, o), backend: backendFor('llama3.2:3b'), config: { swarm: SWARM } });
  const e2 = new PoolEngine(m2, { answerFn: (a, o) => backendFor('qwen2.5:3b').generate(a, o), backend: backendFor('qwen2.5:3b'), config: { swarm: SWARM } });
  const e3 = new PoolEngine(m3, { answerFn: (a, o) => backendFor('smollm:135m').generate(a, o), backend: backendFor('smollm:135m'), config: { swarm: SWARM } });
  origin.setEngine(originEngine);
  m1.setEngine(e1);
  m2.setEngine(e2);
  m3.setEngine(e3);

  try {
    await origin.connect(m1.host, m1.port);
    await origin.connect(m2.host, m2.port);
    await origin.connect(m3.host, m3.port);
    assert.strictEqual(await waitFor(() => origin.peers().length >= 3), true, 'origin did not see three peers');

    const out = await originEngine.run(
      'Answer each item with one short fact. Give one answer per item.\n1. cat\n2. dog\n3. house');
    assert.ok(out && out.trim().length > 0, 'assembled answer is empty');
    assert.ok(!out.includes('done('), 'answer came from the fake backend, not the model');
    assert.match(out, /1\./);
    assert.match(out, /2\./);
    assert.match(out, /3\./);
    // Peers really served: attempts were dispatched and nothing fell back locally.
    assert.ok(originEngine.stats.attempts >= 3, `expected >=3 attempts, got ${originEngine.stats.attempts}`);
    assert.strictEqual(originEngine.stats.local, 0, 'local rescue should not have been needed');
  } finally {
    origin.stop();
    m1.stop();
    m2.stop();
    m3.stop();
  }
});

test('inference: a solo machine answers the same batch locally with the real model', { timeout: 120000 }, async (t) => {
  if (!available) return t.skip('llama-server or model not available');
  const solo = new PoolNode({ capacity: { cores: 1 }, heartbeatInterval: 100, gossipInterval: 100 });
  await solo.start();
  const backend = backendFor('smollm');
  const engine = new PoolEngine(solo, {
    answerFn: (a, o) => backend.generate(a, o), backend, config: { swarm: SWARM },
  });
  solo.setEngine(engine);
  try {
    const out = await engine.run('Answer each item with one short fact. Give one answer per item.\n1. cat\n2. dog\n3. house');
    assert.ok(out && out.trim().length > 0);
    assert.ok(!out.includes('done('));
  } finally {
    solo.stop();
  }
});
