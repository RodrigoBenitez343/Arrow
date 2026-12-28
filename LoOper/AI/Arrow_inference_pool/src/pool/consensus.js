'use strict';
/**
 * pool/consensus.js — per-item parse + vote + assembly (ported from
 * swarmbly_app orchestrator._parse_items/_vote_items/_select_whole).
 *
 * For an enumerated batch, each replica answers some subset of the items. We
 * parse each answer into {itemNumber -> value}, then vote per item (majority;
 * ties prefer labelled answers, then the best-ranked replica). When fewer than
 * half the items parse across replicas, we fall back to selecting one whole
 * replica.
 */

const STRIP = ' \t\r\n;:.,';
// A numbered label anywhere a label can start: line start or after whitespace,
// optional [/( opener, 1-3 digits, then ]/)/./:, optional bold markers, then
// whitespace. Matches Swarmbly's _LABEL_ANYWHERE (inline "…: 1. value 2. value").
const LABEL_PATTERN = '(?:^|(?<=\\s))[\\[(]?(\\d{1,3})[\\]).:]\\**\\s+';
const LABEL_ANYWHERE = new RegExp(LABEL_PATTERN, 'g');
const HAS_LABEL = new RegExp(LABEL_PATTERN);
const TABLE_ROW = /^\s*\|?\s*(\d{1,3})\s*\|(.+)\|\s*$/;
const SEPARATOR = /\s[:–—=→-]\s|:\s/;
const NUMBER = /\s*(-?\d+(?:[.,]\d+)?)(?!\d)/;

function strip(s) {
  return String(s || '').replace(/^\s+|\s+$/g, '');
}

function isHeaderOrSeparator(text) {
  const t = strip(text);
  return !t || /^[-:|\s]*$/.test(t) || /^(\|?\s*[-:]+\s*)+$/.test(t);
}

