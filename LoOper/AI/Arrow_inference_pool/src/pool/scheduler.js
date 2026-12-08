'use strict';
/**
 * pool/scheduler.js — hedged micro-task dispatch (ported from swarmbly_app
 * scheduler.py). Runs over the WebSocket links the PoolNode already holds.
 *
 * For one task: launch k_min replicas (model-family diversity first, then
 * distinct machines, then lowest load, health and capability), wait for the
 * first usable result, hedge a slow attempt past 2x its learned elapsed time
 * (or the declared fallback), retry rejected results up to k_max, and cancel
 * the rest once k_min results are accepted. Results are verified (signature +
 * schema) before they enter assembly.
 */

const { MessageType, make, verifyPayload } = require('./protocol');

const MAX_RESULT_CHARS = 64000;
const HEDGE_FACTOR = 2.0;
const HEDGE_MARGIN_S = 1.0;
const MIN_HEDGE_S = 2.0;

class TaskFailed extends Error {
  constructor(message, code = '', reason = 'failed') {
    super(message);
    this.code = code;
    this.reason = reason;
  }
}

function modelFamily(name) {
  const base = String(name || '').split(':')[0].split('/').pop();
  return base || 'unknown';
}

function rankParams(model) {
  const m = String(model || '').match(/(\d+(?:\.\d+)?)\s*b/i);
  return m ? Number(m[1]) : 0;
}

class SpeedStats {
  constructor(alpha = 0.5) {
    this.alpha = alpha;
    this._tps = new Map();          // (node,model) -> tokens/s
    this._elapsed = new Map();      // (node,model,key) -> seconds
    this._failedAt = new Map();     // node -> monotonic time
    this._busyUntil = new Map();
    this._unavailableUntil = new Map();
  }
  observe(node, model, tokens, genMs) {
    const t = Number(tokens);
    const ms = Number(genMs);
    if (!(t > 0) || !(ms > 0)) return;
    const key = `${node}|${model}`;
    const val = t / (ms / 1000);
    const old = this._tps.get(key);
    this._tps.set(key, old === undefined ? val : (1 - this.alpha) * old + this.alpha * val);
  }
  observeElapsed(node, model, key, seconds) {
    if (seconds > 0) {
      const k = `${node}|${model}|${key}`;
      const old = this._elapsed.get(k);
      this._elapsed.set(k, old === undefined ? seconds : (1 - this.alpha) * old + this.alpha * seconds);
    }
  }
  observeElapsedFloor(node, model, key, seconds) {
    if (seconds > 0) {
      const k = `${node}|${model}|${key}`;
      this._elapsed.set(k, Math.max(this._elapsed.get(k) || 0, seconds));
    }
  }
  expectedElapsed(node, model, key) {
    const v = this._elapsed.get(`${node}|${model}|${key}`);
    return v === undefined ? null : v;
  }
  estimateS(node, model, maxTokens) {
    const tps = this._tps.get(`${node}|${model}`);
    return tps ? maxTokens / tps : null;
  }
  recordFailure(node) { this._failedAt.set(node, Date.now()); }
  recordSuccess(node) {
    this._failedAt.delete(node);
    this._busyUntil.delete(node);
    this._unavailableUntil.delete(node);
  }
  recordUnavailable(node) { this._unavailableUntil.set(node, Date.now() + 60000); }
  recordBusy(node, seconds = 15) { this._busyUntil.set(node, Date.now() + seconds * 1000); }
  unavailable(node) { return (this._unavailableUntil.get(node) || 0) > Date.now(); }
  busy(node) { return (this._busyUntil.get(node) || 0) > Date.now(); }
  recentlyFailed(node) {
    const at = this._failedAt.get(node);
    return at !== undefined && Date.now() - at < 300000;
  }
}

