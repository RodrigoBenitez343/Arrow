'use strict';
/**
 * pool/engine.js — the pool facade: requestor side of the Swarmbly pipeline.
 *
 * A request is admitted only when it fragments structurally (an enumerated
 * batch or a question/material shape). It is split into N micro-tasks; each
 * task is dispatched to several peers (replication + hedging); peers answer
 * with their local model and a signed result; the origin verifies, votes per
 * item and assembles one answer. If there are no peers, or every attempt
 * fails or is rejected, the origin answers with its own backend.
 */

const { randomUUID } = require('node:crypto');
const { MessageType, make } = require('./protocol');
const planner = require('./planner');
const admission = require('./admission');
const packets = require('./packets');
const triage = require('./triage');
const consensus = require('./consensus');
const { Scheduler, SpeedStats, TaskFailed } = require('./scheduler');
const { WorkerService } = require('./worker');
const { HeuristicCoordinator } = require('./coordinator');
const { TaskCipher } = require('./crypto');
const context = require('./context');
const probeLib = require('./probe');

const SEP = '/';

// The probe-request prompt: ask ONE new question whose answer is still missing.
const PROBER = 'You are a researcher. You read the question and the facts already '
  + 'known, then ask ONE new question whose answer is still missing. Answer with '
  + 'the question only, nothing else.';

class PoolEngine {
  constructor(node, {
    answerFn, backend, config, coordinator, resultTimeout = 15000,
    maxManageable = 1e9,
  } = {}) {
    this.node = node;
    this.answerFn = answerFn || ((atom) => Promise.resolve(String(atom).trim()));
    this.backend = backend || null;
    this.config = config || {};
    this.coordinator = coordinator || new HeuristicCoordinator();
    this.resultTimeout = resultTimeout;
    this.maxManageable = maxManageable;
    this.speed = new SpeedStats();
    this._schedulers = new Set();
    this._legacyWaiters = new Map();
    this.leases = new context.ContextLeaseStore();
    this.worker = new WorkerService({ node, backend: backend || {}, config: this.config, leases: this.leases });
    this.embedder = null;
    this._probeWaiters = new Map();
    this._probeSeq = 0;
    this.stats = { tasks: 0, attempts: 0, rejected: 0, hedges: 0, retries: 0, local: 0 };
  }

  // ------------------------------------------------------------- helpers
  _swarm() {
    return this.config.swarm || {};
  }

  _peers() {
    return this.node.peers();
  }

  /** Inject the embedding function: (texts: string[]) => number[][]. This node's
   *  LOCAL embedding model (bundled embedding Gemma), used to SERVE probes. */
  setEmbedder(fn) {
    this.embedder = typeof fn === 'function' ? fn : null;
    this.worker.embed = this.embedder;
  }

  _itemMap(items) {
    const map = {};
    items.forEach((item, i) => { map[i + 1] = item; });
    return map;
  }

  // ------------------------------------------------------------- dispatch
  async _runTask(scheduler, taskId, build, maxTokens, validate) {
    let replicas;
    try {
      replicas = await scheduler.runTask(taskId, build, maxTokens, validate);
    } catch (err) {
      if (err instanceof TaskFailed) {
        const fallback = await this._localRescue(build, validate, maxTokens, String(err.reason || err.code || err.message));
        if (fallback) {
          this.stats.local += 1;
          return [fallback];
        }
      }
      throw err;
    }
    const degraded = replicas.every((r) => r.degraded);
    if (degraded && this.answerFn) {
      const fallback = await this._localRescue(build, validate, maxTokens, 'all replicas rejected');
      if (fallback) {
        this.stats.local += 1;
        return [fallback];
      }
    }
    return replicas;
  }

