'use strict';
const test = require('node:test');
const assert = require('node:assert');

const triage = require('./triage');

test('triage: empty result is DISCARD', () => {
  assert.strictEqual(triage.check('   ', {}).verdict, 'DISCARD');
});

test('triage: too short is RETRY', () => {
  assert.strictEqual(triage.check('hi', {}, { minTokens: 10 }).verdict, 'RETRY');
});

test('triage: too long is DISCARD', () => {
  const long = 'word '.repeat(200);
  assert.strictEqual(triage.check(long, {}, { maxTokens: 20 }).verdict, 'DISCARD');
});

test('triage: missing required items is RETRY', () => {
  const r = triage.check('The dog barked.', {}, { expectedItems: ['cat', 'mouse'], requiredFraction: 1.0 });
  assert.strictEqual(r.verdict, 'RETRY');
});

test('triage: coverage satisfied is PASS', () => {
  const r = triage.check('The cat and the mouse ran.', {}, { expectedItems: ['cat', 'mouse'], requiredFraction: 0.5, minTokens: 1 });
  assert.strictEqual(r.verdict, 'PASS');
});

test('triage: invalid JSON schema is RETRY', () => {
  const r = triage.check('not json', { expects: { format: 'json' } });
  assert.strictEqual(r.verdict, 'RETRY');
});

test('triage: itemCheck requires at least half the batch parsed', () => {
  const check = triage.itemCheck({ 1: 'apple', 2: 'bridge', 3: 'comet' });
  assert.strictEqual(check('1. fruit\n2. structure'), true);
  assert.strictEqual(check('1. fruit'), false);
});