class Scheduler {
  constructor({
    node, kMin = 1, kMax = 2, maxConcurrency = 4, timeoutMs = 60000,
    hedgeFallbackMs = 30000, minParamsB = 1.5, kind = 'generate', speed = null,
  }) {
    this.node = node;
    this.kMin = Math.max(1, Math.floor(kMin));
    this.kMax = Math.max(this.kMin, Math.floor(kMax));
    this.maxConcurrency = Math.max(1, Math.floor(maxConcurrency));
    this.timeoutMs = timeoutMs;
    this.hedgeFallbackMs = hedgeFallbackMs;
    this.minParamsB = minParamsB;
    this.kind = kind;
    this.speed = speed || new SpeedStats();
    this.rejectedModels = new Set();
    this._pending = new Map();       // attempt_id -> {resolve, attempt, packet}
    this._load = new Map();          // node -> in-flight count
    this._pairLoad = new Map();      // node|family -> count
    this._pairUsed = new Map();      // node|family -> cumulative
    this._latency = new Map();       // kind:bucket -> elapsed seconds deque
    this.attempts = [];
    this.hedges = 0;
    this.retries = 0;
    this.timeouts = 0;
  }

  recordLatency(key, seconds) {
    if (!(seconds > 0)) return;
    if (!this._latency.has(key)) this._latency.set(key, []);
    const arr = this._latency.get(key);
    arr.push(seconds);
    if (arr.length > 200) arr.shift();
  }

  p95(key) {
    const arr = this._latency.get(key) || [];
    if (arr.length < 8) return null;
    const sorted = [...arr].sort((a, b) => a - b);
    return sorted[Math.min(sorted.length - 1, Math.round(0.95 * (sorted.length - 1)))];
  }

  // -- candidates ---------------------------------------------------------
  _capacity(peer) {
    return Math.max(1, Math.floor(Number((peer.capacity && peer.capacity.workerMaxConcurrent) || 1)));
  }

  _candidates(minB) {
    const out = [];
    for (const peer of this.node.peers()) {
      const models = (peer.capacity && peer.capacity.models) || [];
      const best = new Map(); // family -> {model, params}
      for (const model of models) {
        const family = modelFamily(model);
        const params = rankParams(model);
        if (params > 0 && params < minB) continue;
        if (!best.has(family) || params > best.get(family).params) best.set(family, { model, params });
      }
      for (const [family, entry] of best) out.push({ peer, family, model: entry.model, params: entry.params });
    }
    return out;
  }

  _select(usedPairs, usedFamilies, usedNodes, freeOnly, maxTokens) {
    const cands = this._candidates(this.minParamsB);
    if (!cands.length) cands.push(...this._candidates(0));
    const rtt = this.node.rttByPeer();
    let best = null;
    let bestKey = null;
    for (const c of cands) {
      const nodeId = c.peer.peerId;
      const pair = `${nodeId}|${c.family}`;
      if (usedPairs.has(pair)) continue;
      const busy = this.speed.busy(nodeId);
      if (freeOnly && (busy || (this._load.get(nodeId) || 0) >= this._capacity(c.peer))) continue;
      const estimate = this.speed.estimateS(nodeId, c.model, maxTokens);
      const expected = this.speed.expectedElapsed(nodeId, c.model, `${this.kind}:${bucket(maxTokens)}`);
      const tooSlow = (estimate !== null && estimate > 0.9 * (this.timeoutMs / 1000))
        || (expected !== null && expected >= this.hedgeFallbackMs / 1000);
      const key = [
        this.speed.unavailable(nodeId) ? 1 : 0,
        usedFamilies.has(c.family) ? 1 : 0,
        usedNodes.has(nodeId) ? 1 : 0,
        this.rejectedModels.has(c.model) ? 1 : 0,
        (this._load.get(nodeId) || 0) + (busy ? this._capacity(c.peer) : 0),
        tooSlow ? 1 : 0,
        this.speed.recentlyFailed(nodeId) ? 1 : 0,
        -c.params,
        this._pairLoad.get(pair) || 0,
        this._pairUsed.get(pair) || 0,
        rtt.has(nodeId) ? rtt.get(nodeId) : 1e9,
      ];
      const keyStr = key.join('|');
      if (bestKey === null || keyStr < bestKey) {
        best = c;
        bestKey = keyStr;
      }
    }
    return best;
  }

