"""Chain-start model preloader (the ``free`` consumption profile).

The load -> use -> unload burst policy keeps a chain's models cold between
nodes: every model switch pays a llama-server cold start plus a full prompt
re-prefill.  On a machine that CAN afford it (the AI Settings toggle / the
``free`` profile), the chain start scans EVERY node list of the chain and
pre-warms what the chain is about to use, so the whole chain runs against
loaded engines:

  - every generation model the chain's llm/code/conditional/input/
    orchestrator/handle nodes carry (max 5): the generation server is held
    for the chain's duration and the FIRST model is pre-started on the
    gateway in the BACKGROUND, so the chain start never blocks on a cold
    load and the first AI node finds the engine ready,
  - the embedding server + Laya when any form_filler node ranks/scores
    fields - held AND pre-started (separate processes, always safe to warm
    while other nodes run),
  - the OCR engine (resident paddle worker) when ANY node reads its input
    by OCR - held + pre-warmed like the rest.

Node properties are read from BOTH shapes a chain config uses: the nested
``data`` / ``data.llm_configuration`` shape and the graph-UI TOP-LEVEL shape
(an empty ``data``).  A scan that reads only one shape silently finds "no
models" and degrades the whole chain to the burst policy.

The single generation engine in the API gateway cannot host two models at
once, so only the FIRST scanned model is pre-started; a second model still
pays one cold start at its switch point - and the holds keep the mid-burst
unload scheduler away everywhere else.  ``mid``/``high`` skip this module
entirely (AI/chain_prefetch warms them with lookahead instead); ``low`` is
pure burst.  Every skip reason is logged, never silent.

Every operation is best-effort: never raises, never unloads anything itself,
and is safe to call from any thread.
"""

import logging
import os
import threading
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)

_MAX_MODELS = 5
_HOLD_TIMEOUT = 10.0
#: Gateway pre-start timeouts (status probe / blocking server start).
_PRESTART_STATUS_TIMEOUT = 10.0
_PRESTART_START_TIMEOUT = 180.0


def _truthy(value) -> bool:
    return str(value or "").strip().lower() in ("true", "1", "yes", "on")


def _node_sources(node: Dict[str, Any]):
    """(merged data+llm_configuration, node top level).

    Chains saved from the graph UI store LLM properties at the node TOP
    LEVEL with an empty ``data``; older/serialised shapes nest them under
    ``data`` / ``data.llm_configuration``.  Scans must read both.
    """
    data = node.get("data") or {}
    if not isinstance(data, dict):
        data = {}
    conf = data.get("llm_configuration")
    merged = dict(data)
    if isinstance(conf, dict):
        merged.update(conf)
    return merged, node


def _llm_node_local_model(node: Dict[str, Any]) -> Optional[str]:
    """The GGUF an LLM or Code node runs: its local path, else None.

    Reads both node shapes (see :func:`_node_sources`); the ``use_llamacpp``
    gate accepts the flag from either shape.
    """
    if not isinstance(node, dict):
        return None
    merged, top = _node_sources(node)
    if not (_truthy(merged.get("use_llamacpp"))
            or _truthy(top.get("use_llamacpp"))):
        return None
    for src in (merged, top):
        path = str(src.get("llamacpp_model_path") or "").strip()
        if path:
            return path
    return None


def _conditional_model(node: Dict[str, Any]) -> Optional[str]:
    """A condition's own model (llamacpp only)."""
    if not isinstance(node, dict):
        return None
    merged, top = _node_sources(node)
    engine = str(top.get("llm_engine") or merged.get("llm_engine")
                 or "llamacpp").strip().lower()
    if engine not in ("llamacpp", "llama.cpp", "llama_cpp"):
        return None
    for src in (top, merged):
        model = str(src.get("llm_model") or src.get("model") or "").strip()
        if model:
            return model
    return None


def _input_model(node: Dict[str, Any]) -> Optional[str]:
    if not isinstance(node, dict):
        return None
    merged, top = _node_sources(node)
    engine = str(top.get("engine") or merged.get("engine")
                 or "llamacpp").strip().lower()
    if engine not in ("llamacpp", "llama.cpp", "llama_cpp"):
        return None
    for src in (merged, top):
        model = str(src.get("llamacpp_model_path")
                    or src.get("model") or "").strip()
        if model:
            return model
    return None


def _orchestrator_model(node: Dict[str, Any]) -> Optional[str]:
    if not isinstance(node, dict):
        return None
    merged, top = _node_sources(node)
    engine = str(top.get("engine") or merged.get("engine")
                 or "llamacpp").strip().lower()
    if engine not in ("llamacpp", "llama.cpp", "llama_cpp"):
        return None
    for src in (merged, top):
        model = str(src.get("llamacpp_model_path")
                    or src.get("model") or "").strip()
        if model:
            return model
    return None


