'use strict';
const test = require('node:test');
const assert = require('node:assert');

const planner = require('./planner');

test('planner: splitEnumerated keeps preamble/items/postamble apart', () => {
  const parts = planner.splitEnumerated(
    'Convert each length:\n1. 100 m\n2. 5000 m\n3. 4200 m\n\nAnswer with a number only.');
  assert.ok(parts);
  assert.strictEqual(parts.preamble, 'Convert each length:');
  assert.strictEqual(parts.items.length, 3);
  assert.strictEqual(parts.postamble, 'Answer with a number only.');
});

test('planner: splitEnumerated returns null below three labelled items', () => {
  assert.strictEqual(planner.splitEnumerated('Do this:\n1. a\n2. b'), null);
});

test('planner: normaliseInlineList rewrites a comma list losslessly', () => {
  const out = planner.normaliseInlineList('Name each: apple, bridge, comet, drum.');
  assert.ok(out);
  assert.match(out, /1\. apple/);
  assert.match(out, /4\. drum/);
});

test('planner: segment enumerated honours nTasks and duplicates the preamble', () => {
  const seg = planner.segment('Convert:\n1. a\n2. b\n3. c\n4. d', 2);
  assert.strictEqual(seg.length, 2);
  for (const s of seg) assert.match(s, /^Convert:/);
  const joined = seg.join(' ');
  for (const item of ['a', 'b', 'c', 'd']) assert.match(joined, new RegExp(item));
});

test('planner: referenceMap links asks to material and refuses stranded asks', () => {
  const prompt = 'Which group?\n[a1] total for Depot group 1\n[a2] total for Depot group 2\n\n[d1] Depot group 1\n440 220\n[d2] Depot group 2\n330 110';
  const map = planner.referenceMap(prompt);
  assert.ok(map);
  assert.strictEqual(Object.keys(map).length, 2);
  // An ask with no recoverable referent poisons the map.
  const bad = '[a1] total for Depot group 1\n[a2] the mystery value\n\n[d1] Depot group 1\n440 220';
  assert.strictEqual(planner.referenceMap(bad), null);
});

test('planner: globalContract detects format and entities', () => {
  const contract = planner.globalContract('Summarise the manifest table below. For a technical reader, output json.');
  assert.strictEqual(contract.format, 'json');
  assert.ok(contract.objective.length > 0);
});
