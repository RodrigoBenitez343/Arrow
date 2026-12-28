'use strict';
/**
 * benchmark_compare.js — monolithic model vs the subdivision (pool) protocol.
 *
 * Same model, same tasks. One arm answers the whole batch in one call; the
 * other arm fragments the batch across peer machines running the SAME model
 * and assembles the pieces. Grades both against per-item answer keys and
 * reports accuracy, wall time and token overhead (rho).
 *
 *   node benchmark_compare.js
 *
 * Env: ARROW_BENCH_SERVER (llama-server.exe), ARROW_BENCH_MODEL (.gguf),
 *      ARROW_BENCH_PORT. Defaults point at the bundled installer model.
 */
const { spawn } = require('node:child_process');
const fs = require('node:fs');
const path = require('node:path');

const { PoolNode } = require('./src/pool/node');
const { PoolEngine } = require('./src/pool/engine');
const { OpenAIBackend } = require('./src/pool/backend');
const consensus = require('./src/pool/consensus');

const SERVER = process.env.ARROW_BENCH_SERVER || 'd:/Arrow/LoOper/AI/bin/llama-server.exe';
const MODEL = process.env.ARROW_BENCH_MODEL || 'd:/Arrow/LoOper/AI/models/llama-3.2-3b-instruct-q8_0.gguf';
const PORT = Number(process.env.ARROW_BENCH_PORT || 18092);
const BASE = `http://127.0.0.1:${PORT}`;

const SWARM = { k_min: 1, k_max: 1, max_concurrency: 4, timeout_ms: 120000, hedge_fallback_ms: 60000, min_items_per_fragment: 1, n_fragments_max: 4, temperature: 0 };

const TASKS = [
  {
    name: 'unit-conversion',
    prompt: 'Convert each length from meters to kilometers. Give one answer per item, the number only.\n1. 1000 m\n2. 500 m\n3. 2500 m\n4. 750 m',
    items: { 1: '1000 m', 2: '500 m', 3: '2500 m', 4: '750 m' },
    keys: { 1: ['1'], 2: ['0.5'], 3: ['2.5'], 4: ['0.75'] },
    numeric: true,
  },
  {
    name: 'mammal-classify',
    prompt: 'For each animal, answer yes if it is a mammal and no otherwise. Give one word per item.\n1. cat\n2. dolphin\n3. shark\n4. eagle',
    items: { 1: 'cat', 2: 'dolphin', 3: 'shark', 4: 'eagle' },
    keys: { 1: ['yes'], 2: ['yes'], 3: ['no'], 4: ['no'] },
    numeric: false,
  },
  {
    name: 'double',
    prompt: 'Double each number. Give one answer per item, the number only.\n1. 2\n2. 7\n3. 12\n4. 30',
    items: { 1: '2', 2: '7', 3: '12', 4: '30' },
    keys: { 1: ['4'], 2: ['14'], 3: ['24'], 4: ['60'] },
    numeric: true,
  },
  {
    name: 'translate-es',
    prompt: 'Translate each word to Spanish. Give one answer per item, the word only.\n1. cat\n2. dog\n3. house\n4. water',
    items: { 1: 'cat', 2: 'dog', 3: 'house', 4: 'water' },
    keys: { 1: ['gato'], 2: ['perro'], 3: ['casa'], 4: ['agua'] },
    numeric: false,
  },
];

function approxTokens(text) {
  return Math.round((String(text).trim().match(/\S+/g) || []).length * 1.3);
}

function firstNumber(value) {
  const afterEq = String(value).includes('=') ? String(value).split('=').pop() : String(value);
  const m = afterEq.match(/-?\d+(?:\.\d+)?/);
  return m ? Number(m[0]) : null;
}

function normWord(value) {
  return String(value).toLowerCase().replace(/[^a-z0-9]+/g, '');
}

function itemCorrect(task, itemNum, value) {
  const expected = task.keys[itemNum];
  if (!value) return false;
  if (task.numeric) {
    const got = firstNumber(value);
    if (got === null) return false;
    return expected.some((k) => Math.abs(got - Number(k)) <= Math.max(0.02, 0.02 * Math.abs(Number(k))));
  }
  const norm = normWord(value);
  return expected.some((k) => norm.includes(normWord(k)));
}

function grade(task, text) {
  const parsed = consensus.parseItems(text, task.items);
  let correct = 0;
  const total = Object.keys(task.items).length;
  for (const n of Object.keys(task.items)) {
    if (itemCorrect(task, Number(n), parsed[Number(n)])) correct += 1;
  }
  return { correct, total, accuracy: correct / total, parsed };
}

function sleep(ms) { return new Promise((r) => setTimeout(r, ms)); }

async function healthy() {
  try { const r = await fetch(`${BASE}/health`, { signal: AbortSignal.timeout(2000) }); return r.ok; } catch (e) { return false; }
}

let proc = null;
async function ensureServer() {
  if (await healthy()) return true;
  if (!fs.existsSync(SERVER) || !fs.existsSync(MODEL)) return false;
  proc = spawn(SERVER, ['-m', MODEL, '--port', String(PORT), '--host', '127.0.0.1', '-c', '4096'], { stdio: 'ignore' });
  proc.on('error', () => {});
  for (let i = 0; i < 240; i += 1) {
    if (await healthy()) return true;
    await sleep(500);
  }
  return false;
}

async function waitFor(predicate, timeout = 15000) {
  return new Promise((resolve) => {
    const s = Date.now();
    const t = setInterval(() => {
      if (predicate() || Date.now() - s > timeout) { clearInterval(t); resolve(predicate()); }
    }, 20);
  });
}

