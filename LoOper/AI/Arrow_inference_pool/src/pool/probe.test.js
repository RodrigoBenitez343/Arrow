'use strict';
const test = require('node:test');
const assert = require('node:assert');

const probe = require('./probe');

test('probe: supported rejects a claim whose number is absent from evidence', () => {
  assert.strictEqual(probe.supported('The answer is 42.', 'The answer is 41.'), false);
  assert.strictEqual(probe.supported('The answer is 42.', 'The answer is 42.'), true);
});

test('probe: supported rejects an invented name', () => {
  assert.strictEqual(probe.supported('The office is in Lisbon.', 'The office is in Amsterdam.'), false);
});

test('probe: supported passes on shared content words', () => {
  assert.strictEqual(probe.supported('Four minutes.', 'The kettle boils in four minutes.'), true);
});

test('probe: novel measures fresh content words', () => {
  assert.strictEqual(probe.novel('apple bridge', ''), 1);
  assert.strictEqual(probe.novel('apple bridge', 'apple'), 0.5);
});

test('probe: isSaturated is true when a fact adds nothing', () => {
  assert.strictEqual(probe.isSaturated('apple', ['apple bridge']), true);
  assert.strictEqual(probe.isSaturated('comet', ['apple bridge']), false);
});

test('probe: nextProbeOk rejects rephrasings', () => {
  const corpus = 'The kettle boils in four minutes.';
  const q = 'How long does the kettle take?';
  assert.strictEqual(probe.nextProbeOk(q, q, corpus), false);
});

test('probe: nextProbeOk rejects a probe using words the corpus lacks (fail-closed)', () => {
  const goal = 'How long does the kettle take?';
  assert.strictEqual(probe.nextProbeOk('What temperature does the kettle reach?', goal, 'unrelated words here'), false);
  assert.strictEqual(probe.nextProbeOk('What temperature does the kettle reach?', goal, 'The kettle boils in four minutes.'), true);
});
