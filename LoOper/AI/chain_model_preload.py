"""Chain-start model preloader.

The load -> use -> unload burst policy keeps a chain's models cold between
nodes: every model switch pays a llama-server cold start plus a full prompt
re-prefill.  On a machine that CAN afford it (the AI Settings toggle), the
chain start pre-warms the models the chain is about to use so the whole
chain runs against loaded engines:

  - one generation server per UNIQUE local model the chain uses (max 5),
  - the engines held resident for the duration of the chain.

The single generation engine in the API gateway cannot literally host two
models at once (_ensure_llamacpp_engine reinitializes it on every model
change), so this module pre-holds the FIRST model it finds (the one the chain
starts with) and the embedding/Laya engines the chain needs.  A second
model still pays one cold start, but only ONE, at the switch point rather
than per node - and the hold prevents the mid-burst unload scheduler.

When the toggle is off (or the chain has unsupported node types, or the
first model is missing/unavailable), this is a no-op and the burst policy
stands exactly as before.

Every operation is best-effort: never raises, never unloads anything itself,
and is safe to call from any thread.
"""

import logging
import os
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)

_MAX_MODELS = 5
_HOLD_TIMEOUT = 10.0


def _truthy(value) -> bool:
    return str(value or "").strip().lower() in ("true", "1", "yes", "on")


def _llm_node_local_model(node: Dict[str, Any]) -> Optional[str]:
    """The GGUF an LLM node runs: its local path, else None (skip)."""
    if not isinstance(node, dict):
        return None
    data = node.get("data", {}) or {}
    conf = data.get("llm_configuration", {}) or {}
    merged = dict(data)
    merged.update(conf)
    if not _truthy(merged.get("use_llamacpp")):
        return None
    path = str(merged.get("llamacpp_model_path") or "").strip()
    return path or None


def _conditional_model(node: Dict[str, Any]) -> Optional[str]:
    """A condition's own model (llamacpp only)."""
    if not isinstance(node, dict):
        return None
    engine = str(node.get("llm_engine") or "llamacpp").strip().lower()
    if engine not in ("llamacpp", "llama.cpp", "llama_cpp"):
        return None
    model = str(node.get("llm_model") or node.get("model") or "").strip()
    return model or None


def _input_model(node: Dict[str, Any]) -> Optional[str]:
    if not isinstance(node, dict):
        return None
    engine = str(node.get("engine") or "llamacpp").strip().lower()
    if engine not in ("llamacpp", "llama.cpp", "llama_cpp"):
        return None
    data = node.get("data", {}) or {}
    conf = data.get("llm_configuration", {}) or {}
    merged = dict(data)
    merged.update(conf)
    model = str(merged.get("llamacpp_model_path") or merged.get("model") or "").strip()
    return model or None


def _orchestrator_model(node: Dict[str, Any]) -> Optional[str]:
    if not isinstance(node, dict):
        return None
    data = node.get("data", {}) or {}
    merged = dict(data)
    merged.update(data.get("llm_configuration", {}) or {})
    engine = str(merged.get("engine") or "llamacpp").strip().lower()
    if engine not in ("llamacpp", "llama.cpp", "llama_cpp"):
        return None
    model = str(merged.get("llamacpp_model_path") or merged.get("model") or "").strip()
    return model or None


def _handle_model() -> Optional[str]:
    """The LocateAnything model Handle nodes drive (fixed name)."""
    return "LocateAnything-3B-Q8_0.gguf"


def _llm_nodes_models(chain_config: Dict[str, Any]) -> List[str]:
    seen: List[str] = []

    def add(path):
        if path and path not in seen:
            seen.append(path)

    for node in (chain_config.get("llm_nodes") or []):
        add(_llm_node_local_model(node))
    for node in (chain_config.get("conditional_nodes") or []):
        add(_conditional_model(node))
    for node in (chain_config.get("input_nodes") or []):
        add(_input_model(node))
    for node in (chain_config.get("orchestrator_nodes") or []):
        add(_orchestrator_model(node))

    # A Handle node drives LocateAnything; only add it when a Handle node
    # actually exists.
    if chain_config.get("handle_nodes"):
        add(_handle_model())

    return seen


