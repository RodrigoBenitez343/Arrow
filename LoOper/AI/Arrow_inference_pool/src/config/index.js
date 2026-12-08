'use strict';
/**
 * config/index.js — Arrow compute node configuration (env-driven, no database).
 */
require('dotenv').config();

function list(value) {
  return String(value || '').split(',').map((s) => s.trim()).filter(Boolean);
}

function num(value, fallback) {
  const n = Number(value);
  return Number.isFinite(n) ? n : fallback;
}

module.exports = {
  // Inference endpoint + WS pool transport
  port: Number(process.env.PORT || 3000),
  host: process.env.HOST || '0.0.0.0',
  websocket_path: '/llm-network',

  // SQLite (no MongoDB)
  db_path: process.env.ARROW_DB || 'arrow.db',

  // What this node contributes to the pool
  capacity: {
    cores: Number(process.env.ARROW_CORES || 0),
    ramMb: Number(process.env.ARROW_RAM_MB || 0),
    gpu: process.env.ARROW_GPU === '1' || process.env.ARROW_GPU === 'true',
    models: list(process.env.ARROW_MODELS),
  },

  // Peers to join at startup ("host:port,host:port")
  bootstraps: list(process.env.ARROW_BOOTSTRAP),

  // Local inference backend used to answer delegated atoms
  backend: {
    url: process.env.ARROW_BACKEND_URL || '',
    model: process.env.ARROW_BACKEND_MODEL || 'default',
    key: process.env.ARROW_BACKEND_KEY || '',
  },

  result_timeout_ms: Number(process.env.ARROW_RESULT_TIMEOUT_MS || 15000),

  // This peer's LOCAL embedding endpoint (bundled embedding Gemma), used to
  // serve probes (embed leased chunks + probe queries in-process).
  embed_url: process.env.ARROW_EMBED_URL || '',

  // Swarm dispatch + assembly (ported from Swarmbly)
  swarm: {
    k_min: num(process.env.ARROW_K_MIN, 1),
    k_max: num(process.env.ARROW_K_MAX, 2),
    max_concurrency: num(process.env.ARROW_MAX_CONCURRENCY, 4),
    timeout_ms: num(process.env.ARROW_TIMEOUT_MS, 60000),
    hedge_fallback_ms: num(process.env.ARROW_HEDGE_FALLBACK_MS, 30000),
    min_model_params_b: num(process.env.ARROW_MIN_MODEL_PARAMS_B, 1.5),
    n_fragments_max: num(process.env.ARROW_N_FRAGMENTS_MAX, 4),
    min_items_per_fragment: num(process.env.ARROW_MIN_ITEMS_PER_FRAGMENT, 3),
    temperature: num(process.env.ARROW_TEMPERATURE, 0.2),
    // Distributed ComoRAG probe sweep + ephemeral context lease.
    probe_rounds: num(process.env.ARROW_PROBE_ROUNDS, 3),
    context_chunk_size: num(process.env.ARROW_CONTEXT_CHUNK_SIZE, 1000),
    context_overlap: num(process.env.ARROW_CONTEXT_OVERLAP, 200),
    context_top_k: num(process.env.ARROW_CONTEXT_TOP_K, 2),
    probe_max_tokens: num(process.env.ARROW_PROBE_MAX_TOKENS, 128),
    // Worker policy (what this node accepts on behalf of peers)
    worker_enabled: process.env.ARROW_WORKER_ENABLED !== '0',
    worker_max_concurrent: num(process.env.ARROW_WORKER_MAX_CONCURRENT, 1),
    worker_max_tokens_per_task: num(process.env.ARROW_WORKER_MAX_TOKENS, 2000),
    worker_max_task_seconds: num(process.env.ARROW_WORKER_MAX_SECONDS, 120),
    // Preserve the old self-dividing delegation path, off by default.
    legacy_divide: process.env.ARROW_LEGACY_DIVIDE === '1',
  },
};
