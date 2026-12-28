'use strict';
const test = require('node:test');
const assert = require('node:assert');

const packets = require('./packets');

test('packets: taskIdFor is deterministic and level/index-sensitive', () => {
  const sid = packets.newSessionId();
  const a = packets.taskIdFor(sid, 0, 0);
  const b = packets.taskIdFor(sid, 0, 0);
  const c = packets.taskIdFor(sid, 0, 1);
  const d = packets.taskIdFor(sid, 1, 0);
  assert.strictEqual(a, b);
  assert.notStrictEqual(a, c);
  assert.notStrictEqual(a, d);
  assert.strictEqual(a.length, 32);
});

test('packets: attemptIdFor suffixes the attempt number', () => {
  assert.strictEqual(packets.attemptIdFor('abc', 3), 'abc:3');
});

test('packets: newSessionId returns 16 fresh bytes', () => {
  const a = packets.newSessionId();
  const b = packets.newSessionId();
  assert.strictEqual(a.length, 16);
  assert.notDeepStrictEqual(a, b);
});

test('packets: buildPacket carries contract, task, constraints and deadline', () => {
  const pp = { level: 0, index: 2, instruction: 'do it', consumes: false, depends_on: [] };
  const gamma = packets.gammaFor({ canonical_entities: ['Paris', 'Lyon'], forbidden_terms: ['x'] }, 'objective text', 'about Paris', 512);
  const p = packets.buildPacket(pp, gamma, packets.newSessionId(), 0, {}, {}, {
    maxTokens: 100, deadlineMs: 9000, temperature: 0.1, modelFamily: 'qwen2.5', path: 'enumerated',
  });
  assert.strictEqual(p.task.kind, 'generate');
  assert.strictEqual(p.task.expects.max_tokens, 100);
  assert.strictEqual(p.deadline_ms, 9000);
  assert.strictEqual(p.constraints.temperature, 0.1);
  assert.strictEqual(p.constraints.model_family, 'qwen2.5');
  assert.strictEqual(p.path, 'enumerated');
  assert.deepStrictEqual(gamma.entities.map((e) => e.canonical), ['Paris']);
});

test('packets: buildPacket embeds the per-request key only when given', () => {
  const pp = { level: 0, index: 0, instruction: 'x', consumes: false, depends_on: [] };
  const gamma = packets.gammaFor({}, '', 'x', 100);
  const withKey = packets.buildPacket(pp, gamma, packets.newSessionId(), 0, {}, {}, { maxTokens: 50, key: 'aa'.repeat(32) });
  const noKey = packets.buildPacket(pp, gamma, packets.newSessionId(), 0, {}, {}, { maxTokens: 50 });
  assert.strictEqual(withKey.key, 'aa'.repeat(32));
  assert.strictEqual(noKey.key, undefined);
});

test('packets: renderPacketPrompt includes objective, entities, forbid and task', () => {
  const message = {
    contract: {
      objective: 'Convert each length.', audience: 'technical', register: 'formal', format: 'prose',
      lexicon: { forbid: ['obviously'] }, entities: [{ canonical: 'Paris' }],
    },
    predecessors: [{ task_id: 'abcd1234', summary: 'earlier result' }],
    task: { instruction: '1. 100 m', expects: { format: 'prose' } },
  };
  const prompt = packets.renderPacketPrompt(message);
  assert.match(prompt, /Objective: Convert each length\./);
  assert.match(prompt, /Avoid: obviously/);
  assert.match(prompt, /Paris/);
  assert.match(prompt, /\[Context abcd1234\] earlier result/);
  assert.match(prompt, /TASK:\n1\. 100 m/);
});

test('packets: the session id is never serialized into a packet', () => {
  const sid = packets.newSessionId();
  const pp = { level: 0, index: 0, instruction: 'x', consumes: false, depends_on: [] };
  const gamma = packets.gammaFor({}, '', 'x', 100);
  const p = packets.buildPacket(pp, gamma, sid, 0, {}, {}, { maxTokens: 50 });
  const rendered = packets.renderPacketPrompt(p);
  assert.ok(!rendered.includes(sid.toString('hex')));
});
