'use strict';
const test = require('node:test');
const assert = require('node:assert');

const consensus = require('./consensus');

const items = { 1: 'apple', 2: 'bridge', 3: 'comet', 4: 'drum' };

test('consensus: parseItems reads labelled lines', () => {
  const parsed = consensus.parseItems('1. fruit\n2. structure\n3. rock\n4. instrument', items);
  assert.deepStrictEqual(parsed, { 1: 'fruit', 2: 'structure', 3: 'rock', 4: 'instrument' });
});

test('consensus: parseItems reads markdown table rows', () => {
  const parsed = consensus.parseItems('| 1 | fruit |\n| 2 | structure |', items);
  assert.strictEqual(parsed[1], 'fruit');
  assert.strictEqual(parsed[2], 'structure');
});

test('consensus: parseItems ignores echoes (value equals the item)', () => {
  const parsed = consensus.parseItems('1. apple\n2. bridge', { 1: 'apple', 2: 'bridge' });
  assert.deepStrictEqual(parsed, {});
});

test('consensus: voteKey normalises numbers and singulars', () => {
  assert.strictEqual(consensus.voteKey('1.5 km'), consensus.voteKey('1,5'));
  assert.strictEqual(consensus.voteKey('Aves'), consensus.voteKey('ave'));
});

test('consensus: voteItems picks the majority per item', () => {
  const replicas = [
    { text: '1. fruit\n2. structure\n3. rock', telemetry: {} },
    { text: '1. fruit\n2. bridge\n3. rock', telemetry: {} },
    { text: '1. fruit\n2. structure\n3. comet', telemetry: {} },
  ];
  const [text, report] = consensus.voteItems(replicas, items, [0, 1, 2]);
  assert.match(text, /1\. fruit/);
  assert.match(text, /2\. structure/);
  assert.match(text, /3\. rock/);
  assert.ok(report.items.length === 3);
});

test('consensus: selectWhole returns the least-degraded, most-complete replica', () => {
  const replicas = [
    { text: 'short', telemetry: {} },
    { text: 'a much longer answer here', telemetry: {} },
    { text: 'degraded answer', telemetry: { degraded: true } },
  ];
  const { chosen } = consensus.selectWhole(replicas);
  assert.strictEqual(chosen, 1);
});

test('consensus: normaliseItems writes one line per item', () => {
  const text = consensus.normaliseItems('1. fruit\n2. structure\n3. rock\n4. instrument', items);
  assert.match(text, /4\. instrument/);
});
