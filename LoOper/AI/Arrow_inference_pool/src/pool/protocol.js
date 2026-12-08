'use strict';
/**
 * pool/protocol.js — the wire protocol for the compute-sharing pool.
 *
 * One JSON object per line. Control plane: HELLO/HELLO_ACK, HEARTBEAT,
 * PING/PONG, PEER_GOSSIP. Data plane: TASK_ASSIGN, TASK_RESULT, TASK_CLOSE,
 * TASK_CANCEL, ERROR.
 *
 * TASK_ASSIGN carries one micro-task attempt: a minimised contract (Gamma),
 * optional predecessor summaries, the task instruction and its expected
 * output, sampling constraints and a deadline. TASK_RESULT returns the signed
 * answer with the model profile and telemetry. Signatures cover the canonical
 * serialization of everything except `sig` (RFC 8785-style: sorted keys).
 */
const { randomUUID } = require('node:crypto');
const crypto = require('./crypto');

const PROTOCOL_VERSION = 1;

const MessageType = Object.freeze({
  HELLO: 'HELLO',
  HELLO_ACK: 'HELLO_ACK',
  HEARTBEAT: 'HEARTBEAT',
  PING: 'PING',
  PONG: 'PONG',
  PEER_GOSSIP: 'PEER_GOSSIP',
  TASK_ASSIGN: 'TASK_ASSIGN',
  TASK_RESULT: 'TASK_RESULT',
  TASK_CLOSE: 'TASK_CLOSE',
  TASK_CANCEL: 'TASK_CANCEL',
  CONTEXT_PUSH: 'CONTEXT_PUSH',
  CONTEXT_CLEAR: 'CONTEXT_CLEAR',
  ERROR: 'ERROR',
});

function make(type, sender = '', payload = {}) {
  return {
    type,
    version: PROTOCOL_VERSION,
    msg_id: randomUUID(),
    sender,
    ts: Date.now() / 1000,
    payload,
  };
}

function encode(message) {
  return JSON.stringify(message) + '\n';
}

function decode(raw) {
  const text = Buffer.isBuffer(raw) ? raw.toString('utf8') : String(raw);
  return JSON.parse(text.trim());
}

function isCompatible(message) {
  return Number(message && message.version) === PROTOCOL_VERSION;
}

/** Canonical serialization for signatures: sorted keys, compact separators. */
function canonicalBytes(obj) {
  const sorted = {};
  for (const key of Object.keys(obj || {}).sort()) sorted[key] = obj[key];
  return Buffer.from(JSON.stringify(sorted), 'utf8');
}

/** Sign every field of `obj` except `sig`; returns hex signature. */
function signPayload(identity, obj) {
  const unsigned = { ...obj };
  delete unsigned.sig;
  return crypto.sign(identity.keys.privateKey, canonicalBytes(unsigned).toString('utf8')).toString('hex');
}

/** Verify `obj.sig` over every field except `sig`, against `publicDer`. */
function verifyPayload(publicDer, obj) {
  const sig = obj && obj.sig;
  if (!sig) return false;
  const unsigned = { ...obj };
  delete unsigned.sig;
  return crypto.verify(publicDer, canonicalBytes(unsigned).toString('utf8'), Buffer.from(sig, 'hex'));
}

module.exports = {
  PROTOCOL_VERSION,
  MessageType,
  make,
  encode,
  decode,
  isCompatible,
  canonicalBytes,
  signPayload,
  verifyPayload,
};