  async _localRescue(build, validate, maxTokens, reason) {
    if (!this.answerFn) return null;
    const message = build(0, null, null);
    const variants = [message.payload, { task: message.payload.task || {} }];
    for (const payload of variants) {
      try {
        const prompt = packets.renderPacketPrompt(payload);
        const text = await this.answerFn(prompt, { maxTokens, temperature: this._swarm().temperature || 0.2 });
        if (validate && !validate(text)) continue;
        return { text, nodeId: this.node.peerId, family: 'local', model: (this.backend && this.backend.model) || 'local', elapsedMs: 0, telemetry: {} };
      } catch (err) {
        /* try the next variant */
      }
    }
    return null;
  }

  // ------------------------------------------------------------- resolve
  _resolve(task, replicas, items) {
    const ranking = consensus.selectWhole(replicas).report.ranking;
    if (replicas.length < 2) {
      let text = replicas[0].text;
      if (task.path === 'enumerated' && items && Object.keys(items).length) {
        text = consensus.normaliseItems(text, items, Boolean((replicas[0].telemetry || {}).degraded));
      }
      return { text, meta: [replicas[0]] };
    }
    if (task.path === 'enumerated' && items && Object.keys(items).length) {
      const vote = consensus.voteItems(replicas, items, ranking);
      if (vote) return { text: vote[0], meta: replicas, vote: vote[1] };
    }
    const { chosen } = consensus.selectWhole(replicas);
    let text = replicas[chosen].text;
    if (task.path === 'enumerated' && items && Object.keys(items).length) {
      text = consensus.normaliseItems(text, items, Boolean((replicas[chosen].telemetry || {}).degraded));
    }
    return { text, meta: replicas };
  }

  // ------------------------------------------------------------- run
  async run(prompt) {
    const swarm = this._swarm();
    const adm = admission.admit(prompt, {
      n_max: swarm.n_fragments_max || 4,
      n_workers: this._peers().length,
      min_items_per_fragment: swarm.min_items_per_fragment || 3,
    });
    if (!adm.admitted) {
      this.stats.local += 1;
      return String(await this.answerFn(adm.prompt, { temperature: swarm.temperature || 0.2 })).trim();
    }

    const contract = planner.globalContract(adm.prompt);
    const segments = planner.segment(adm.prompt, adm.n_tasks);
    if (segments.length < 2) {
      this.stats.local += 1;
      return String(await this.answerFn(adm.prompt, { temperature: swarm.temperature || 0.2 })).trim();
    }

    const sessionId = packets.newSessionId();
    const maxTokens = Math.floor(this._budget(contract) / segments.length);
    const temperature = swarm.temperature || 0.2;
    const timeoutMs = swarm.timeout_ms || 60000;
    const deadlineMs = timeoutMs;
    // One per-request AES-256-GCM key: workers encrypt their answers with it,
    // and it is crypto-shredded when the request closes.
    const cipher = TaskCipher.generate();
    const keyHex = cipher.exportKey();

    // Enumerated batches: which items each fragment carries (for vote/check).
    const fragmentItems = adm.path === 'enumerated' ? this._fragmentItemMaps(adm.items, segments.length) : [];

    const tasks = segments.map((instruction, i) => ({
      taskId: `t${i}`,
      level: 0,
      index: i,
      instruction,
      consumes: false,
      depends_on: [],
      path: adm.path,
    }));

    const scheduler = new Scheduler({
      node: this.node,
      kMin: swarm.k_min || 1,
      kMax: swarm.k_max || 2,
      maxConcurrency: swarm.max_concurrency || 4,
      timeoutMs,
      hedgeFallbackMs: swarm.hedge_fallback_ms || timeoutMs / 2,
      minParamsB: swarm.min_model_params_b || 1.5,
      speed: this.speed,
    });
    this._schedulers.add(scheduler);

    const validators = tasks.map((task) => {
      const items = fragmentItems[task.index] || {};
      if (task.path === 'enumerated' && Object.keys(items).length) {
        return triage.itemCheck(items);
      }
      return (text) => triage.check(text, {}, { minTokens: 1, maxTokens: 100000 }).verdict === 'PASS';
    });

    const builders = tasks.map((task) => {
      const gamma = packets.gammaFor(contract, contract.objective, task.instruction, maxTokens);
      return (attempt, family, model) => {
        const payload = packets.buildPacket(task, gamma, sessionId, attempt, {}, {}, {
          maxTokens, deadlineMs, temperature, modelFamily: family, model, path: task.path, key: keyHex,
        });
        return make(MessageType.TASK_ASSIGN, this.node.peerId, payload);
      };
    });

    try {
      const resolved = [];
      for (let i = 0; i < tasks.length; i += 1) {
        const task = tasks[i];
        let replicas = await this._runTask(scheduler, task.taskId, builders[i], maxTokens, validators[i]);
        // Tie-break: two clean replicas that disagree on items get one more
        // attempt on a free worker, then the vote decides.
        if (task.path === 'enumerated'
            && replicas.length === 2
            && !replicas.some((r) => (r.telemetry || {}).degraded)) {
          const items = fragmentItems[i] || {};
          const split = consensus.splitItems(replicas, items);
          if (split && split.length) {
            const exclude = new Set(replicas.map((r) => `${r.nodeId}|${r.family}`));
            try {
              const extra = await scheduler.runTask(task.taskId, builders[i], maxTokens, validators[i], {
                kMin: 1, kMax: 1, startNumber: scheduler.attempts.length,
                reason: 'tie_break', freeOnly: true, exclude,
              });
              if (extra && extra.length && !(extra[0].telemetry || {}).degraded) replicas = replicas.concat(extra.slice(0, 1));
            } catch (err) { /* no free worker: keep the vote */ }
          }
        }
        resolved.push({ task, text: this._resolve(task, replicas, fragmentItems[i] || {}).text, replicas });
      }
      this.stats.tasks += tasks.length;
      this.stats.attempts += scheduler.attempts.length;
      this.stats.hedges += scheduler.hedges;
      this.stats.retries += scheduler.retries;
      this.stats.rejected += scheduler.attempts.filter((a) => a.status === 'rejected').length;
      return this._assemble(adm, resolved);
    } finally {
      cipher.shred();
      this._closeRun(scheduler);
      this._schedulers.delete(scheduler);
    }
  }