def _handle_model() -> Optional[str]:
    """The LocateAnything model Handle nodes drive (fixed name)."""
    return "LocateAnything-3B-Q8_0.gguf"


#: ``input_source`` values that route an LLM node's input through OCR
#: ("1" is the numeric alias the executor accepts; "screen" is the screen-
#: capture spelling seen in the node config).
_OCR_SOURCES = ("ocr", "screen", "1")


def _node_uses_ocr(node: Any) -> bool:
    """True when this node (chain_config OR graph shape) reads its input via OCR.

    Checks the merged node data + ``llm_configuration`` and the node's own
    top level: ``input_source`` in :data:`_OCR_SOURCES`, or a non-empty
    ``ocr_region`` (a picked screen area only makes sense for OCR input).
    """
    if not isinstance(node, dict):
        return False
    data = node.get("data") or {}
    if not isinstance(data, dict):
        data = {}
    merged = dict(data)
    conf = data.get("llm_configuration")
    if isinstance(conf, dict):
        merged.update(conf)
    for src in (merged, node):
        if str(src.get("input_source") or "").strip().lower() in _OCR_SOURCES:
            return True
        region = str(src.get("ocr_region") or "").strip().lower()
        if region and region not in ("null", "none"):
            return True
    return False


def _chain_uses_ocr(chain_config: Dict[str, Any]) -> bool:
    """True when any node list of the chain reads its input via OCR.

    Kept for compatibility; :func:`_scan_chain_needs` scans ALL lists.
    """
    if not isinstance(chain_config, dict):
        return False
    keys = ("llm_nodes", "conditional_nodes", "input_nodes",
            "orchestrator_nodes", "handle_nodes")
    return any(_node_uses_ocr(node)
               for key in keys
               for node in (chain_config.get(key) or []))


def _iter_chain_nodes(chain_config: Dict[str, Any]):
    """Yield (node_list_key, node) for every node dict of every list.

    Covers ALL node lists of the chain config - llm, code, sequences, web
    sequences, containers, context, mcp, output included - so a scan never
    depends on knowing which list a need lives in.
    """
    if not isinstance(chain_config, dict):
        return
    for key, value in chain_config.items():
        if not isinstance(value, list):
            continue
        for node in value:
            if isinstance(node, dict):
                yield key, node


def _scan_chain_needs(chain_config: Dict[str, Any]) -> Dict[str, Any]:
    """One pass over EVERY node list: the free profile's full-chain scan.

    Collects the generation models (llm/code/conditional/input/orchestrator/
    handle nodes), the embedding + Laya need (any form_filler node) and the
    OCR need (any node reading its input by OCR, in any list).  Returns
    ``{"models": [...], "embedding": bool, "laya": bool, "ocr": bool}``.
    """
    needs: Dict[str, Any] = {"models": [], "embedding": False,
                             "laya": False, "ocr": False}

    def add_model(path):
        if path and path not in needs["models"]:
            needs["models"].append(path)

    for key, node in _iter_chain_nodes(chain_config):
        if _node_uses_ocr(node):
            needs["ocr"] = True
        if key == "form_filler_nodes":
            needs["embedding"] = True
            needs["laya"] = True
        elif key in ("llm_nodes", "code_nodes"):
            add_model(_llm_node_local_model(node))
        elif key == "conditional_nodes":
            add_model(_conditional_model(node))
        elif key == "input_nodes":
            add_model(_input_model(node))
        elif key == "orchestrator_nodes":
            add_model(_orchestrator_model(node))
        elif key == "handle_nodes":
            # A Handle node drives LocateAnything; only when one exists.
            add_model(_handle_model())
    return needs


def _llm_nodes_models(chain_config: Dict[str, Any]) -> List[str]:
    """Every generation model the chain carries (scan order, deduped)."""
    return list(_scan_chain_needs(chain_config)["models"])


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


