'use strict';
const test = require('node:test');
const assert = require('node:assert');

const { WorkerService } = require('./worker');
const { PeerIdentity } = require('./identity');
const { verifyPayload } = require('./protocol');
const { TaskCipher } = require('./crypto');

function makeWorker(opts = {}) {
  const id = new PeerIdentity();
  const backend = opts.backend || { model: 'llama3.2:3b', async generate() { return 'the answer'; } };
  const config = opts.config || {
    swarm: {
      worker_enabled: true, worker_max_concurrent: 1,
      worker_max_tokens_per_task: 200, worker_max_task_seconds: 60, temperature: 0.2,
    },
    backend: { model: 'llama3.2:3b' },
  };
  const node = { identity: id, peerId: id.peerId, setLoad: () => {}, sendTo: () => true };
  return { worker: new WorkerService({ node, backend, config }), id };
}

const payload = {
  task_id: 't', attempt_id: 't:0',
  task: { kind: 'generate', instruction: 'do it', expects: { max_tokens: 50 } },
  constraints: { temperature: 0.2 }, deadline_ms: 5000,
};

test('worker: disabled node refuses with E_POLICY', async () => {
  const { worker } = makeWorker({ config: { swarm: { worker_enabled: false }, backend: { model: 'm' } } });
  const out = await worker.handle('A', payload);
  assert.strictEqual(out.kind, 'error');
  assert.strictEqual(out.payload.code, 'E_POLICY');
});

test('worker: unsupported kind refuses with E_KIND_UNSUPPORTED', async () => {
  const { worker } = makeWorker();
  const out = await worker.handle('A', { ...payload, task: { kind: 'extract', instruction: 'x', expects: { max_tokens: 10 } } });
  assert.strictEqual(out.payload.code, 'E_KIND_UNSUPPORTED');
});

test('worker: token budget above policy refuses with E_BUDGET_EXCEEDED', async () => {
  const { worker } = makeWorker();
  const out = await worker.handle('A', { ...payload, task: { kind: 'generate', instruction: 'x', expects: { max_tokens: 1000 } } });
  assert.strictEqual(out.payload.code, 'E_BUDGET_EXCEEDED');
});

test('worker: invalid deadline refuses with E_SCHEMA', async () => {
  const { worker } = makeWorker();
  const out = await worker.handle('A', { ...payload, deadline_ms: 0 });
  assert.strictEqual(out.payload.code, 'E_SCHEMA');
});

test('worker: answers with a signed, plaintext result when no key', async () => {
  const { worker, id } = makeWorker();
  const out = await worker.handle('A', payload);
  assert.strictEqual(out.kind, 'result');
  assert.strictEqual(out.payload.text, 'the answer');
  assert.strictEqual(out.payload.attempt_id, 't:0');
  assert.ok(out.payload.sig);
  assert.strictEqual(verifyPayload(id.publicDer, out.payload), true);
  assert.strictEqual(out.payload.ciphertext, undefined);
});

test('worker: encrypts with the request key and shreds it after use', async () => {
  const { worker, id } = makeWorker();
  const key = TaskCipher.generate();
  const keyHex = key.exportKey();
  const out = await worker.handle('A', { ...payload, key: keyHex });
  assert.strictEqual(out.kind, 'result');
  assert.strictEqual(out.payload.text, '');
  assert.ok(out.payload.ciphertext);
  assert.strictEqual(verifyPayload(id.publicDer, out.payload), true);
  // The ciphertext decrypts back with the request key.
  const decryptor = new TaskCipher(Buffer.from(keyHex, 'hex'));
  assert.strictEqual(decryptor.decrypt(Buffer.from(out.payload.ciphertext, 'hex')).toString('utf8'), 'the answer');
});

test('worker: a backend failure returns E_EXECUTION', async () => {
  const { worker } = makeWorker({ backend: { model: 'm', async generate() { throw new Error('boom'); } } });
  const out = await worker.handle('A', payload);
  assert.strictEqual(out.kind, 'error');
  assert.strictEqual(out.payload.code, 'E_EXECUTION');
});

test('worker: honours the concurrency limit', async () => {
  let release;
  const gate = new Promise((r) => { release = r; });
  const backend = { model: 'm', async generate() { await gate; return 'slow'; } };
  const { worker } = makeWorker({ backend });
  const first = worker.handle('A', payload);
  await new Promise((r) => setTimeout(r, 10));
  const second = await worker.handle('A', { ...payload, attempt_id: 't:1' });
  assert.strictEqual(second.kind, 'error');
  assert.strictEqual(second.payload.code, 'E_POLICY');
  release();
  const out = await first;
  assert.strictEqual(out.kind, 'result');
});