  // -- one task -----------------------------------------------------------
  async runTask(taskId, build, maxTokens, validate, opts = {}) {
    const {
      kMin = this.kMin, kMax = this.kMax, exclude = new Set(), startNumber = 0,
      freeOnly = false, reason = 'initial',
    } = opts;
    const usedPairs = new Set(exclude);
    const usedFamilies = new Set([...exclude].map((s) => String(s).split('|').pop()));
    const usedNodes = new Set([...exclude].map((s) => String(s).split('|')[0]));
    const accepted = [];
    const rejected = [];
    const inflight = new Map();      // promise -> attempt
    let number = startNumber;
    const kMaxE = kMax + startNumber;
    const latencyKey = `${this.kind}:${bucket(maxTokens)}`;

    const launch = (why, free = false) => {
      if (number >= kMaxE) return false;
      if (inflight.size >= this.maxConcurrency) return false;
      const choice = this._select(usedPairs, usedFamilies, usedNodes, free || why === 'hedge', maxTokens);
      if (!choice) return false;
      const { peer, family, model } = choice;
      const pair = `${peer.peerId}|${family}`;
      usedPairs.add(pair);
      usedFamilies.add(family);
      usedNodes.add(peer.peerId);
      const multi = ((peer.capacity && peer.capacity.models) || []).length > 1;
      const message = build(number, multi ? family : null, multi ? model : null);
      const attempt = {
        taskId, number, nodeId: peer.peerId, family, model,
        reason: why, attemptId: message.payload.attempt_id, status: 'dispatched',
        maxTokens, startedAt: null, elapsedMs: null, code: '', note: '',
        tokensOut: null,
      };
      number += 1;
      this.attempts.push(attempt);
      this._load.set(peer.peerId, (this._load.get(peer.peerId) || 0) + 1);
      this._pairLoad.set(pair, (this._pairLoad.get(pair) || 0) + 1);
      this._pairUsed.set(pair, (this._pairUsed.get(pair) || 0) + 1);
      const p = this._dispatchOne(peer.peerId, message, attempt, validate);
      inflight.set(p, attempt);
      return true;
    };

    for (let i = 0; i < kMin; i += 1) if (!launch(reason, freeOnly)) break;
    if (!inflight.size) {
      throw new TaskFailed(`${taskId}: no connected worker available`, 'E_NO_WORKER', 'no_worker');
    }

    while (inflight.size && accepted.length < kMin) {
      const hedgeAfter = this._hedgeAfter([...inflight.values()]);
      const canHedge = number < kMaxE;
      const outcome = await Promise.race([
        ...inflight.keys(),
        sleep(canHedge ? hedgeAfter : null),
      ]);
      if (outcome === 'hedge') {
        if (launch('hedge', true)) this.hedges += 1;
        continue;
      }
      const attempt = outcome.attempt;
      for (const [p, a] of inflight) if (a === attempt) { inflight.delete(p); break; }
      this._load.set(attempt.nodeId, Math.max(0, (this._load.get(attempt.nodeId) || 0) - 1));
      this._pairLoad.set(`${attempt.nodeId}|${attempt.family}`, Math.max(0, (this._pairLoad.get(`${attempt.nodeId}|${attempt.family}`) || 0) - 1));
      if (outcome.error) {
        attempt.status = 'failed';
        attempt.code = outcome.error;
        attempt.note = outcome.detail || '';
        if (outcome.error === 'E_DEADLINE') {
          this.timeouts += 1;
          this.speed.recordBusy(attempt.nodeId, 8);
          this.speed.observeElapsedFloor(attempt.nodeId, attempt.model, `${this.kind}:${bucket(maxTokens)}`, this.timeoutMs / 1000);
        } else if (outcome.error === 'E_EXECUTION' || outcome.error === 'E_TRANSPORT') {
          this.speed.recordFailure(attempt.nodeId);
        }
        if (/backend unavailable/i.test(attempt.note)) this.speed.recordUnavailable(attempt.nodeId);
        if (accepted.length + inflight.size < kMin) {
          if (launch('retry', freeOnly)) this.retries += 1;
        }
        continue;
      }
      const replica = outcome.replica;
      if (validate) {
        let usable = true;
        try { usable = Boolean(validate(replica.text)); } catch (e) { usable = true; }
        if (!usable) {
          attempt.status = 'rejected';
          attempt.code = 'E_QUALITY';
          attempt.note = String(replica.text).split(/\s+/).slice(0, 20).join(' ');
          this.rejectedModels.add(attempt.model);
          rejected.push(replica);
          if (accepted.length + inflight.size < kMin) {
            if (launch('retry')) this.retries += 1;
          }
          continue;
        }
      }
      attempt.status = 'accepted';
      attempt.elapsedMs = replica.elapsedMs;
      attempt.tokensOut = (replica.telemetry || {}).tokens_out;
      this.speed.observe(attempt.nodeId, attempt.model, attempt.tokensOut, (replica.telemetry || {}).gen_ms);
      this.speed.observeElapsed(attempt.nodeId, attempt.model, latencyKey, (replica.elapsedMs || 0) / 1000);
      this.recordLatency(latencyKey, (replica.elapsedMs || 0) / 1000);
      this.speed.recordSuccess(attempt.nodeId);
      accepted.push(replica);
    }

    // Cancel the rest (slow, not dishonest).
    for (const [p, attempt] of inflight) {
      attempt.status = 'cancelled_slow';
      if (attempt.startedAt !== null) {
        const ran = (Date.now() - attempt.startedAt) / 1000;
        this.speed.observeElapsedFloor(attempt.nodeId, attempt.model, `${this.kind}:${bucket(maxTokens)}`, ran);
        if (ran >= MIN_HEDGE_S) this.speed.recordBusy(attempt.nodeId, 8);
      }
      this._dropAttempt(attempt.attemptId);
    }
    if (!accepted.length && rejected.length) {
      for (const r of rejected) r.degraded = true;
      return rejected;
    }
    if (!accepted.length) {
      const codes = this.attempts.filter((a) => a.taskId === taskId && a.code).map((a) => a.code);
      throw new TaskFailed(`${taskId}: all ${number} attempt(s) failed (${[...new Set(codes)].join(', ')})`, codes[0] || '', failureReason(new Set(codes)));
    }
    return accepted;
  }

