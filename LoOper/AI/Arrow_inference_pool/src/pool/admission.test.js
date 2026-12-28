'use strict';
const test = require('node:test');
const assert = require('node:assert');

const admission = require('./admission');

test('admission: enumerated batch admits with the operation duplicated', () => {
  const a = admission.admit('Convert each length:\n1. 100 m\n2. 5000 m\n3. 4200 m', {
    n_max: 4, n_workers: 4, min_items_per_fragment: 1,
  });
  assert.strictEqual(a.admitted, true);
  assert.strictEqual(a.path, 'enumerated');
  assert.strictEqual(a.n_tasks, 3);
  assert.deepStrictEqual(a.items, ['100 m', '5000 m', '4200 m']);
});

test('admission: inline list is normalised and admitted', () => {
  const a = admission.admit('Name each: apple, bridge, comet, drum.', {
    n_max: 4, n_workers: 4, min_items_per_fragment: 1,
  });
  assert.strictEqual(a.admitted, true);
  assert.strictEqual(a.normalised, true);
});

test('admission: rubric numbered lines are refused (not a batch)', () => {
  const a = admission.admit('Quality criteria:\n1. clarity\n2. length\n3. tone', {
    n_max: 4, n_workers: 4, min_items_per_fragment: 1,
  });
  assert.strictEqual(a.admitted, false);
  assert.match(a.reason, /not a batch/);
});

test('admission: a single composition is refused', () => {
  const a = admission.admit('Write an essay about the sea in 800 words:\n1. intro\n2. body\n3. conclusion', {
    n_max: 4, n_workers: 4, min_items_per_fragment: 1,
  });
  assert.strictEqual(a.admitted, false);
});

test('admission: too few items refuse', () => {
  const a = admission.admit('Convert:\n1. 100 m\n2. 5000 m', {
    n_max: 4, n_workers: 4, min_items_per_fragment: 1,
  });
  assert.strictEqual(a.admitted, false);
});

test('admission: reference shape admits', () => {
  const a = admission.admit(
    'Which group?\n[a1] total for Depot group 1\n[a2] total for Depot group 2\n\n[d1] Depot group 1\n440 220\n[d2] Depot group 2\n330 110',
    { n_max: 4, n_workers: 4, min_items_per_fragment: 1 });
  assert.strictEqual(a.admitted, true);
  assert.strictEqual(a.path, 'reference');
});

test('admission: unstructured prose refuses', () => {
  const a = admission.admit('Tell me about the history of the internet.', {
    n_max: 4, n_workers: 4, min_items_per_fragment: 1,
  });
  assert.strictEqual(a.admitted, false);
});
