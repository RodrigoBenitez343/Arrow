'use strict';
/**
 * pool/engine.test.js — end-to-end: a request is fragmented, dispatched to
 * peers, answered by their local backends, and assembled by vote on the origin.
 * Run: node --test src/pool/engine.test.js
 */
const test = require('node:test');
const assert = require('node:assert');

const { PoolNode } = require('./node');
const { PoolEngine } = require('./engine');

const SWARM = {
  k_min: 1, k_max: 1, max_concurrency: 4,
  timeout_ms: 5000, hedge_fallback_ms: 2000,
  min_items_per_fragment: 1, n_fragments_max: 4, temperature: 0.2,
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

// A fake backend that answers each numbered item with "N. done(<item>)".
function itemBackend() {
  return {
    model: 'fake-model',
    async generate(prompt) {
      const lines = String(prompt).split('\n').map((l) => l.trim());
      const items = [];
      for (const line of lines) {
        const m = line.match(/^(\d+)\.\s+(.+)$/);
        if (m) items.push(m);
      }
      return items.map((m) => `${m[1]}. done(${m[2]})`).join('\n');
    },
  };
}

test('pool: enumerated batch is fragmented, answered by peers and assembled', async () => {
  const origin = new PoolNode({ capacity: { cores: 1 }, heartbeatInterval: 50, gossipInterval: 50 });
  const w1 = new PoolNode({ capacity: { cores: 8, models: ['llama3.2:3b'] }, heartbeatInterval: 50, gossipInterval: 50 });
  const w2 = new PoolNode({ capacity: { cores: 8, models: ['qwen2.5:3b'] }, heartbeatInterval: 50, gossipInterval: 50 });
  await origin.start();
  await w1.start();
  await w2.start();

  const backend = itemBackend();
  const engine = new PoolEngine(origin, { answerFn: (a, o) => backend.generate(a), backend, config: { swarm: SWARM } });
  const e1 = new PoolEngine(w1, { answerFn: (a, o) => backend.generate(a), backend: itemBackend(), config: { swarm: SWARM } });
  const e2 = new PoolEngine(w2, { answerFn: (a, o) => backend.generate(a), backend: itemBackend(), config: { swarm: SWARM } });
  origin.setEngine(engine);
  w1.setEngine(e1);
  w2.setEngine(e2);

  try {
    await origin.connect(w1.host, w1.port);
    await origin.connect(w2.host, w2.port);
    assert.strictEqual(await waitFor(() => origin.peers().length >= 2), true);

    const out = await engine.run('Convert each length to kilometres:\n1. 100 m\n2. 5000 m\n3. 4200 m');
    assert.match(out, /1\. done\(100 m\)/);
    assert.match(out, /2\. done\(5000 m\)/);
    assert.match(out, /3\. done\(4200 m\)/);
  } finally {
    origin.stop();
    w1.stop();
    w2.stop();
  }
});

test('pool: solo node answers locally through the same pipeline', async () => {
  const solo = new PoolNode({ capacity: { cores: 1 }, heartbeatInterval: 50, gossipInterval: 50 });
  await solo.start();
  const backend = itemBackend();
  const engine = new PoolEngine(solo, { answerFn: (a, o) => backend.generate(a), backend, config: { swarm: SWARM } });
  solo.setEngine(engine);
  try {
    const out = await engine.run('Convert each length to kilometres:\n1. 100 m\n2. 5000 m\n3. 4200 m');
    assert.match(out, /1\. done\(100 m\)/);
    assert.match(out, /3\. done\(4200 m\)/);
  } finally {
    solo.stop();
  }
});

test('pool: unstructured prose refuses and answers locally', async () => {
  const solo = new PoolNode({ capacity: { cores: 1 }, heartbeatInterval: 50, gossipInterval: 50 });
  await solo.start();
  const engine = new PoolEngine(solo, {
    answerFn: async (a) => `local(${a})`,
    backend: { model: 'fake', async generate(a) { return `local(${a})`; } },
    config: { swarm: SWARM },
  });
  solo.setEngine(engine);
  try {
    const out = await engine.run('Tell me about the history of the internet.');
    assert.ok(out.includes('local('));
  } finally {
    solo.stop();
  }
});
