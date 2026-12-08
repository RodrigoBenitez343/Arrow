'use strict';
/**
 * pool/worker.js — voluntarily serve micro-tasks (ported from swarmbly_app
 * worker.py). Enforces the gates in code: enabled, allowed kind, token budget,
 * deadline and concurrency; renders the packet to a model prompt; answers with
 * the local backend; signs the result. Task content is never retained.
 */

const { MessageType, signPayload } = require('./protocol');
const { renderPacketPrompt } = require('./packets');
const { modelFamily } = require('./scheduler');
const { TaskCipher } = require('./crypto');
const { topK } = require('./context');

const MAX_DEADLINE_MS = 10 * 60 * 1000;

class WorkerService {
  constructor({ node, backend, config, leases, embed }) {
    this.node = node;
    this.backend = backend;
    this.config = config;
    this.leases = leases || null;
    this.embed = typeof embed === 'function' ? embed : null;
    this._tasksNow = 0;
  }

  policy() {
    const s = this.config.swarm || {};
    return {
      enabled: s.worker_enabled !== false,
      max_concurrent: Math.max(1, Math.floor(s.worker_max_concurrent || 1)),
      max_tokens_per_task: Math.floor(s.worker_max_tokens_per_task || 2000),
      max_task_seconds: Math.floor(s.worker_max_task_seconds || 120),
    };
  }

  /** Serve one TASK_ASSIGN payload. Returns {kind:'result'|'error', payload}. */
  async handle(senderId, payload) {
    const p = this.policy();
    const attemptId = payload.attempt_id || '';
    const fail = (code, detail) => ({ kind: 'error', payload: { code, detail, attempt_id: attemptId } });
    if (!p.enabled) return fail('E_POLICY', 'worker role disabled');
    const task = payload.task || {};
    const kind = task.kind || 'generate';
    if (kind !== 'generate' && kind !== 'probe') return fail('E_KIND_UNSUPPORTED', `kind ${kind} not served`);
    const expects = task.expects || {};
    const maxTokens = Math.floor(Number(expects.max_tokens));
    const deadlineMs = Math.floor(Number(payload.deadline_ms));
    if (!Number.isFinite(maxTokens) || !Number.isFinite(deadlineMs)) {
      return fail('E_SCHEMA', 'max_tokens/deadline_ms must be integers');
    }
    if (maxTokens > p.max_tokens_per_task) {
      return fail('E_BUDGET_EXCEEDED', `max_tokens ${maxTokens} above node policy ${p.max_tokens_per_task}`);
    }
    if (deadlineMs <= 0 || deadlineMs > MAX_DEADLINE_MS) {
      return fail('E_SCHEMA', `deadline_ms must be a duration in (0, ${MAX_DEADLINE_MS}]`);
    }
    if (this._tasksNow >= p.max_concurrent) {
      return fail('E_POLICY', 'worker at concurrency limit');
    }
    if (kind === 'probe') return this._handleProbe(payload, p, attemptId, maxTokens, deadlineMs, fail);
    this._tasksNow += 1;
    this.node.setLoad(this._tasksNow);
    const started = Date.now();
    try {
      const prompt = renderPacketPrompt(payload);
      const budgetS = Math.min(deadlineMs / 1000, p.max_task_seconds);
      const text = await this._generate(prompt, maxTokens, payload.constraints, budgetS);
      const genMs = Date.now() - started;
      const modelName = (this.backend && this.backend.model)
        || (this.config.backend && this.config.backend.model) || 'local';
      const result = {
        type: 'TASK_RESULT',
        task_id: payload.task_id,
        attempt_id: attemptId,
        text: '',
        profile: {
          model_family: modelFamily(modelName),
          model_version: modelName,
        },
        telemetry: { gen_ms: genMs, tokens_out: null, finish_reason: 'stop' },
      };
      if (payload.key) {
        // Per-request confidentiality: encrypt the answer with the request key,
        // then destroy this node's copy of the key (crypto-shred).
        const cipher = new TaskCipher(Buffer.from(payload.key, 'hex'));
        try {
          result.ciphertext = cipher.encrypt(Buffer.from(text)).toString('hex');
        } finally {
          cipher.shred();
        }
      } else {
        result.text = text;
      }
      result.sig = signPayload(this.node.identity, result);
      return { kind: 'result', payload: result };
    } catch (err) {
      if (/deadline|abort|timeout/i.test(String(err && err.message || err))) {
        return fail('E_DEADLINE', 'deadline reached during generation');
      }
      return fail('E_EXECUTION', `execution failed: ${String(err && err.message || err).slice(0, 160)}`);
    } finally {
      this._tasksNow -= 1;
      this.node.setLoad(Math.max(0, this._tasksNow));
    }
  }