  _hedgeAfter(attempts) {
    const p95 = this.p95(`${this.kind}:${bucket(attempts[0] ? attempts[0].maxTokens : 128)}`);
    let best = p95 !== null ? p95 : this.hedgeFallbackMs / 1000;
    for (const attempt of attempts) {
      if (attempt.hedged || attempt.startedAt === null) continue;
      const expected = this.speed.expectedElapsed(attempt.nodeId, attempt.model, `${this.kind}:${bucket(attempt.maxTokens)}`);
      if (expected === null) continue;
      const due = HEDGE_FACTOR * expected + HEDGE_MARGIN_S;
      if (due < best) { best = due; attempt.hedged = true; }
    }
    return Math.max(MIN_HEDGE_S, best);
  }

  _dispatchOne(peerId, message, attempt, validate) {
    return new Promise((resolve) => {
      const attemptId = message.payload.attempt_id;
      const sent = this.node.sendTo(peerId, message);
      if (!sent) {
        resolve({ attempt, error: 'E_TRANSPORT', detail: 'no link to peer' });
        return;
      }
      attempt.startedAt = Date.now();
      const entry = { resolve, attempt, packet: message.payload, validate, timer: null };
      entry.timer = setTimeout(() => {
        if (this._pending.get(attemptId) === entry) {
          this._pending.delete(attemptId);
          resolve({ attempt, error: 'E_DEADLINE', detail: 'no result before deadline' });
        }
      }, this.timeoutMs);
      this._pending.set(attemptId, entry);
    });
  }

