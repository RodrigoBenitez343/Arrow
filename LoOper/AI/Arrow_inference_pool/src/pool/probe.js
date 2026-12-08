'use strict';
/**
 * pool/probe.js — deterministic verification for the distributed ComoRAG sweep.
 *
 * Ported from LoOper's ComoRAG-lite (AI/arrow_native.py _probe_sweep): the
 * grounding, novelty, saturation and probe-reuse checks that survive at small
 * models because they are computed, never judged. A finding is pooled only
 * when it is grounded in the evidence it came from and it adds content words
 * the pool does not already hold.
 */

const WORD = /[a-z0-9]+/g;

// Words that carry no evidence either way: a short "yes, he knows Jenkins"
// must not be rejected for the words it shares with the question.
const ANSWER_WORDS = new Set((
  'yes no not he she it they his her their the and or of to in on for with is are was were has have had does do did can could known knows about over more than one two also from at by as that this these those'
).split(/\s+/));

/** Content words: lowercase, >2 chars, minus answer scaffolding. */
function terms(text) {
  return new Set(
    (String(text || '').toLowerCase().match(WORD) || [])
      .filter((w) => w.length > 2 && !ANSWER_WORDS.has(w))
  );
}

/** Capitalised words inside a sentence (names, places, tools). */
function named(claim) {
  const names = new Set();
  for (const sentence of String(claim || '').split(/(?<=[.!?])\s+|\n+/)) {
    const words = sentence.match(/[A-Za-z][A-Za-z0-9_.+-]*/g) || [];
    for (const word of words.slice(1)) {
      if (/[A-Z]/.test(word[0])) {
        const name = word.replace(/[^A-Za-z0-9_-]/g, '').toLowerCase();
        if (name.length > 2) names.add(name);
      }
    }
  }
  return names;
}

/**
 * Grounding without a judge: numbers and names in the claim must exist in the
 * evidence, and at least half of the claim's content words must be shared.
 */
function supported(claim, evidence) {
  const text = String(claim || '').trim();
  if (!text) return false;
  const nums = new Set(text.match(/\d+/g) || []);
  const names = named(text);
  const blocks = Array.isArray(evidence) ? evidence : [evidence];
  for (const raw of blocks) {
    const block = String(raw || '');
    const blockNums = new Set(block.match(/\d+/g) || []);
    if (nums.size && ![...nums].every((n) => blockNums.has(n))) continue;
    const covered = terms(block);
    if ([...names].some((n) => !covered.has(n))) continue;
    const want = terms(text);
    if (want.size && [...want].filter((w) => covered.has(w)).length / want.size < 0.5) continue;
    return true;
  }
  return false;
}

/** Share of a piece's content words the pool does not already have. */
function novel(piece, poolText) {
  const words = terms(piece);
  if (!words.size) return 0;
  const have = terms(poolText);
  let fresh = 0;
  for (const w of words) if (!have.has(w)) fresh += 1;
  return fresh / words.size;
}

/** True when a fact adds no new content word to the accumulated pool. */
function isSaturated(fact, facts) {
  const words = terms(fact);
  if (!words.size) return true;
  const have = terms((facts || []).join(' '));
  for (const w of words) if (!have.has(w)) return false;
  return true;
}

/**
 * A follow-up probe must ask something new (not a >80% rephrasing of the goal)
 * and use words the corpus actually contains (fail-closed anti-hallucination).
 */
function nextProbeOk(probe, goal, corpusText) {
  const p = String(probe || '').trim();
  if (p.length < 8) return false;
  const want = terms(p);
  if (!want.size) return false;
  const asked = terms(goal);
  let overlap = 0;
  for (const w of want) if (asked.has(w)) overlap += 1;
  if (overlap > 0.8 * want.size) return false;
  const corpus = terms(corpusText);
  for (const w of want) if (corpus.has(w)) return true;
  return false;
}

/** Prompt that turns accumulated facts into one answer. */
function composePrompt(question, facts) {
  return `Facts:\n${(facts || []).join('\n')}\n\nQuestion: ${question}\nAnswer:`;
}

/** Deterministic fallback when no model is available to compose. */
function fallbackJoin(facts) {
  return (facts || []).filter(Boolean).join('\n');
}

module.exports = {
  terms,
  supported,
  novel,
  isSaturated,
  nextProbeOk,
  composePrompt,
  fallbackJoin,
};