  _fragmentItemMaps(items, n) {
    const maps = Array.from({ length: n }, () => ({}));
    items.forEach((item, index) => {
      const group = Math.floor((index * n) / items.length);
      maps[group][index + 1] = item;
    });
    return maps;
  }

  _budget(contract) {
    return Math.max(128, Math.min(2000, contract.target_length_tokens || 320));
  }

  _assemble(adm, resolved) {
    if (adm.path === 'enumerated') {
      return resolved.map((r) => r.text).filter(Boolean).join('\n');
    }
    return resolved.map((r) => r.text).filter(Boolean).join('\n\n');
  }

  _closeRun(scheduler) {
    const peers = new Set();
    for (const a of scheduler.attempts) if (a.status !== 'cancelled_slow') peers.add(a.nodeId);
    for (const peerId of peers) {
      this.node.sendTo(peerId, make(MessageType.TASK_CLOSE, this.node.peerId, { reason: 'done' }));
    }
    scheduler.dropAll();
  }

  // ------------------------------------------------------------- probe sweep
  /**
   * Distributed ComoRAG: push context to peers, then repeatedly probe, verify
   * and consolidate facts until saturation, and compose one answer. The origin
   * embeds (it owns the model); peers only retrieve (cosine) from the lease.
   */
  async probeRun(goal, { documents = [], targetPeerIds = [] } = {}) {
    const swarm = this._swarm();
    const goalText = String(goal || '').trim();
    if (!documents.length) return this.run(goalText);

    const peers = this._peers();
    const peerIds = (Array.isArray(targetPeerIds) && targetPeerIds.length)
      ? targetPeerIds
      : peers.map((p) => p.peerId);
    if (!peerIds.length) return this._localWithContext(goalText, documents);

    const rounds = Math.max(1, Math.floor(swarm.probe_rounds || 3));
    const chunkSize = swarm.context_chunk_size || 1000;
    const overlap = swarm.context_overlap || 200;
    const k = Math.max(1, Math.floor(swarm.context_top_k || 2));
    const maxTokens = Math.floor(swarm.probe_max_tokens || 128);
    const timeoutMs = swarm.timeout_ms || 60000;

    const sessionId = packets.newSessionId();
    const sessionHex = sessionId.toString('hex');
    const ctxKey = TaskCipher.generate();
    const ctxKeyHex = ctxKey.exportKey();
    const resKey = TaskCipher.generate();
    const resKeyHex = resKey.exportKey();

    // Chunk on the origin (deterministic); each peer embeds locally with its own model.
    const docs = documents.map((d) => {
      if (Array.isArray(d.chunks) && d.chunks.length) {
        return { id: String(d.id || 'doc'), kind: d.kind || 'doc', chunks: d.chunks };
      }
      return context.normaliseDocument(d, { chunkSize, overlap });
    });

    const holders = [];
    docs.forEach((doc, i) => {
      const peerId = peerIds[i % peerIds.length];
      const plaintext = JSON.stringify({ chunks: doc.chunks, kind: doc.kind });
      const ciphertext = ctxKey.encrypt(plaintext).toString('hex');
      this.node.sendTo(peerId, make(MessageType.CONTEXT_PUSH, this.node.peerId, {
        session_id: sessionHex,
        doc_id: doc.id,
        key: ctxKeyHex,
        ciphertext,
        ttl_ms: timeoutMs * 4,
        kind: doc.kind,
      }));
      holders.push({ peerId, docId: doc.id });
    });

    const corpusText = docs.map((d) => d.chunks.map((c) => c.text).join(' ')).join(' ');
    const known = [];
    const facts = [];
    let probe = goalText;

    try {
      for (let round = 0; round < rounds; round += 1) {
        const findings = await Promise.all(holders.map((h) => this._dispatchProbe(h, {
          sessionHex, probe, known, k, maxTokens, timeoutMs, resKeyHex,
        })));
        let added = 0;
        for (const f of findings) {
          if (!f || !f.claim) continue;
          if (!probeLib.supported(f.claim, f.support)) continue;
          if (probeLib.isSaturated(f.claim, known)) continue;
          known.push(f.claim);
          facts.push({ claim: f.claim, support: f.support, peer: f.nodeId });
          added += 1;
        }
        this.stats.probe_rounds = (this.stats.probe_rounds || 0) + 1;
        if (!added) break; // saturated: no new verified fact
        const next = await this._nextProbe(goalText, known, corpusText, maxTokens);
        if (!next || !probeLib.nextProbeOk(next, goalText, corpusText)) break;
        probe = next;
      }
    } finally {
      for (const h of holders) {
        this.node.sendTo(h.peerId, make(MessageType.CONTEXT_CLEAR, this.node.peerId, {
          session_id: sessionHex, doc_id: h.docId,
        }));
      }
      ctxKey.shred();
      resKey.shred();
    }

    this.stats.probe_facts = (this.stats.probe_facts || 0) + facts.length;
    if (!facts.length) {
      // No verified finding from any peer: fall back to the origin's own
      // backend with the material (loud, never an empty answer).
      this.stats.local += 1;
      return this._localWithContext(goalText, documents);
    }
    return this._compose(goalText, facts.map((f) => f.claim));
  }

