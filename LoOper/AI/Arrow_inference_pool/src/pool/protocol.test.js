'use strict';
const test = require('node:test');
const assert = require('node:assert');

const { PeerIdentity } = require('./identity');
const protocol = require('./protocol');

test('protocol: MessageType includes data-plane and control-plane kinds', () => {
  for (const t of ['HELLO', 'HELLO_ACK', 'HEARTBEAT', 'PING', 'PONG', 'PEER_GOSSIP',
    'TASK_ASSIGN', 'TASK_RESULT', 'TASK_CLOSE', 'TASK_CANCEL', 'ERROR']) {
    assert.strictEqual(protocol.MessageType[t], t);
  }
});

test('protocol: make() produces a versioned, identifiable envelope', () => {
  const msg = protocol.make('TASK_ASSIGN', 'peer-a', { x: 1 });
  assert.strictEqual(msg.type, 'TASK_ASSIGN');
  assert.strictEqual(msg.sender, 'peer-a');
  assert.strictEqual(msg.version, protocol.PROTOCOL_VERSION);
  assert.ok(msg.msg_id && msg.ts);
});

test('protocol: encode/decode round-trips JSON-lines', () => {
  const msg = protocol.make('TASK_RESULT', 'p', { text: 'héllo' });
  const decoded = protocol.decode(protocol.encode(msg));
  assert.deepStrictEqual(decoded, msg);
});

test('protocol: isCompatible rejects unknown versions', () => {
  assert.strictEqual(protocol.isCompatible({ version: protocol.PROTOCOL_VERSION }), true);
  assert.strictEqual(protocol.isCompatible({ version: 999 }), false);
});

test('protocol: signPayload/verifyPayload round-trips and detects tamper', () => {
  const id = new PeerIdentity();
  const payload = { type: 'TASK_RESULT', attempt_id: 'a:0', text: 'secret', profile: { model_version: 'm' }, telemetry: {} };
  payload.sig = protocol.signPayload(id, payload);
  assert.strictEqual(protocol.verifyPayload(id.publicDer, payload), true);
  payload.text = 'tampered';
  assert.strictEqual(protocol.verifyPayload(id.publicDer, payload), false);
});

test('protocol: canonicalBytes is order-independent (sorted keys)', () => {
  const a = protocol.canonicalBytes({ b: 2, a: 1 });
  const b = protocol.canonicalBytes({ a: 1, b: 2 });
  assert.strictEqual(a.toString(), b.toString());
});
