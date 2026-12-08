'use strict';
/**
 * pool/packets.js — build wire packets from structured fields (ported from
 * swarmbly_app packets.py + worker.render_packet_prompt).
 *
 * The session id is a 16-byte CSPRNG that never leaves the requestor; task ids
 * are one-way BLAKE2b derivations. A packet carries a minimised contract
 * (Gamma), the task instruction and its expected output, sampling constraints
 * and a deadline. Nothing here is rendered from a packed-text session string.
 */

const crypto = require('node:crypto');

const OBJECTIVE_MAX_CHARS = 240;

function newSessionId() {
  return crypto.randomBytes(16);
}

function taskIdFor(sessionId, level, index) {
  const payload = Buffer.concat([sessionId, Buffer.from([level >> 8, level & 0xff, index >> 8, index & 0xff])]);
  return crypto.createHash('blake2b512').update(payload).digest('hex').slice(0, 32);
}

function attemptIdFor(taskId, attempt) {
  return `${taskId}:${attempt}`;
}

function minimalObjective(objective) {
  const text = String(objective || '').split(/\s+/).join(' ').trim();
  return text.slice(0, OBJECTIVE_MAX_CHARS);
}

/** Gamma for one fragment: only the entities that appear in it. */
function gammaFor(contract, objective, fragmentText, maxOutTokens) {
  const lowered = String(fragmentText || '').toLowerCase();
  const entities = (contract.canonical_entities || [])
    .filter((e) => lowered.includes(String(e).toLowerCase()))
    .map((e) => ({ name: e, canonical: e, role: '' }));
  return {
    v: 1,
    objective: minimalObjective(objective),
    audience: contract.audience || '',
    register: contract.register || 'formal',
    format: specFormat(contract.format),
    target_len: null,
    lexicon: { prefer: [], forbid: contract.forbidden_terms || [] },
    entities,
    style_seed: '',
    budget: { max_out_tokens: Math.floor(maxOutTokens) },
  };
}

function specFormat(fmt) {
  return ['prose', 'markdown', 'json', 'code'].includes(fmt) ? fmt : 'markdown';
}

/**
 * Build one TASK_ASSIGN payload for one attempt of one micro-task.
 */
function buildPacket(pp, gamma, sessionId, attempt, carries, positions, opts = {}) {
  const {
    maxTokens = 512,
    deadlineMs = 60000,
    temperature = 0.2,
    modelFamily = null,
    model = null,
    path = '',
    key = null,
  } = opts;
  const taskId = taskIdFor(sessionId, pp.level, pp.index);
  const predecessors = [];
  if (pp.consumes) {
    for (const dep of pp.depends_on || []) {
      const summary = carries && carries[dep];
      if (summary) {
        const pos = positions && positions[dep];
        predecessors.push({
          task_id: pos ? taskIdFor(sessionId, pos[0], pos[1]) : dep,
          summary,
          tokens: String(summary).split(/\s+/).length,
        });
      }
    }
  }
  const constraints = { temperature, top_p: 0.95, stop: [] };
  if (modelFamily) constraints.model_family = modelFamily;
  if (model) constraints.model = model;
  const packet = {
    task_id: taskId,
    attempt_id: attemptIdFor(taskId, attempt),
    contract: gamma,
    predecessors,
    task: {
      instruction: pp.instruction,
      kind: 'generate',
      expects: { format: gamma.format, min_tokens: 0, max_tokens: Math.floor(maxTokens) },
    },
    constraints,
    deadline_ms: Math.floor(deadlineMs),
    path: path || '',
  };
  // Per-request AES-256-GCM key: results are encrypted with it and the key is
  // crypto-shredded when the request closes (see crypto.js / engine.js).
  if (key) packet.key = String(key);
  return packet;
}

/** The exact prompt a worker feeds to its model (packet -> plain text). */
function renderPacketPrompt(message) {
  const parts = [];
  const contract = message.contract || {};
  if (Object.keys(contract).length) {
    const lines = ['Contract:'];
    if (contract.objective) lines.push(`Objective: ${contract.objective}`);
    if (contract.audience) lines.push(`Audience: ${contract.audience}`);
    if (contract.register) lines.push(`Register: ${contract.register}`);
    if (contract.format) lines.push(`Format: ${contract.format}`);
    const forbid = (contract.lexicon && contract.lexicon.forbid) || [];
    if (forbid.length) lines.push(`Avoid: ${forbid.join(', ')}`);
    const entities = contract.entities || [];
    if (entities.length) {
      lines.push(`Entities (use these exact names): ${entities.map((e) => e.canonical || e.name).join(', ')}`);
    }
    parts.push(lines.join('\n'));
  }
  for (const pred of message.predecessors || []) {
    if (pred && pred.summary) {
      parts.push(`[Context ${String(pred.task_id || '').slice(0, 8)}] ${pred.summary}`);
    }
  }
  const task = message.task || {};
  let instruction = String(task.instruction || '');
  const expects = task.expects || {};
  if (expects.format) instruction += `\nRespond in ${expects.format}.`;
  parts.push(`TASK:\n${instruction}`);
  return parts.join('\n\n');
}

module.exports = {
  newSessionId,
  taskIdFor,
  attemptIdFor,
  minimalObjective,
  gammaFor,
  buildPacket,
  renderPacketPrompt,
};