def _prestart_generation(model_path: str, log_fn=None) -> bool:
    """Pre-start *model_path* on the gateway engine (best effort, blocking).

    Mirrors ``chain_prefetch._warm_generation``'s gateway path: probe
    ``/llamacpp/status`` and only POST ``/llamacpp/start`` when a DIFFERENT
    model is running.  Runs on a background thread (:func:`_spawn_prewarm`)
    so the chain start never blocks on a cold load; the generation hold
    (when granted) keeps the server up afterwards.
    """
    if not model_path:
        return False
    url = ""
    try:
        from AI.config_loader import get_api_url
        url = str(get_api_url() or "").rstrip("/")
    except Exception:  # noqa: BLE001
        return False
    if not url:
        return False
    name = os.path.basename(model_path)
    try:
        import requests
        running = ""
        try:
            status = requests.get(url + "/llamacpp/status",
                                  timeout=_PRESTART_STATUS_TIMEOUT)
            if status.status_code == 200:
                data = status.json()
                if isinstance(data, dict):
                    running = str(data.get("model_path")
                                  or data.get("model") or "")
        except Exception:  # noqa: BLE001 - a blind status is not fatal
            pass
        same = (running and
                os.path.normcase(os.path.abspath(running))
                == os.path.normcase(os.path.abspath(model_path)))
        if same:
            logger.info("[preload] generation engine already running: %s", name)
            if log_fn:
                log_fn("Chain preload: generation engine already running: %s"
                       % name)
            return True
        resp = requests.post(url + "/llamacpp/start",
                             json={"model_path": model_path},
                             timeout=_PRESTART_START_TIMEOUT)
        if resp.status_code == 200:
            logger.info("[preload] generation engine pre-started: %s", name)
            if log_fn:
                log_fn("Chain preload: generation engine pre-started: %s"
                       % name)
            return True
        logger.debug("[preload] /llamacpp/start returned %s",
                     resp.status_code)
    except Exception as exc:  # noqa: BLE001 - pre-start is best effort
        logger.debug("[preload] generation pre-start failed: %s", exc)
    return False


def _spawn_prewarm(first_model: str, log_fn=None) -> None:
    """Background the first-model pre-start so the chain start never blocks.

    By the time the chain's first AI node runs (usually after a few non-AI
    nodes), the engine is loading or loaded; the gateway serialises engine
    lifecycles, so a node whose model differs simply switches - the same
    cost as the burst policy.
    """
    try:
        threading.Thread(
            target=_prestart_generation,
            args=(first_model, log_fn),
            name="chain-preload-prestart",
            daemon=True,
        ).start()
    except Exception:  # noqa: BLE001 - a dead thread must not lose the warm
        _prestart_generation(first_model, log_fn)