  _dispatchProbe(holder, { sessionHex, probe, known, k, maxTokens, timeoutMs, resKeyHex }) {
    this._probeSeq += 1;
    const attemptId = `p:${sessionHex}:${this._probeSeq}`;
    const payload = {
      task_id: `p:${sessionHex}:${holder.docId}`,
      attempt_id: attemptId,
      contract: {},
      predecessors: [],
      task: { instruction: probe, kind: 'probe', expects: { format: 'prose', min_tokens: 0, max_tokens: maxTokens } },
      constraints: { temperature: this._swarm().temperature || 0.2 },
      deadline_ms: timeoutMs,
      context_ref: { session_id: sessionHex, doc_id: holder.docId },
      probe,
      known_facts: known,
      k,
      key: resKeyHex,
    };
    return new Promise((resolve) => {
      const entry = {
        resolve,
        cipher: new TaskCipher(Buffer.from(resKeyHex, 'hex')),
        deadline: setTimeout(() => {
          if (this._probeWaiters.get(attemptId) === entry) {
            this._probeWaiters.delete(attemptId);
            resolve(null);
          }
        }, timeoutMs),
      };
      if (entry.deadline.unref) entry.deadline.unref();
      this._probeWaiters.set(attemptId, entry);
      this.node.sendTo(holder.peerId, make(MessageType.TASK_ASSIGN, this.node.peerId, payload));
    });
  }