/** The answer value out of one line ("12.5 km", "value", "Item: value"). */
function itemValue(raw, itemText) {
  let value = String(raw || '').split('```')[0];
  value = value.replace(/\*\*|__/g, '').replace(/^\s+|\s+$/g, '');
  value = value.replace(/[.;,]+$/, '').replace(/^\s+|\s+$/g, '');
  // Strip a leading item label ("1. value") but never a decimal ("0.5"): the
  // closer must be followed by whitespace, as in Swarmbly's _RESIDUAL_LABEL.
  value = value.replace(/^[\[(]?\d{1,3}[\]).:]\**\s+/, '').replace(/^\s+|\s+$/g, '');
  const item = String(itemText || '').replace(/^\s+|\s+$/g, '').replace(/[.;,]+$/, '');
  if (value.toLowerCase().startsWith(item.toLowerCase())) {
    value = value.slice(item.length).replace(/^[\s.,:;:–—=→*_`"']+/, '').replace(/^\s+|\s+$/g, '');
  } else if (SEPARATOR.test(value)) {
    value = value.split(SEPARATOR).pop().replace(/^\s+|\s+$/g, '');
  }
  value = value.replace(/[.;,]+$/, '').replace(/^\s+|\s+$/g, '');
  if (!value || value.toLowerCase() === item.toLowerCase()) return '';
  if (isHeaderOrSeparator(value)) return '';
  return value;
}

/** A replica's answer per item: {itemNumber -> value}. */
function parseItems(text, items) {
  const found = {};
  const source = String(text || '');
  const matches = [];
  LABEL_ANYWHERE.lastIndex = 0;
  let m;
  while ((m = LABEL_ANYWHERE.exec(source)) !== null) {
    matches.push({ n: Number(m[1]), start: m.index, end: m.index + m[0].length });
  }
  for (let i = 0; i < matches.length; i += 1) {
    const { n, end } = matches[i];
    if (!(n in items) || n in found) continue;
    const nextStart = i + 1 < matches.length ? matches[i + 1].start : source.length;
    const lines = source.slice(end, nextStart).split('\n');
    let value = itemValue(lines[0], items[n]);
    if (!value && lines.length > 1) {
      const nxt = lines.slice(1).map((l) => l.replace(/^\s*[-*•]\s*/, '')).find((l) => strip(l));
      const bare = nxt ? strip(nxt) : '';
      const short = bare.split(/\s+/).length <= 12 && !bare.endsWith(':');
      value = nxt && short ? itemValue(bare, items[n]) : '';
    }
    if (value) found[n] = value;
  }
  // Markdown table rows whose first cell is the item number.
  for (const line of source.split('\n')) {
    const row = line.match(TABLE_ROW);
    if (!row) continue;
    const n = Number(row[1]);
    if (!(n in items) || n in found) continue;
    if (isHeaderOrSeparator(row[2])) continue;
    const cells = row[2].split('|').map((c) => strip(c)).filter((c) => c && c.toLowerCase() !== String(items[n]).toLowerCase().replace(/[.;,]+$/, ''));
    if (!cells.length || cells.every((c) => /^[-:]+$/.test(c))) continue;
    const value = itemValue(cells[cells.length - 1], items[n]) || cells[cells.length - 1];
    if (value && !isHeaderOrSeparator(value)) found[n] = value;
  }
  const missing = Object.keys(items).filter((n) => !(n in found)).map(Number);
  if (missing.length) {
    for (const line of source.split('\n')) {
      const bare = strip(line.replace(/^\s*[-*•]\s*/, ''));
      for (const n of missing) {
        const item = strip(String(items[n])).replace(/[.;,]+$/, '');
        if (!(n in found) && item && bare.toLowerCase().startsWith(item.toLowerCase())) {
          const value = itemValue(bare, items[n]);
          if (value) found[n] = value;
        }
      }
    }
  }
  // Renumbered from 1..k when nothing else matched.
  if (Object.keys(found).length === 0 && matches.length) {
    const order = Object.keys(items).map(Number).sort((a, b) => a - b);
    const labels = matches.map((mm) => mm.n);
    let run = 0;
    while (run < labels.length && labels[run] === run + 1) run += 1;
    if (run === order.length) {
      for (let i = 0; i < run; i += 1) {
        const end = i + 1 < matches.length ? matches[i + 1].start : source.length;
        const value = itemValue(source.slice(matches[i].end, end).split('\n')[0], items[order[i]]);
        if (value) found[order[i]] = value;
      }
    }
  }
  // No labels at all: one answer per line, in item order, exact count.
  if (Object.keys(found).length === 0 && matches.length === 0) {
    const order = Object.keys(items).map(Number).sort((a, b) => a - b);
    const lines = source.split('\n')
      .map((l) => strip(l.replace(/^\s*[-*•]\s*/, '')).replace(/[.;,]+$/, ''))
      .filter((l) => l && !['markdown', 'md', 'text'].includes(l.toLowerCase())
        && !l.endsWith(':') && !isHeaderOrSeparator(l));
    if (lines.length === order.length) {
      order.forEach((n, i) => {
        const value = itemValue(lines[i], items[n]);
        if (value) found[n] = value;
      });
    }
  }
  return found;
}

/** What two answers must share to count as the same vote. */
function voteKey(value) {
  let text = String(value).toLowerCase();
  if (text.includes('=')) text = text.split('=').pop();
  text = strip(text);
  const num = text.match(NUMBER);
  if (num) return `#${formatFloat(num[1].replace(',', '.'))}`;
  const key = text.replace(/[^\w]+/g, ' ').replace(/^\s+|\s+$/g, '');
  if (!key.includes(' ') && key.length > 3) {
    if (key.endsWith('es') && ['l', 'r', 'n', 'd'].includes(key[key.length - 3])) return key.slice(0, -2);
    if (key.endsWith('s')) return key.slice(0, -1);
  }
  return key;
}

function formatFloat(s) {
  const n = Number(s);
  if (!Number.isFinite(n)) return s;
  return n.toPrecision(12).replace(/\.?0+$/, '').replace(/\.$/, '');
}

/** Items that two replicas both answer, differently. */
function splitItems(replicas, items) {
  const a = parseItems(replicas[0].text, items);
  const b = parseItems(replicas[1].text, items);
  return Object.keys(items).map(Number).filter((n) => n in a && n in b && voteKey(a[n]) !== voteKey(b[n]));
}

function noAnswer(n, item) {
  return `${n}. ${strip(item)} — no answer`;
}

/** Normalise one replica's text to one "n. value" line per item. */
function normaliseItems(text, items, rejected = false) {
  const parsed = parseItems(text, items);
  if (Object.keys(parsed).length * 2 < Object.keys(items).length && !rejected) return text;
  return Object.keys(items).map(Number).sort((a, b) => a - b)
    .map((n) => (n in parsed ? `${n}. ${parsed[n]}` : noAnswer(n, items[n])))
    .join('\n');
}

/** Rank replicas for whole-replica selection. */
function selectWhole(replicas, meta = []) {
  const ranking = replicas
    .map((r, i) => ({ i, degraded: Boolean((r.telemetry || {}).degraded), words: String(r.text || '').split(/\s+/).length }))
    .sort((a, b) => (Number(a.degraded) - Number(b.degraded))
      || (b.words - a.words)
      || (a.i - b.i))
    .map((r) => r.i);
  const chosen = ranking[0];
  const report = {
    policy: 'select one whole replica (least degraded, most complete)',
    chosen: chosen,
    ranking,
  };
  return { chosen, report };
}

/** Majority vote per numbered item; null when replicas are unparseable. */
function voteItems(replicas, items, ranking = []) {
  const parsed = replicas.map((r) => parseItems(r.text, items));
  const total = parsed.reduce((sum, p) => sum + Object.keys(p).length, 0);
  if (total < 0.5 * Object.keys(items).length * replicas.length) return null;
  const rank = {};
  ranking.forEach((idx, pos) => { rank[idx] = pos; });
  const labelled = replicas.map((r) => HAS_LABEL.test(String(r.text || '')));
  const lines = [];
  const report = [];
  const missing = [];
  for (const n of Object.keys(items).map(Number).sort((a, b) => a - b)) {
    const votes = {};
    parsed.forEach((answers, idx) => {
      if (n in answers) {
        const key = voteKey(answers[n]);
        if (!votes[key]) votes[key] = [];
        votes[key].push(idx);
      }
    });
    if (!Object.keys(votes).length) {
      missing.push(n);
      lines.push(noAnswer(n, items[n]));
      continue;
    }
    const best = Object.values(votes).sort((a, b) => (b.length - a.length)
      || (b.reduce((s, i) => s + (labelled[i] ? 1 : 0), 0) - a.reduce((s, i) => s + (labelled[i] ? 1 : 0), 0))
      || (Math.min(...a.map((i) => rank[i] ?? 1e9)) - Math.min(...b.map((i) => rank[i] ?? 1e9))))[0];
    const winner = best.slice().sort((i, j) => (Number(!labelled[i]) - Number(!labelled[j])) || ((rank[i] ?? 1e9) - (rank[j] ?? 1e9)))[0];
    const value = parsed[winner][n];
    lines.push(`${n}. ${value}`);
    report.push({ item: n, value, agreement: Math.round((best.length / replicas.length) * 10000) / 10000, distinct_answers: Object.keys(votes).length });
  }
  return [lines.join('\n'), {
    policy: 'item vote: majority per numbered item, ties to numbered answers, then best-ranked replica',
    items: report,
    missing_items: missing,
    mean_item_agreement: report.length ? Math.round((report.reduce((s, r) => s + r.agreement, 0) / report.length) * 10000) / 10000 : null,
  }];
}

module.exports = {
  STRIP,
  parseItems,
  parseSingleItem: (text, item) => {
    const parsed = parseItems(text, { 1: item });
    if (1 in parsed) return parsed[1];
    for (const line of String(text || '').split('\n')) {
      const bare = strip(line.replace(/^\s*[-*•]\s*/, '').replace(/^\s*[\[(]?\d{1,3}[\]) .:]\s*/, ''));
      const value = itemValue(bare, item);
      if (value && value.toLowerCase() !== strip(item).toLowerCase()) return value;
    }
    return '';
  },
  itemValue,
  voteKey,
  splitItems,
  normaliseItems,
  selectWhole,
  voteItems,
  noAnswer,
};
