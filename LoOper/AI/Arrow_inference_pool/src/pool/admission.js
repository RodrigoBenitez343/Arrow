'use strict';
/**
 * pool/admission.js — plan admission (ported from swarmbly_app admission.py).
 *
 * A distributed plan is admitted only when the segmenter takes a *structural*
 * path: an enumerated batch of labelled items, or a question/material shape.
 * Anything else is refused and answered locally. Numbered lines are not a
 * batch by themselves: the shape must say so (data items + a stated operation).
 */

const planner = require('./planner');

const MIN_ITEMS = 3;
const MAX_ITEM_WORDS = 8;

const PER_ITEM = /\b(each|every|per[ -]item|respectively|cada|respectivamente|chaque|chacun|chacune|cada um|cada uma)\b/i;
const RUBRIC_HEADING = /\b(criteri[ao]s?|criterion|criteria|rubrics?|r[úu]bricas?|requisitos|requirements|instrucciones|instructions|pasos|steps|[ée]tapes|reglas|rules|guidelines|pautas|directrices|evaluaci[óo]n|evaluation|assessment|grading|calidad|quality|restricciones|constraints|notas|notes|objetivos|objectives|goals|consideraciones|considerations)\b/i;
const COMPOSITION = /\b(?:write|draft|compose|redact[ae]|redacte|escrib[ae]|elabor[ae]|[ée]cri(?:s|vez)|escreva|redija)\b[^.\n:]{0,40}?\b(texto|ensayo|discurso|art[íi]culo|carta|cuento|relato|poema|informe|reportaje|cr[óo]nica|columna|rese[ñn]a|declaraci[óo]n|essay|speech|article|letter|story|poem|report|blog|op-ed|editorial|essai|discours|lettre|histoire|texte|ensaio|reda[çc][ãa]o|text)\b/i;
const WORD_TARGET = /\b\d{2,5}\s*(?:words|palabras|palavras|mots)\b/i;

function isComposition(prompt) {
  return COMPOSITION.test(prompt || '') || WORD_TARGET.test(prompt || '');
}

/** Whether numbered lines form a batch of independent items. */
function batchShape(prompt, preamble) {
  const lines = (preamble || '').split('\n').map((l) => l.trim()).filter(Boolean);
  if (!lines.length) return [false, 'numbered lines with no operation stated before them'];
  const heading = lines[lines.length - 1];
  const lastParagraph = (preamble || '').trim().split('\n\n').pop() || '';
  const perItem = PER_ITEM.test(lastParagraph);
  if (RUBRIC_HEADING.test(heading) && !PER_ITEM.test(heading)) {
    return [false, 'the numbered lines are the criteria or instructions of one task, not a batch of items'];
  }
  if (isComposition(prompt) && !perItem) {
    return [false, 'a single composition (essay, speech, text of N words); its numbered lines describe that one answer'];
  }
  if (!perItem && !/[?:]$/.test(heading)) {
    return [false, 'no per-item operation is stated before the items'];
  }
  return [true, ''];
}

function itemTexts(parts) {
  return parts.items.map((item) => item.replace(/^\s*[\[(]?\d{1,3}[\]) .:]\s*/, ''));
}

/**
 * Decide whether (and how) a prompt may be fragmented.
 * Returns { admitted, path, reason, prompt, n_tasks, items }.
 */
function admit(prompt, { n_max = 4, n_workers = 0, min_items_per_fragment = 3 } = {}) {
  let candidate = String(prompt || '');
  let normalised = false;

  let enumerated = planner.splitEnumerated(candidate);
  if (!enumerated) {
    const rewritten = planner.normaliseInlineList(prompt);
    if (rewritten) {
      enumerated = planner.splitEnumerated(rewritten);
      if (enumerated) { candidate = rewritten; normalised = true; }
    }
  }

  const upper = Math.max(1, Math.min(Math.floor(n_max), Math.max(2, Math.floor(n_workers))));

  if (enumerated) {
    const [ok, why] = batchShape(candidate, enumerated.preamble);
    if (!ok) {
      return { admitted: false, path: 'none', reason: `not a batch: ${why}`, prompt, n_tasks: 1, normalised, items: [] };
    }
    const items = itemTexts(enumerated);
    let n = Math.min(upper, items.length, planner.suggestNTasks(candidate, upper));
    const per = Math.max(1, Math.floor(min_items_per_fragment));
    n = Math.min(n, Math.max(1, Math.ceil(items.length / per)));
    n = items.length >= 2 ? Math.max(2, n) : 1;
    if (n < 2) {
      return { admitted: false, path: 'enumerated', reason: 'too few items to fragment', prompt: candidate, n_tasks: 1, normalised, items };
    }
    return { admitted: true, path: 'enumerated', reason: `enumerated batch of ${items.length} items; the operation travels with every fragment`, prompt: candidate, n_tasks: n, normalised, items };
  }

  const mapping = planner.referenceMap(candidate);
  if (mapping) {
    const n = Math.min(upper, Object.keys(mapping).length);
    if (n >= 2) {
      return { admitted: true, path: 'reference', reason: 'questions linked to the material that answers them', prompt: candidate, n_tasks: n, normalised, items: [] };
    }
  }
  return { admitted: false, path: 'none', reason: 'no structural partition (only text slicing would split it; partial sub-requests are forbidden)', prompt, n_tasks: 1, normalised, items: [] };
}

module.exports = { admit, batchShape, isComposition, MIN_ITEMS, MAX_ITEM_WORDS };