  async _nextProbe(goal, known, corpusText, maxTokens) {
    if (!this.answerFn) return '';
    const knownText = known.length ? known.join('\n') : '(nothing yet)';
    const prompt = `${PROBER}\n\nQuestion: ${goal}\nKnown:\n${knownText}\n\nNext question:\n`;
    try {
      const raw = await this.answerFn(prompt, { maxTokens, temperature: 0 });
      return String(raw || '').split('\n')[0].trim();
    } catch (err) {
      return '';
    }
  }

  async _compose(goal, claims) {
    if (!claims.length) return '';
    if (claims.length === 1) return claims[0];
    if (this.answerFn) {
      try {
        const text = await this.answerFn(probeLib.composePrompt(goal, claims), {
          maxTokens: 256, temperature: this._swarm().temperature || 0.2,
        });
        if (text && String(text).trim()) return String(text).trim();
      } catch (err) { /* fall back to join */ }
    }
    return probeLib.fallbackJoin(claims);
  }

  async _localWithContext(goal, documents) {
    const ctx = documents.map((d) => String(d.text || '')).join('\n\n');
    const prompt = `Notes:\n${ctx}\n\nQuestion: ${goal}\nAnswer:`;
    if (this.answerFn) {
      try {
        const text = await this.answerFn(prompt, { maxTokens: 512, temperature: this._swarm().temperature || 0.2 });
        if (text && String(text).trim()) return String(text).trim();
      } catch (err) { /* fall through */ }
    }
    return '';
  }

  // ------------------------------------------------------------- handlers
  async onMessage(msg) {
    const payload = msg.payload || {};
    if (msg.type === MessageType.CONTEXT_PUSH) {
      if (typeof this.embedder !== 'function') {
        this.node.sendTo(msg.sender, make(MessageType.ERROR, this.node.peerId, {
          code: 'E_EMBEDDER', detail: 'peer has no local embedding model', attempt_id: payload.session_id,
        }));
        return;
      }
      this.leases.put(payload.session_id, payload.doc_id, payload.ciphertext, payload.key, payload.ttl_ms, this.embedder);
      return;
    }
    if (msg.type === MessageType.CONTEXT_CLEAR) {
      this.leases.clear(payload.session_id);
      return;
    }
    if (msg.type === MessageType.TASK_ASSIGN) {
      const answer = await this.worker.handle(msg.sender, payload);
      if (answer.kind === 'result') {
        this.node.sendTo(msg.sender, make(MessageType.TASK_RESULT, this.node.peerId, answer.payload));
      } else {
        this.node.sendTo(msg.sender, make(MessageType.ERROR, this.node.peerId, answer.payload));
      }
      return;
    }
    if (msg.type === MessageType.TASK_RESULT) {
      const waiter = this._probeWaiters.get(payload.attempt_id);
      if (waiter) {
        this._probeWaiters.delete(payload.attempt_id);
        clearTimeout(waiter.deadline);
        let finding = null;
        try {
          if (payload.ciphertext) {
            finding = JSON.parse(waiter.cipher.decrypt(Buffer.from(payload.ciphertext, 'hex')).toString('utf8'));
          } else if (payload.finding) {
            finding = payload.finding;
          }
        } catch (err) { finding = null; }
        if (finding) finding.nodeId = msg.sender;
        waiter.resolve(finding);
        return;
      }
      for (const sched of this._schedulers) if (sched.deliverResult(msg)) return;
      return;
    }
    if (msg.type === MessageType.ERROR) {
      const waiter = this._probeWaiters.get(payload.attempt_id);
      if (waiter) {
        this._probeWaiters.delete(payload.attempt_id);
        clearTimeout(waiter.deadline);
        waiter.resolve(null);
        return;
      }
      for (const sched of this._schedulers) if (sched.deliverError(msg)) return;
      return;
    }
    // TASK_CLOSE / TASK_CANCEL: nothing to persist; task content is transient.
  }