// Monolithic: one call with the whole batch.
async function monolithic(backend, task) {
  const t0 = Date.now();
  const text = await backend.generate(task.prompt, { maxTokens: 256, temperature: 0 });
  const ms = Date.now() - t0;
  const g = grade(task, text);
  return { text, ms, promptTokens: approxTokens(task.prompt), grade: g };
}

// Fragmented: the pool splits the batch across K peers running the SAME model.
async function fragmented(task, K = 3) {
  // Counting backend: tallies the tokens the peers actually received.
  function countingBackend() {
    const inner = new OpenAIBackend({ baseUrl: BASE, model: 'llama-3.2-3b', timeoutMs: 180000 });
    const state = { calls: 0, promptTokens: 0 };
    return {
      state,
      model: 'llama-3.2-3b',
      async generate(prompt, opts) { state.calls += 1; state.promptTokens += approxTokens(prompt); return inner.generate(prompt, opts); },
    };
  }
  const origin = new PoolNode({ capacity: { cores: 1 }, heartbeatInterval: 100, gossipInterval: 100 });
  const peers = [];
  for (let i = 0; i < K; i += 1) {
    peers.push(new PoolNode({ capacity: { cores: 4, models: [`peer${i}:3b`] }, heartbeatInterval: 100, gossipInterval: 100 }));
  }
  await origin.start();
  for (const p of peers) await p.start();
  const b = countingBackend();
  const originEngine = new PoolEngine(origin, { answerFn: (a, o) => b.generate(a, o), backend: b, config: { swarm: SWARM } });
  origin.setEngine(originEngine);
  for (const p of peers) {
    const pb = countingBackend();
    const e = new PoolEngine(p, { answerFn: (a, o) => pb.generate(a, o), backend: pb, config: { swarm: SWARM } });
    p.setEngine(e);
    b.state.calls += 0; // origin state; peer states are separate; track peers via their own backend below
    p._benchBackend = pb;
  }
  try {
    for (const p of peers) await origin.connect(p.host, p.port);
    await waitFor(() => origin.peers().length >= K);
    const t0 = Date.now();
    const text = await originEngine.run(task.prompt);
    const ms = Date.now() - t0;
    const peerTokens = peers.reduce((s, p) => s + p._benchBackend.state.promptTokens, 0);
    const g = grade(task, text);
    const rho = (peerTokens / approxTokens(task.prompt)).toFixed(2);
    return { text, ms, promptTokens: peerTokens, rho, grade: g, attempts: originEngine.stats.attempts, local: originEngine.stats.local };
  } finally {
    origin.stop();
    for (const p of peers) p.stop();
  }
}

function clip(s) { const t = String(s || '').replace(/\s+/g, ' ').trim(); return t.length > 140 ? t.slice(0, 140) + '…' : t; }

(async () => {
  console.log('== Arrow pool benchmark: monolithic vs subdivision (same model) ==');
  console.log(`model: ${path.basename(MODEL)}  peers: 3  k_min=k_max=1\n`);
  if (!(await ensureServer())) {
    console.error('FATAL: could not start llama-server or find model. Set ARROW_BENCH_SERVER / ARROW_BENCH_MODEL.');
    process.exit(2);
  }
  const backend = new OpenAIBackend({ baseUrl: BASE, model: 'llama-3.2-3b', timeoutMs: 180000 });

  const rows = [];
  for (const task of TASKS) {
    process.stdout.write(`\n# ${task.name}\n`);
    const m = await monolithic(backend, task);
    const f = await fragmented(task, 3);
    rows.push({ task: task.name, m, f });
    console.log(`  monolithic : acc ${(m.grade.accuracy * 100).toFixed(0)}% (${m.grade.correct}/${m.grade.total})  ${m.ms} ms  ${m.promptTokens} tok`);
    console.log(`               text: ${clip(m.text)}`);
    console.log(`  fragmented : acc ${(f.grade.accuracy * 100).toFixed(0)}% (${f.grade.correct}/${f.grade.total})  ${f.ms} ms  ${f.promptTokens} tok  rho=${f.rho}  attempts=${f.attempts} local=${f.local}`);
    console.log(`               text: ${clip(f.text)}`);
  }

  console.log('\n== Summary ==');
  console.log('task                  monolithic  fragmented   speed   rho');
  for (const r of rows) {
    const ma = (r.m.grade.accuracy * 100).toFixed(0).padStart(3);
    const fa = (r.f.grade.accuracy * 100).toFixed(0).padStart(3);
    const speed = (r.m.ms / Math.max(1, r.f.ms)).toFixed(2);
    console.log(`${r.task.padEnd(22)} ${ma}%        ${fa}%        ${speed}x     ${r.f.rho}`);
  }

  console.log('\n== Verdict ==');
  const sameAcc = rows.every((r) => r.m.grade.accuracy === r.f.grade.accuracy);
  const slower = rows.every((r) => r.f.ms >= r.m.ms);
  const overhead = rows.reduce((s, r) => s + Number(r.f.rho), 0) / rows.length;
  console.log(`same accuracy on every task : ${sameAcc}`);
  console.log(`fragmented >= monolithic time on every task : ${slower}`);
  console.log(`mean token overhead (rho) : ${overhead.toFixed(2)}x  (1.0 = no overhead)`);
  if (proc) { try { proc.kill(); } catch (e) {} }
  process.exit(0);
})().catch((err) => { console.error(err); if (proc) { try { proc.kill(); } catch (e) {} } process.exit(1); });