def _resolve_model(model: str) -> Optional[str]:
    """Resolve to an absolute GGUF path that exists."""
    if not model:
        return None
    if os.path.isabs(model):
        return model if os.path.exists(model) else None
    try:
        from AI.config_loader import get_models_dir
        resolved = os.path.normpath(os.path.join(get_models_dir(), model))
        return resolved if os.path.exists(resolved) else None
    except Exception:
        return None


def preload_chain_models(chain_config: Dict[str, Any], log_fn=None) -> Dict[str, Any]:
    """Pre-warm the models this chain is about to use.

    Returns a state dict suitable for ``release_chain_models`` later. Any
    failure is non-fatal and recorded in the returned dict.
    """
    state: Dict[str, Any] = {
        "held": False,
        "models": [],
        "skipped_reason": "",
        "holds": [],
    }

    # Only on the AI Settings toggle's positive verdict: off = burst policy,
    # None = env/RAM budget decides.  The toggle wins, per AI/engine_residency.
    try:
        from AI.engine_residency import resident_allowed
        if not resident_allowed():
            state["skipped_reason"] = "residency disabled (AI Settings toggle off)"
            return state
    except Exception as exc:
        logger.debug("[preload] residency gate unavailable: %s", exc)
        state["skipped_reason"] = "residency gate unavailable"
        return state

    try:
        local_models = _llm_nodes_models(chain_config)
    except Exception as exc:
        logger.warning("[preload] model scan failed: %s", exc)
        state["skipped_reason"] = f"model scan failed: {exc}"
        return state

    if not local_models:
        state["skipped_reason"] = "no local models in chain"
        return state

    # Resolve + filter to models that exist; cap at _MAX_MODELS.
    resolved: List[str] = []
    for raw in local_models:
        path = _resolve_model(raw)
        if path and path not in resolved:
            resolved.append(path)
        if len(resolved) >= _MAX_MODELS:
            break

    if not resolved:
        state["skipped_reason"] = "no usable local models"
        return state

    state["models"] = resolved

    # Hold only — do NOT pre-start.  The gateway reinitialises the single
    # engine on every model change; a pre-start would collide with the
    # per-request _ensure_llamacpp_engine path and add a second start.  The
    # holds keep the mid-burst unload scheduler away for the chain's
    # duration; the first node's own generate call pays the engine start.
    try:
        from AI import generation_hold
        if generation_hold.hold():
            state["held"] = True
            state["holds"].append("generation")
            if log_fn:
                log_fn(
                    "Chain preload: holding generation engine for %d model(s): %s"
                    % (len(resolved), ", ".join(os.path.basename(m) for m in resolved))
                )
    except Exception as exc:
        logger.warning("[preload] generation hold failed: %s", exc)

    # Hold the embedding server + Laya too, when the chain runs a model that
    # uses the embed/vision side (form fillers, Handle).  Holds are cheap and
    # make the whole chain consistent.
    try:
        from AI import embedding_server
        if embedding_server.hold():
            state["holds"].append("embedding")
            if log_fn:
                log_fn("Chain preload: holding embedding server")
    except Exception as exc:
        logger.debug("[preload] embedding hold unavailable: %s", exc)

    try:
        from AI import laya_client
        if laya_client.hold():
            state["holds"].append("laya")
            if log_fn:
                log_fn("Chain preload: holding Laya engine")
    except Exception as exc:
        logger.debug("[preload] laya hold unavailable: %s", exc)

    return state


def release_chain_models(state: Optional[Dict[str, Any]], log_fn=None) -> None:
    """Drop the chain-start holds (idempotent, never raises)."""
    if not isinstance(state, dict):
        return

    try:
        from AI import generation_hold
        if "generation" in (state.get("holds") or []):
            generation_hold.unhold()
    except Exception:
        pass

    try:
        from AI import embedding_server
        if "embedding" in (state.get("holds") or []):
            embedding_server.unhold()
    except Exception:
        pass

    try:
        from AI import laya_client
        if "laya" in (state.get("holds") or []):
            laya_client.unhold()
    except Exception:
        pass

    if log_fn and state.get("held"):
        log_fn("Chain preload: engine holds released")