  // ------------------------------------------------------------- legacy
  // The pre-Swarmbly self-dividing decision surface, preserved behind
  // ARROW_LEGACY_DIVIDE (off by default). With the default maxManageable
  // budget (1e9 chars) it never self-divides; only the decompose fan-out runs.
  canHandle(atom) {
    return String(atom).length <= this.maxManageable;
  }

  shouldDivide(atom) {
    let verdict = null;
    try { verdict = this.coordinator.manageable(atom); } catch (err) { verdict = null; }
    if (verdict === null || verdict === undefined) return !this.canHandle(atom);
    return !verdict;
  }

  split(atom) {
    const parts = (this.coordinator.decompose(atom) || []).map((s) => String(s).trim()).filter(Boolean);
    if (parts.length >= 2) return parts;
    const words = String(atom).split(/\s+/).filter(Boolean);
    if (words.length >= 2) {
      const mid = Math.floor(words.length / 2);
      return [words.slice(0, mid).join(' '), words.slice(mid).join(' ')];
    }
    return [atom];
  }

  async legacyComplete(prompt) {
    const atoms = (this.coordinator.decompose(prompt) || []).map((s) => String(s).trim()).filter(Boolean);
    if (!atoms.length) return '';
    if (!this._peers().length) return String(await this.answerFn(prompt)).trim();
    const swarm = this._swarm();
    const timeoutMs = swarm.timeout_ms || 60000;
    const temperature = swarm.temperature || 0.2;
    const scheduler = new Scheduler({
      node: this.node, kMin: 1, kMax: 1, maxConcurrency: swarm.max_concurrency || 4,
      timeoutMs, hedgeFallbackMs: swarm.hedge_fallback_ms || timeoutMs / 2, speed: this.speed,
    });
    this._schedulers.add(scheduler);
    try {
      const results = [];
      for (let i = 0; i < atoms.length; i += 1) {
        const atom = atoms[i];
        const gamma = {
          objective: '', audience: '', register: 'formal', format: 'prose', target_len: null,
          lexicon: { prefer: [], forbid: [] }, entities: [], style_seed: '',
          budget: { max_out_tokens: 512 },
        };
        const task = { taskId: `t${i}`, level: 0, index: i, instruction: atom, consumes: false, depends_on: [], path: 'legacy' };
        const build = (attempt, family, model) => make(MessageType.TASK_ASSIGN, this.node.peerId,
          packets.buildPacket(task, gamma, packets.newSessionId(), attempt, {}, {}, {
            maxTokens: 512, deadlineMs: timeoutMs, temperature, modelFamily: family, model, path: 'legacy',
          }));
        try {
          const replicas = await scheduler.runTask(`legacy:${i}`, build, 512, (t) => Boolean(String(t).trim()));
          results.push(replicas[0].text);
        } catch (err) { /* a lost atom is skipped; the answer is assembled from the rest */ }
      }
      return results.filter(Boolean).join('\n');
    } finally {
      scheduler.dropAll();
      this._schedulers.delete(scheduler);
    }
  }

  async complete(prompt, opts = {}) {
    if (opts.documents && opts.documents.length) return this.probeRun(prompt, opts);
    return this._swarm().legacy_divide ? this.legacyComplete(prompt) : this.run(prompt);
  }
}

module.exports = { PoolEngine, SEP };
