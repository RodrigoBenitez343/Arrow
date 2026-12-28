'use strict';
/**
 * pool/planner.js — deterministic fragment planner (ported from swarmbly_v0).
 *
 * Turns a prompt into a global contract (Gamma) and a set of micro-task
 * instruction strings. Only structural partitions are produced: an enumerated
 * batch (labelled items) or a question/material shape. Otherwise the prompt is
 * split into token-balanced sentence groups only when the caller insists.
 *
 * No model is called here; everything is reproducible and offline.
 */

const STOPWORDS = new Set(
  'the a an and or of to in for with on at by from as is are was were be been ' +
  'this that these those it its he she they we you i not no but if then than ' +
  'so such also which who whom whose el la los las un una unos unas de del que y o ' +
  'para por con en se su sus al es son ser estar está están'.split(/\s+/)
);

// Item label: "1.", "1)", "[01]", "(01)", "01:" (needs the following text).
const ITEM_LABEL_RE = /^\s*[\[(]?(\d{1,3})[\]) .:]\s+/m;
// Bracket label for question/material units (alphanumeric or numeric).
const LABELLED_LINE_RE = /^\s*[\[(]([A-Za-z][\w-]{0,30}|\d{1,3})[\])]\s*(.*)$/;
// A standalone numeric value (not a digit inside a word/label).
const VALUE_RE = /(?<![\w.])\d[\d,]*(?:\.\d+)?(?![\w])/g;

const WORD = /[a-z0-9áéíóúñü]+/g;

