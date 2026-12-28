'use strict';
/**
 * pool/triage.js — mechanical per-result predicate (ported from swarmbly_ref
 * triage.py). No judge, no model: non-empty, token bounds, required-item
 * coverage and schema compliance. A failure is RETRY (isolate and re-run),
 * then DISCARD.
 */

const consensus = require('./consensus');

function approxTokens(text) {
  const words = String(text || '').trim().match(/\S+/g) || [];
  return Math.round(words.length * 1.3);
}

/**
 * Returns { verdict: 'PASS'|'RETRY'|'DISCARD', reason }.
 * expectedItems: list of item texts that must appear in the answer.
 */
function check(resultText, task = {}, opts = {}) {
  const { expectedItems = [], minTokens = 10, maxTokens = 2000, requiredFraction = 1.0 } = opts;
  if (!resultText || !String(resultText).trim()) return { verdict: 'DISCARD', reason: 'empty result' };
  const n = approxTokens(resultText);
  if (n < minTokens) return { verdict: 'RETRY', reason: `too short (${n} tok < ${minTokens})` };
  if (n > maxTokens) return { verdict: 'DISCARD', reason: `too long (${n} tok > ${maxTokens})` };
  if (expectedItems.length) {
    const lower = String(resultText).toLowerCase();
    const hits = expectedItems.filter((it) => lower.includes(String(it).toLowerCase())).length;
    const need = Math.max(1, Math.round(requiredFraction * expectedItems.length));
    if (hits < need) {
      const missing = expectedItems.filter((it) => !lower.includes(String(it).toLowerCase())).slice(0, 4);
      return { verdict: 'RETRY', reason: `covers ${hits}/${expectedItems.length} items (need ${need}); missing: ${missing.join(', ')}` };
    }
  }
  const format = (task.expects && task.expects.format) || '';
  if (format === 'json') {
    try { JSON.parse(resultText); } catch (e) { return { verdict: 'RETRY', reason: 'invalid JSON schema' }; }
  }
  return { verdict: 'PASS', reason: 'ok' };
}

/** Per-item quality gate: at least half the batch's items answered. */
function itemCheck(items) {
  const need = Math.max(1, Math.ceil(Object.keys(items).length / 2));
  return (text) => Object.keys(consensus.parseItems(text, items)).length >= need;
}

module.exports = { check, itemCheck, approxTokens };