  /** Route a TASK_RESULT to the matching attempt. Returns true if consumed. */
  deliverResult(msg) {
    const payload = msg.payload || {};
    const entry = this._pending.get(payload.attempt_id);
    if (!entry) return false;
    this._pending.delete(payload.attempt_id);
    if (entry.timer) clearTimeout(entry.timer);
    const problem = verifyResult(msg.sender, entry.packet, payload, this.node);
    if (problem) {
      entry.resolve({ attempt: entry.attempt, error: problem, detail: '' });
      return true;
    }
    const profile = payload.profile || {};
    const telemetry = payload.telemetry || {};
    let text = String(payload.text || '');
    if (entry.packet.key && payload.ciphertext) {
      const { TaskCipher } = require('./crypto');
      const cipher = new TaskCipher(Buffer.from(entry.packet.key, 'hex'));
      try {
        text = cipher.decrypt(Buffer.from(payload.ciphertext, 'hex')).toString('utf8');
      } catch (err) {
        entry.resolve({ attempt: entry.attempt, error: 'E_SCHEMA', detail: 'unreadable ciphertext' });
        return true;
      }
    }
    entry.attempt.elapsedMs = entry.attempt.startedAt !== null ? Date.now() - entry.attempt.startedAt : null;
    entry.attempt.model = profile.model_version || entry.attempt.model;
    entry.resolve({
      attempt: entry.attempt,
      replica: {
        text,
        nodeId: msg.sender,
        family: profile.model_family || entry.attempt.family,
        model: profile.model_version || entry.attempt.model,
        elapsedMs: entry.attempt.elapsedMs,
        telemetry,
      },
    });
    return true;
  }

  deliverError(msg) {
    const payload = msg.payload || {};
    const entry = this._pending.get(payload.attempt_id);
    if (!entry) return false;
    this._pending.delete(payload.attempt_id);
    if (entry.timer) clearTimeout(entry.timer);
    entry.resolve({ attempt: entry.attempt, error: payload.code || 'E_EXECUTION', detail: payload.detail || '' });
    return true;
  }

  _dropAttempt(attemptId) {
    const entry = this._pending.get(attemptId);
    if (entry) {
      this._pending.delete(attemptId);
      if (entry.timer) clearTimeout(entry.timer);
      entry.resolve({ attempt: entry.attempt, error: 'E_CANCELLED', detail: 'superseded' });
    }
  }

  dropAll() {
    for (const attemptId of this._pending.keys()) this._dropAttempt(attemptId);
  }
}

function bucket(maxTokens) {
  let b = 128;
  while (b < maxTokens) b *= 2;
  return b;
}

function sleep(seconds) {
  if (seconds === null || seconds === undefined) return new Promise(() => {});
  return new Promise((resolve) => setTimeout(() => resolve('hedge'), Math.max(1, Math.floor(seconds * 1000))));
}

function failureReason(codes) {
  if (codes.has('E_DEADLINE') || codes.has('E_TIMEOUT')) return 'deadline';
  if (codes.has('E_POLICY') || codes.has('E_TIER_VIOLATION')) return 'policy_refusal';
  if (codes.has('E_TRANSPORT') || codes.has('E_DISCONNECTED')) return 'node_lost';
  return 'failed';
}

function verifyResult(senderId, packet, payload, node) {
  if (!payload) return 'E_SCHEMA';
  if (payload.attempt_id !== packet.attempt_id) return 'E_SCHEMA';
  const record = node && node.table && node.table.get(senderId);
  const pubkey = record && record.pubkey;
  if (pubkey && !verifyPayload(pubkey, payload)) return 'E_VERIFY_FAILED';
  if (packet.key) {
    if (typeof payload.ciphertext !== 'string' || !payload.ciphertext.trim()) return 'E_SCHEMA';
  } else {
    const text = payload.text;
    if (typeof text !== 'string' || !text.trim() || text.length > MAX_RESULT_CHARS) return 'E_SCHEMA';
  }
  return '';
}

module.exports = { Scheduler, SpeedStats, TaskFailed, modelFamily, rankParams, verifyResult };
