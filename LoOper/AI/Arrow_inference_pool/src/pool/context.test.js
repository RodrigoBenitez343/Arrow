'use strict';
const test = require('node:test');
const assert = require('node:assert');

const { chunkText, normaliseDocument, cosine, topK, ContextLeaseStore } = require('./context');
const { TaskCipher } = require('./crypto');

test('context: chunkText respects size and overlap', () => {
  assert.deepStrictEqual(chunkText('abcdefghij', 4, 2), ['abcd', 'cdef', 'efgh', 'ghij']);
});

test('context: chunkText returns one chunk under the size, empty for blank', () => {
  assert.deepStrictEqual(chunkText('hello', 100, 20), ['hello']);
  assert.deepStrictEqual(chunkText(''), []);
});

test('context: normaliseDocument builds stable chunk ids', () => {
  const doc = normaliseDocument({ id: 'a', text: 'one two three' }, { chunkSize: 4, overlap: 2 });
  assert.strictEqual(doc.id, 'a');
  assert.strictEqual(doc.kind, 'doc');
  assert.ok(doc.chunks.length >= 1);
  assert.match(doc.chunks[0].id, /^a#0$/);
});

test('context: cosine is 1 for identical vectors, 0 for orthogonal', () => {
  assert.strictEqual(cosine([1, 0], [1, 0]), 1);
  assert.strictEqual(cosine([1, 0], [0, 1]), 0);
});

test('context: topK ranks by cosine and honours seen', () => {
  const chunks = [{ id: 'c0', text: 'x' }, { id: 'c1', text: 'y' }, { id: 'c2', text: 'z' }];
  const vectors = [[1, 0], [0, 1], [0.9, 0.1]];
  const picked = topK(chunks, vectors, [1, 0], 2);
  assert.strictEqual(picked[0].chunk.id, 'c0');
  assert.strictEqual(picked[1].chunk.id, 'c2');
  const skip = topK(chunks, vectors, [1, 0], 2, new Set([0]));
  assert.strictEqual(skip[0].chunk.id, 'c2');
});

test('context: ContextLeaseStore put/get/clear with encryption', () => {
  const store = new ContextLeaseStore({ sweepIntervalMs: 100000 });
  const cipher = TaskCipher.generate();
  const keyHex = cipher.exportKey();
  const doc = { chunks: [{ id: 'd#0', text: 'The kettle boils in four minutes.' }], kind: 'doc' };
  const ciphertext = cipher.encrypt(Buffer.from(JSON.stringify(doc))).toString('hex');
  const embed = (texts) => texts.map(() => [1, 0]);
  store.put('s1', 'd', ciphertext, keyHex, 60000, embed);
  const got = store.get('s1', 'd');
  assert.strictEqual(got.chunks[0].text, doc.chunks[0].text);
  assert.deepStrictEqual(got.vectors, [[1, 0]]);
  assert.strictEqual(store.size, 1);
  store.clear('s1');
  assert.strictEqual(store.get('s1', 'd'), null);
  assert.strictEqual(store.size, 0);
  store.stop();
  cipher.shred();
});

test('context: ContextLeaseStore expires a doc by TTL', async () => {
  const store = new ContextLeaseStore({ sweepIntervalMs: 100000 });
  const cipher = TaskCipher.generate();
  const keyHex = cipher.exportKey();
  const doc = { chunks: [{ id: 'd#0', text: 'x' }], kind: 'doc' };
  const ciphertext = cipher.encrypt(Buffer.from(JSON.stringify(doc))).toString('hex');
  store.put('s1', 'd', ciphertext, keyHex, 5, (texts) => texts.map(() => [1]));
  await new Promise((r) => setTimeout(r, 25));
  assert.strictEqual(store.get('s1', 'd'), null);
  store.stop();
  cipher.shred();
});