def preload_chain_models(chain_config: Dict[str, Any], log_fn=None) -> Dict[str, Any]:
    """Pre-warm everything this chain is about to use (the ``free`` profile).

    Scans EVERY node list of the chain (generation models, form-filler
    embedding/Laya, OCR input) and holds + pre-starts what it finds; the
    generation server is held for the chain's duration and its first model
    is pre-started in the background.  Returns a state dict suitable for
    ``release_chain_models`` later.  Any failure is non-fatal, recorded in
    the returned dict AND logged - a skip is never silent.
    """
    state: Dict[str, Any] = {
        "held": False,
        "models": [],
        "skipped_reason": "",
        "holds": [],
        "profile": "",
        "needs": {},
    }

    def _note(message: str) -> None:
        logger.info("[preload] %s", message)
        if log_fn:
            try:
                log_fn("Chain preload: %s" % message)
            except Exception:  # noqa: BLE001 - a log miss must not lose the run
                pass

    # The consumption profile decides FIRST: mid/high warm the engines with
    # lookahead (AI/chain_prefetch) instead of pinning everything at chain
    # start; low is pure burst.  Only "free" (and the legacy no-profile
    # paths) reach the scan below.
    try:
        from AI.engine_residency import consumption_profile
        _profile = consumption_profile()
    except Exception as exc:  # noqa: BLE001
        logger.debug("[preload] profile check unavailable: %s", exc)
        _profile = ""
    state["profile"] = _profile
    if _profile in ("mid", "high"):
        state["skipped_reason"] = (
            "consumption profile %s uses lookahead prefetch instead" % _profile)
        _note("skipped: profile %s uses lookahead prefetch "
              "(AI/chain_prefetch)" % _profile)
        return state
    if _profile == "low":
        state["skipped_reason"] = "consumption profile low (pure burst)"
        _note("skipped: profile low (pure burst)")
        return state
    _note("profile %s: scanning every node of the chain"
          % (_profile or "legacy"))

    # Only on the AI Settings toggle's positive verdict: off = burst policy,
    # None = env/RAM budget decides.  The toggle wins, per AI/engine_residency.
    try:
        from AI.engine_residency import resident_allowed
        if not resident_allowed():
            state["skipped_reason"] = "residency disabled (AI Settings toggle off)"
            _note("skipped: residency disabled (AI Settings toggle off)")
            return state
    except Exception as exc:  # noqa: BLE001
        logger.debug("[preload] residency gate unavailable: %s", exc)
        state["skipped_reason"] = "residency gate unavailable"
        _note("skipped: residency gate unavailable (%s)" % exc)
        return state

    # One pass over every node list: generation models, form-filler
    # embedding/Laya, and OCR input (any list, sequences included).
    try:
        needs = _scan_chain_needs(chain_config)
    except Exception as exc:  # noqa: BLE001
        logger.warning("[preload] chain scan failed: %s", exc)
        state["skipped_reason"] = f"chain scan failed: {exc}"
        _note("scan failed: %s" % exc)
        return state
    state["needs"] = needs

    def _prewarm_held_engines() -> None:
        """Pre-start the engines this state holds: a hold alone only
        protects an engine that is ALREADY loaded; pre-warming makes the
        first node never pay a cold load."""
        if "embedding" in state["holds"]:
            try:
                from AI import embedding_server
                embedding_server.get_embed_client()
                _note("embedding server pre-warmed")
            except Exception as exc:  # noqa: BLE001
                logger.debug("[preload] embedding pre-warm failed: %s", exc)
        if "laya" in state["holds"]:
            try:
                from AI import laya_client
                laya_client.ensure_running()
                _note("Laya pre-warmed")
            except Exception as exc:  # noqa: BLE001
                logger.debug("[preload] laya pre-warm failed: %s", exc)
        if "ocr" in state["holds"]:
            try:
                from player import ocr_engine
                ocr_engine.ensure_warm()
                _note("OCR engine pre-warmed")
            except Exception as exc:  # noqa: BLE001
                logger.debug("[preload] ocr pre-warm failed: %s", exc)

    def _spawn_engine_prewarm() -> None:
        """Run the engine pre-warm on a daemon thread: the holds above are
        already pinned synchronously, so the SLOW engine starts (embed
        server, Laya, OCR paddle worker) overlap the chain-start web
        browser warm and the first nodes instead of blocking chain start.
        Best effort: a thread-spawn failure falls back to the synchronous
        warm (the old behaviour)."""
        try:
            threading.Thread(target=_prewarm_held_engines, daemon=True,
                             name="preload-engine-prewarm").start()
        except Exception:  # noqa: BLE001
            _prewarm_held_engines()

    # OCR is independent of the generation-model scan: a chain whose nodes
    # read their input by OCR pays the paddle model load on every call
    # unless a resident worker is held.  Hold + pre-warm it here (the gate
    # above already decided this machine may) so the first OCR node never
    # pays a cold load - same policy as the other engines.
    if needs["ocr"]:
        try:
            from player import ocr_engine
            if ocr_engine.hold():
                state["holds"].append("ocr")
                _note("holding OCR engine")
        except Exception as exc:  # noqa: BLE001
            logger.debug("[preload] ocr hold unavailable: %s", exc)

    # Embedding + Laya: held when any form_filler node ranks/scores fields.
    if needs["embedding"]:
        try:
            from AI import embedding_server
            if embedding_server.hold():
                state["holds"].append("embedding")
                _note("holding embedding server")
        except Exception as exc:  # noqa: BLE001
            logger.debug("[preload] embedding hold unavailable: %s", exc)
    if needs["laya"]:
        try:
            from AI import laya_client
            if laya_client.hold():
                state["holds"].append("laya")
                _note("holding Laya engine")
        except Exception as exc:  # noqa: BLE001
            logger.debug("[preload] laya hold unavailable: %s", exc)

    # Resolve + filter the generation models to GGUFs that exist; cap at
    # _MAX_MODELS.  Scan order is the chain's node-list order, not the
    # execution order - the pre-started model is best effort either way.
    resolved: List[str] = []
    for raw in needs["models"]:
        path = _resolve_model(raw)
        if path and path not in resolved:
            resolved.append(path)
        if len(resolved) >= _MAX_MODELS:
            break

    state["models"] = resolved
    if not resolved:
        if needs["models"]:
            state["skipped_reason"] = "no usable local models"
            _note("no usable local models for: %s"
                  % ", ".join(needs["models"]))
        else:
            state["skipped_reason"] = "no generation models in chain"
            _note("no generation models in chain "
                  "(holds above still cover embed/Laya/OCR)")
        _spawn_engine_prewarm()
        return state

    _note("chain needs %d generation model(s): %s"
          % (len(resolved),
             ", ".join(os.path.basename(m) for m in resolved)))

    # Hold the generation server for the chain's duration: the holds keep
    # the mid-burst unload scheduler away, so the engine survives every
    # switch between the chain's nodes.
    try:
        from AI import generation_hold
        if generation_hold.hold():
            state["held"] = True
            state["holds"].append("generation")
            _note("holding generation engine")
    except Exception as exc:  # noqa: BLE001
        logger.warning("[preload] generation hold failed: %s", exc)

    # Pre-start the FIRST model in the background (see _spawn_prewarm).
    _spawn_prewarm(resolved[0], log_fn)

    _spawn_engine_prewarm()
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

    try:
        from player import ocr_engine
        if "ocr" in (state.get("holds") or []):
            ocr_engine.unhold()
    except Exception:
        pass

    if log_fn and state.get("held"):
        log_fn("Chain preload: engine holds released")