'use strict';
const test = require('node:test');
const assert = require('node:assert');

const { Scheduler, SpeedStats, TaskFailed } = require('./scheduler');
const { make } = require('./protocol');

function fakeNode(peers) {
  return {
    peers: () => peers,
    rttByPeer: () => new Map(peers.map((p) => [p.peerId, 0.01])),
    sendTo: () => true,
    table: { get: () => ({ pubkey: null }) },
  };
}

function buildPacket(attempt) {
  return make('TASK_ASSIGN', 'origin', {
    attempt_id: `t:${attempt}`,
    task: { instruction: 'do it', kind: 'generate', expects: { max_tokens: 64 } },
    constraints: {},
    deadline_ms: 5000,
  });
}

test('scheduler: SpeedStats learns tokens/s and estimates duration', () => {
  const s = new SpeedStats();
  s.observe('a', 'm', 100, 1000); // 100 tok/s
  assert.strictEqual(s.estimateS('a', 'm', 200), 2);
  s.observe('a', 'm', 200, 1000); // EMA -> 150 tok/s
  assert.ok(s.estimateS('a', 'm', 150) < 2);
});

test('scheduler: cooldowns gate availability', () => {
  const s = new SpeedStats();
  assert.strictEqual(s.busy('n'), false);
  s.recordBusy('n', 60);
  assert.strictEqual(s.busy('n'), true);
  s.recordSuccess('n');
  assert.strictEqual(s.busy('n'), false);
  s.recordUnavailable('n');
  assert.strictEqual(s.unavailable('n'), true);
  s.recordFailure('n');
  assert.strictEqual(s.recentlyFailed('n'), true);
});

function sleep(ms) {
  return new Promise((r) => setTimeout(r, ms));
}

async function waitFor(predicate, timeout = 3000) {
  const started = Date.now();
  while (!predicate() && Date.now() - started < timeout) await sleep(10);
  return predicate();
}

test('scheduler: runTask spreads replicas across distinct families and nodes', async () => {
  const peers = [
    { peerId: 'A', capacity: { models: ['llama3.2:3b'] } },
    { peerId: 'B', capacity: { models: ['qwen2.5:3b'] } },
    { peerId: 'C', capacity: { models: ['gemma2:2b'] } },
  ];
  const sched = new Scheduler({ node: fakeNode(peers), kMin: 2, kMax: 2, timeoutMs: 2000, hedgeFallbackMs: 500 });
  const p = sched.runTask('task', buildPacket, 64, () => true);
  // Deliver a result for each of the two in-flight attempts.
  for (const attempt of sched.attempts) {
    sched.deliverResult({
      sender: attempt.nodeId,
      payload: { attempt_id: attempt.attemptId, text: `ok-${attempt.nodeId}`, profile: { model_family: attempt.family }, telemetry: {} },
    });
  }
  const replicas = await p;
  assert.strictEqual(replicas.length, 2);
  assert.strictEqual(new Set(replicas.map((r) => r.nodeId)).size, 2);
  assert.strictEqual(new Set(replicas.map((r) => r.family)).size, 2);
});

test('scheduler: a rejected result is retried within k_max', async () => {
  const peers = [{ peerId: 'A', capacity: { models: ['llama3.2:3b', 'qwen2.5:3b'] } }];
  const sched = new Scheduler({ node: fakeNode(peers), kMin: 1, kMax: 2, timeoutMs: 2000, hedgeFallbackMs: 500 });
  let call = 0;
  const p = sched.runTask('task', buildPacket, 64, (text) => { call += 1; return call > 1; });
  // First result (t:0) fails the validator -> rejected -> retry launches t:1 on the other family.
  sched.deliverResult({ sender: 'A', payload: { attempt_id: 't:0', text: 'bad', profile: { model_family: 'llama3.2' }, telemetry: {} } });
  await waitFor(() => sched.attempts.some((a) => a.attemptId === 't:1'));
  sched.deliverResult({ sender: 'A', payload: { attempt_id: 't:1', text: 'good', profile: { model_family: 'qwen2.5' }, telemetry: {} } });
  const replicas = await p;
  assert.strictEqual(replicas.length, 1);
  assert.strictEqual(replicas[0].text, 'good');
  assert.ok(sched.attempts.some((a) => a.status === 'rejected'));
  assert.ok(sched.attempts.some((a) => a.status === 'accepted'));
});

test('scheduler: all-rejected returns degraded replicas rather than failing', async () => {
  const peers = [{ peerId: 'A', capacity: { models: ['llama3.2:3b'] } }];
  const sched = new Scheduler({ node: fakeNode(peers), kMin: 1, kMax: 1, timeoutMs: 2000, hedgeFallbackMs: 500 });
  const p = sched.runTask('task', buildPacket, 64, () => false);
  sched.deliverResult({ sender: 'A', payload: { attempt_id: 't:0', text: 'bad', profile: { model_family: 'llama3.2' }, telemetry: {} } });
  const replicas = await p;
  assert.strictEqual(replicas.length, 1);
  assert.strictEqual(replicas[0].degraded, true);
});

test('scheduler: no connected worker raises TaskFailed', async () => {
  const sched = new Scheduler({ node: fakeNode([]), kMin: 1, kMax: 1, timeoutMs: 1000, hedgeFallbackMs: 500 });
  await assert.rejects(() => sched.runTask('task', buildPacket, 64, () => true), (err) => {
    assert.ok(err instanceof TaskFailed);
    assert.strictEqual(err.reason, 'no_worker');
    return true;
  });
});

test('scheduler: a timed-out attempt is recorded and retried', async () => {
  const peers = [{ peerId: 'A', capacity: { models: ['llama3.2:3b', 'qwen2.5:3b'] } }];
  const sched = new Scheduler({ node: fakeNode(peers), kMin: 1, kMax: 2, timeoutMs: 1000, hedgeFallbackMs: 500 });
  const p = sched.runTask('task', buildPacket, 64, () => true);
  // The first attempt times out; wait for the retry (t:1) to be dispatched, then answer it.
  await waitFor(() => sched.attempts.some((a) => a.attemptId === 't:1'));
  sched.deliverResult({ sender: 'A', payload: { attempt_id: 't:1', text: 'late', profile: { model_family: 'qwen2.5' }, telemetry: {} } });
  const replicas = await p;
  assert.strictEqual(replicas.length, 1);
  assert.strictEqual(replicas[0].text, 'late');
  assert.ok(sched.timeouts >= 1);
});