function splitSentences(text) {
  return String(text || '')
    .split(/(?<=[.!?])\s+(?=[A-Z0-9"'¿¡])/m)
    .map((s) => s.trim())
    .filter(Boolean);
}

function approxTokens(text) {
  const words = String(text || '').trim().match(/\S+/g) || [];
  return Math.round(words.length * 1.3);
}

function contentWords(text) {
  return (String(text).toLowerCase().match(WORD) || [])
    .filter((w) => !STOPWORDS.has(w) && w.length > 1);
}

function coupling(a, b) {
  const wa = new Set(contentWords(a));
  const wb = new Set(contentWords(b));
  if (!wa.size || !wb.size) return 0;
  let inter = 0;
  for (const w of wa) if (wb.has(w)) inter += 1;
  return inter / Math.min(wa.size, wb.size);
}

// ---------------------------------------------------------------------------
// Enumerated batches
// ---------------------------------------------------------------------------

function splitEnumerated(prompt) {
  const text = String(prompt || '');
  const matches = [];
  const re = new RegExp(ITEM_LABEL_RE.source, 'gm');
  let m;
  while ((m = re.exec(text)) !== null) matches.push(m);
  if (matches.length < 3) return null;
  const preamble = text.slice(0, matches[0].index).trim();
  const items = [];
  for (let i = 0; i < matches.length; i += 1) {
    const start = matches[i].index;
    const end = i + 1 < matches.length ? matches[i + 1].index : text.length;
    items.push(text.slice(start, end).trim());
  }
  // The last item's block runs to the end; cut at the first blank line.
  let postamble = '';
  const tail = items[items.length - 1];
  const cut = tail.indexOf('\n\n');
  if (cut !== -1) {
    items[items.length - 1] = tail.slice(0, cut).trim();
    postamble = tail.slice(cut).trim();
  }
  return { preamble, items, postamble };
}

// "op: a, b, c and d. rest" -> labelled lines (lossless), or null.
const INLINE_LIST_RE = /^(?<pre>.*?:)\s*(?<items>[^:.;\n]+?(?:,\s*[^:.;\n]+?){2,}(?:,?\s+(?:and|y|e)\s+[^:.;\n]+?)?)(?<post>\.(?:\s.*)?|\s*)$/is;

function normaliseInlineList(prompt) {
  const text = String(prompt || '').trim();
  if (/\n1\.|\n1\)/.test(text)) return null;
  const match = text.match(INLINE_LIST_RE);
  if (!match) return null;
  const raw = match.groups.items.trim().split(/,\s*|\s+(?:and|y|e)\s+/i);
  const items = raw.map((i) => i.trim().replace(/\.$/, '')).filter(Boolean);
  if (items.length < 3) return null;
  if (items.some((i) => i.split(/\s+/).length > 8)) return null;
  const pre = match.groups.pre.trim();
  const post = (match.groups.post || '').trim().replace(/^\./, '').trim();
  let out = `${pre}\n${items.map((item, n) => `${n + 1}. ${item}`).join('\n')}`;
  if (post) out += `\n\n${post}`;
  return out;
}

function segmentEnumerated(parts, nTasks) {
  const { preamble, items, postamble } = parts;
  const n = Math.max(1, Math.min(nTasks, items.length));
  const groups = Array.from({ length: n }, () => []);
  items.forEach((item, index) => {
    groups[Math.floor((index * n) / items.length)].push(item);
  });
  const head = preamble.trim();
  return groups.map((group) => {
    const body = group.join('\n');
    const tail = postamble.trim() || 'Give one answer per item, in item order.';
    return `${head}\n\n${body}\n\n${tail}`.trim();
  });
}

// ---------------------------------------------------------------------------
// Question/material shape
// ---------------------------------------------------------------------------

function contentSequence(text) {
  return (String(text).toLowerCase().match(/[\w']+/g) || [])
    .filter((tok) => tok.split('').every((c) => /[0-9]/.test(c)) || (
      /^[a-z]/.test(tok) && !STOPWORDS.has(tok) && tok.length > 2));
}

function labelledUnits(prompt) {
  // Stable integer keys in line order; a unit = the labelled line plus the
  // unlabelled lines beneath it (table rows under a section header).
  const out = {};
  let idx = 0;
  let cur = null;
  for (const line of String(prompt || '').split('\n')) {
    const match = line.match(LABELLED_LINE_RE);
    if (match) {
      idx += 1;
      cur = idx;
      out[cur] = line.trim();
    } else if (cur !== null && line.trim()) {
      out[cur] += ' ' + line.trim();
    } else if (!line.trim()) {
      cur = null;
    }
  }
  return out;
}

function countValues(text) {
  const m = text.match(VALUE_RE);
  return m ? m.length : 0;
}

function discriminatingTokens(material) {
  const owners = {};
  for (const [index, text] of Object.entries(material)) {
    for (const token of new Set(contentSequence(text))) {
      if (!owners[token]) owners[token] = new Set();
      owners[token].add(index);
    }
  }
  const out = {};
  for (const [token, units] of Object.entries(owners)) {
    if (units.size === 1) out[token] = [...units][0];
  }
  return out;
}

/** {askIndex: {materialIndex,...}} or null when the shape is absent/unlinkable. */
function referenceMap(prompt) {
  const units = labelledUnits(prompt);
  const asks = {};
  const material = {};
  for (const [index, text] of Object.entries(units)) {
    if (countValues(text) <= 1) asks[index] = text;
    else material[index] = text;
  }
  if (Object.keys(asks).length < 2 || Object.keys(material).length === 0) return null;
  const names = discriminatingTokens(material);
  if (!Object.keys(names).length) return null;
  const mapping = {};
  for (const [askIndex, askText] of Object.entries(asks)) {
    const hits = new Set();
    for (const token of new Set(contentSequence(askText))) {
      if (names[token]) hits.add(names[token]);
    }
    if (!hits.size) return null; // one stranded ask poisons the map
    mapping[askIndex] = hits;
  }
  return mapping;
}

function segmentByReference(prompt, nTasks, mapping) {
  // Reject overlapping referents (a covering, not a partition, is out of scope).
  const seen = new Set();
  for (const referents of Object.values(mapping)) {
    for (const r of referents) {
      if (seen.has(r)) return null;
      seen.add(r);
    }
  }
  const lines = String(prompt).split('\n');
  let blocks = Object.keys(mapping).sort((a, b) => Number(a) - Number(b))
    .map((ask) => [ask, ...Array.from(mapping[ask]).sort((a, b) => Number(a) - Number(b))]);
  // Unclaimed non-empty lines (preamble, format) ride with the nearest block.
  const claimed = new Set(blocks.flat());
  for (let index = 0; index < lines.length; index += 1) {
    if (claimed.has(String(index + 1)) || !lines[index].trim()) continue;
    let nearest = blocks[0];
    let best = Infinity;
    for (const block of blocks) {
      const d = Math.min(...block.map((i) => Math.abs(Number(i) - (index + 1))));
      if (d < best) { best = d; nearest = block; }
    }
    nearest.push(String(index + 1));
  }
  let groups = blocks.map((block) => Array.from(new Set(block)));
  while (groups.length > nTasks) {
    let si = 0;
    for (let i = 0; i < groups.length - 1; i += 1) {
      if (groups[i].length + groups[i + 1].length < groups[si].length + groups[si + 1].length) si = i;
    }
    groups[si] = Array.from(new Set([...groups[si], ...groups[si + 1]]));
    groups.splice(si + 1, 1);
  }
  while (groups.length < nTasks) {
    let li = 0;
    for (let i = 0; i < groups.length; i += 1) if (groups[i].length > groups[li].length) li = i;
    const block = groups[li];
    if (block.length < 2) return null;
    const half = Math.floor(block.length / 2);
    groups.splice(li, 1, block.slice(0, half), block.slice(half));
  }
  return groups
    .map((group) => group.map((i) => lines[Number(i) - 1]).join('\n').trim())
    .map((s) => s || 'Answer the request.')
    .filter(Boolean);
}

// ---------------------------------------------------------------------------
// Segmentation
// ---------------------------------------------------------------------------

function segment(prompt, nTasks) {
  const enumerated = splitEnumerated(prompt);
  if (enumerated) return segmentEnumerated(enumerated, nTasks);
  const mapping = referenceMap(prompt);
  if (mapping) {
    const grouped = segmentByReference(prompt, nTasks, mapping);
    if (grouped && grouped.length >= 2) return grouped;
  }
  // Token-balanced sentence packing (fallback; only reached when nTasks >= 2).
  const sentences = splitSentences(prompt);
  if (sentences.length >= nTasks) {
    const total = sentences.reduce((sum, s) => sum + approxTokens(s), 0);
    const quota = total / nTasks;
    const groups = [];
    let cursor = 0;
    for (let g = 0; g < nTasks; g += 1) {
      const groupsLeft = nTasks - g - 1;
      let take = 1;
      let acc = approxTokens(sentences[cursor]);
      while (cursor + take < sentences.length
        && sentences.length - (cursor + take) > groupsLeft
        && acc < quota) {
        acc += approxTokens(sentences[cursor + take]);
        take += 1;
      }
      groups.push(sentences.slice(cursor, cursor + take));
      cursor += take;
    }
    if (cursor < sentences.length) groups[groups.length - 1].push(...sentences.slice(cursor));
    return groups.map((g) => g.join(' '));
  }
  return [String(prompt).trim() || 'Answer the request.'];
}

// ---------------------------------------------------------------------------
// Global contract (Gamma)
// ---------------------------------------------------------------------------

const FORMAT_CUES = [
  ['json', /\bjson\b|\bschema\b/i],
  ['code', /\bcode\b|\bfunction\b|\bclass\b|\bmodule\b|\bpython\b|\bimplement\b/i],
  ['table', /\btable\b|\bcsv\b|\bcolumns?\b|\bspreadsheet\b/i],
  ['list', /\bbullet\b|\blist\b|\benumerate\b|\bitemi[sz]e\b/i],
  ['report', /\breport\b|\bsections?\b|\bwhitepaper\b|\bmemo\b|\bbrief\b/i],
  ['narrative', /\bstory\b|\bnarrative\b|\bpoem\b|\bscene\b/i],
];
const REGISTER_CUES = [
  ['casual', /\bcasual\b|\binformal\b|\bconversational\b|\bfriendly\b|\bplain english\b/i],
  ['formal', /\bformal\b|\bacademic\b|\bprofessional\b|\btechnical\b|\bexecutive\b|\brigorous\b/i],
];
const NEGATION_WINDOW = /(?:do not|don't|never|without|no|avoid|rather than|instead of)\s+(?:\w+\s+){0,3}$/i;
const AUDIENCE_RE = /\bfor (?:an?|the)?\s*([a-z][a-z -]{3,60}?)(?:\s+audience)?\s*(?:[.,;]|$)/i;
const LENGTH_RE = /\b(\d{2,5})\s*(word|token)s?\b/i;
const FORBID_RE = /(?:do not use|don't use|avoid(?: using)?|never mention|without using)\s+([^.;\n]{3,80})/gi;

function detectCue(cues, prompt, def) {
  const forbidden = new Set();
  for (const [label, pattern] of cues) {
    if (pattern.test(prompt) && NEGATION_WINDOW.test(prompt)) forbidden.add(label);
  }
  for (const [label, pattern] of cues) {
    if (forbidden.has(label)) continue;
    if (pattern.test(prompt)) return label;
  }
  return def;
}

function extractEntities(prompt, limit = 6) {
  // Capitalised proper-noun sequences (2+ words or a single capital not at sentence start).
  const found = [];
  const seen = new Set();
  const re = /\b[A-Z][a-záéíóúñ]+(?:\s+[A-Z][a-záéíóúñ]+){0,3}\b/g;
  let m;
  while ((m = re.exec(prompt)) !== null) {
    const token = m[0];
    const before = prompt.slice(0, m.index);
    if (/(^|[.!?]\s*)$/.test(before)) continue; // capitalised first word of a sentence
    const key = token.toLowerCase();
    if (!seen.has(key)) { seen.add(key); found.push(token); }
  }
  if (found.length) return found.slice(0, limit);
  // Fall back to the most frequent content words, natural case preserved.
  const freq = {};
  for (const w of contentWords(prompt)) freq[w] = (freq[w] || 0) + 1;
  return Object.entries(freq)
    .sort((a, b) => b[1] - a[1])
    .slice(0, 3)
    .map(([w]) => w);
}

function globalContract(prompt) {
  const text = String(prompt || '').trim();
  const sentences = splitSentences(text);
  const first = sentences[0] || text;
  const objective = first.split(/\s+/).slice(0, 24).join(' ');
  const audienceMatch = first.match(AUDIENCE_RE);
  const audience = audienceMatch ? audienceMatch[1].trim() : 'a technical reader';
  const format = detectCue(FORMAT_CUES, text, 'report');
  const register = detectCue(REGISTER_CUES, text, 'formal');
  let target = 320;
  const lengthMatch = text.match(LENGTH_RE);
  if (lengthMatch) {
    const value = Number(lengthMatch[1]);
    target = lengthMatch[2].toLowerCase() === 'word' ? Math.round(value * 1.3) : value;
  }
  target = Math.max(120, Math.min(target, 2000));
  const forbidden = [];
  FORBID_RE.lastIndex = 0;
  let fm;
  while ((fm = FORBID_RE.exec(text)) !== null) {
    const term = fm[1].trim().replace(/^["']|["']$/g, '');
    if (!forbidden.some((t) => t.toLowerCase() === term.toLowerCase())) forbidden.push(term);
  }
  for (const d of ['obviously', 'as an AI language model', 'in conclusion']) {
    if (!forbidden.some((t) => t.toLowerCase() === d.toLowerCase())) forbidden.push(d);
  }
  return {
    objective,
    audience,
    register,
    format,
    target_length_tokens: target,
    forbidden_terms: forbidden.slice(0, 6),
    canonical_entities: extractEntities(text),
    prompt_tokens: approxTokens(text),
  };
}

function suggestNTasks(prompt, maximum = 16) {
  const text = String(prompt || '');
  const enumRe = /^\s*(?:[-*•]|\d+[.)]|[\[(]\d{1,3}[\])])\s*/gm;
  const parts = text.split(enumRe).filter((u) => u.trim());
  const enumUnits = Math.max(0, parts.length - 1);
  if (enumUnits >= 2) return Math.max(2, Math.min(enumUnits, maximum));
  return Math.max(2, Math.min(Math.round(approxTokens(text) / 60) || 2, maximum));
}

module.exports = {
  STOPWORDS,
  splitSentences,
  approxTokens,
  contentWords,
  coupling,
  splitEnumerated,
  normaliseInlineList,
  segmentEnumerated,
  referenceMap,
  segmentByReference,
  segment,
  globalContract,
  suggestNTasks,
};