  /** Serve a probe: retrieve evidence from a leased context, answer it, sign. */
  async _handleProbe(payload, p, attemptId, maxTokens, deadlineMs, fail) {
    const ref = payload.context_ref || {};
    const sessionId = ref.session_id;
    const docId = ref.doc_id;
    if (!sessionId || !docId || !this.leases) {
      return fail('E_CONTEXT', 'probe task requires context_ref and a lease store');
    }
    if (typeof this.embed !== 'function') {
      return fail('E_EMBEDDER', 'no embedding model on this peer');
    }
    const lease = this.leases.get(sessionId, docId);
    if (!lease) return fail('E_CONTEXT', 'context lease not present (expired or never received)');
    const probe = String(payload.probe || (payload.task && payload.task.instruction) || '').trim();
    if (!probe) return fail('E_SCHEMA', 'probe requires probe text');
    const query = this.embed([probe])[0];
    if (!Array.isArray(query)) return fail('E_EMBEDDER', 'embedding model returned no vector');
    const k = Math.max(1, Math.floor(Number(payload.k) || 2));
    const picked = topK(lease.chunks, lease.vectors, query, k);
    if (!picked.length) return fail('E_RETRIEVAL', 'no context chunk matches the probe');
    const evidence = picked.map((x) => x.chunk.text).join('\n\n');
    const support = picked[0].chunk.text;
    const prompt = 'Example:\nNotes: The kettle boils in four minutes.\nQuestion: How long does the kettle take?\nAnswer: Four minutes.\n\n'
      + `Notes:\n${evidence}\n\nQuestion: ${probe}\nAnswer:`;
    this._tasksNow += 1;
    this.node.setLoad(this._tasksNow);
    const started = Date.now();
    try {
      const text = await this._generate(prompt, maxTokens, payload.constraints, Math.min(deadlineMs / 1000, p.max_task_seconds));
      const genMs = Date.now() - started;
      const modelName = (this.backend && this.backend.model)
        || (this.config.backend && this.config.backend.model) || 'local';
      const result = {
        type: 'TASK_RESULT',
        task_id: payload.task_id,
        attempt_id: attemptId,
        profile: { model_family: modelFamily(modelName), model_version: modelName },
        telemetry: { gen_ms: genMs, tokens_out: null, finish_reason: 'stop' },
      };
      const finding = { claim: text, support };
      if (payload.key) {
        const cipher = new TaskCipher(Buffer.from(payload.key, 'hex'));
        try {
          result.ciphertext = cipher.encrypt(Buffer.from(JSON.stringify(finding))).toString('hex');
        } finally {
          cipher.shred();
        }
      } else {
        result.finding = finding;
      }
      result.sig = signPayload(this.node.identity, result);
      return { kind: 'result', payload: result };
    } catch (err) {
      if (/deadline|abort|timeout/i.test(String(err && err.message || err))) {
        return fail('E_DEADLINE', 'deadline reached during probe');
      }
      return fail('E_EXECUTION', `probe failed: ${String(err && err.message || err).slice(0, 160)}`);
    } finally {
      this._tasksNow -= 1;
      this.node.setLoad(Math.max(0, this._tasksNow));
    }
  }

  async _generate(prompt, maxTokens, constraints, budgetS) {
    const temperature = Number((constraints && constraints.temperature) || this.config.swarm.temperature || 0.2);
    const backend = this.backend;
    if (backend.timeoutMs) {
      // Respect the per-task deadline as well as the backend's own timeout.
      const saved = backend.timeoutMs;
      backend.timeoutMs = Math.min(saved, Math.floor(budgetS * 1000));
      try {
        return await backend.generate(prompt, { maxTokens, temperature });
      } finally {
        backend.timeoutMs = saved;
      }
    }
    return await backend.generate(prompt, { maxTokens, temperature });
  }
}

module.exports = { WorkerService, MAX_DEADLINE_MS };
