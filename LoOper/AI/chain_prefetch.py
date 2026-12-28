"""Lookahead engine prefetch — the middle ground of the consumption profiles.

The burst policy loads a model per use and unloads it after; the resident
policy (``free`` profile / toggle on) holds everything for the whole chain.
This module implements ``mid`` and ``high``: background workers warm the
engines the ladder nodes AHEAD of the executor need, while earlier nodes
execute:

  mid   1 step ahead   (the next node's engines)
  high  3 steps ahead  (the next three nodes' engines, unioned)

The warm-up is ASYNCHRONOUS and never gated by node execution:

  * ``start_chain`` kicks the HEAD of the ladder right away (positions
    0..depth-1), so the first nodes get the whole chain-start setup window
    as lead time instead of a single node.
  * ``before_node`` records the executor's ladder position and queues the
    jobs for the window ahead; the warm runs on its own daemon thread while
    the node executes.
  * Per-engine in-flight flags (``embed_running`` etc.) keep independent
    engines warming in PARALLEL - a slow OCR cold load never suppresses the
    generation kick (the old single ``busy`` flag did exactly that).
  * Cold pre-starts run OUTSIDE the state lock: the executor's
    ``before_node``/``end_chain`` hooks never wait for a warm in progress.
  * Every job carries its consumer's ladder position; a job whose consumer
    the executor already reached (``exec_index >= pos``) is dropped, not
    forced - the node loads the engine through its own path by then.

Warming means, per engine the upcoming window needs:

  embedding / Laya   hold (pin against the idle unloader) AND pre-start
                     (``get_embed_client`` / ``ensure_running``) so the next
                     node finds the engine already LOADED, not merely
                     allowed to stay loaded; they are separate processes and
                     always safe to warm while another node runs.
  OCR                hold (``ocr_engine.hold``) AND pre-warm
                     (``ocr_engine.ensure_warm``) the resident paddle worker
                     when an upcoming node reads its input by OCR - its own
                     process, always safe to warm while another node runs.
  generation         pre-start + hold the FIRST upcoming model on the gateway
                     engine - but only when the node currently executing
                     needs no generation model and the consumer is still
                     ahead, so the engine is never switched underneath a
                     live AI node.  One generation warm runs at a time.
The single-engine limit stands: only one generation model can be resident;
later models still pay one cold start at their switch point.

The ladder is the topological execution order of the workflow graph, computed
once per run (``start_chain``).  Every operation is best-effort: never raises,
never unloads anything it did not hold, never blocks node execution, and is
gated by ``AI.engine_residency.resident_allowed()`` — on a machine that
cannot afford the hold, mid/high degrade to exactly the burst policy.

``end_chain`` releases every lease the prefetch took and stops in-flight
workers from holding NEW engines; the executor calls it from its single
cleanup choke point, so stop/failure/success all release.
"""

import logging
import os
import threading
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)

#: Node types whose own data carries a generation GGUF (code nodes run a
#: GGUF through the Code Studio worker when llamacpp is on).
_GEN_TYPES = ("llm", "conditional", "input", "orchestrator", "code")
#: Node types that rank fields with the local embedding server.
_EMBED_TYPES = ("form_filler",)
#: Node types that score with Laya.
_LAYA_TYPES = ("form_filler",)
#: The model Handle nodes drive (same fixed name chain_model_preload uses).
_HANDLE_MODEL = "LocateAnything-3B-Q8_0.gguf"

_START_TIMEOUT = 10.0


def _truthy(value) -> bool:
    return str(value or "").strip().lower() in ("true", "1", "yes", "on")


def _resolve_model(model: str) -> Optional[str]:
    """Absolute GGUF path that exists, else None (shared with the preload)."""
    try:
        from AI.chain_model_preload import _resolve_model
        return _resolve_model(model)
    except Exception:  # noqa: BLE001
        if model and os.path.isabs(model):
            return model if os.path.exists(model) else None
        return None


def _node_uses_ocr(node: Any) -> bool:
    """OCR-input detection, shared with the chain-start preload scan."""
    try:
        from AI.chain_model_preload import _node_uses_ocr as _scan
        return bool(_scan(node))
    except Exception:  # noqa: BLE001
        return False


# ------------------------------------------------------------- the ladder ---

def build_ladder(workflow_graph: Dict[str, Any]) -> List[str]:
    """Topological execution order of the graph (Kahn, graph-order stable).

    Edges are the exec inputs (``inputs[].from_node``).  A cyclic remainder
    (a loop-back edge) is appended in graph order: the ladder is a prefetch
    HINT, never an execution mandate — the executor decides what actually
    runs, and a wrong hint only costs a pointless warm.
    """
    if not isinstance(workflow_graph, dict) or not workflow_graph:
        return []
    ids = list(workflow_graph.keys())
    deps: Dict[str, set] = {}
    for nid in ids:
        node = workflow_graph.get(nid) or {}
        srcs = set()
        for inp in (node.get("inputs") or []):
            if not isinstance(inp, dict):
                continue
            src = inp.get("from_node")
            if src in workflow_graph and src != nid:
                srcs.add(src)
        deps[nid] = srcs
    ladder: List[str] = []
    placed = set()
    while len(ladder) < len(ids):
        progressed = False
        for nid in ids:
            if nid in placed:
                continue
            if deps[nid] <= placed:
                ladder.append(nid)
                placed.add(nid)
                progressed = True
        if not progressed:
            # Cycle remainder: best effort, graph order.
            for nid in ids:
                if nid not in placed:
                    ladder.append(nid)
                    placed.add(nid)
            break
    return ladder


def node_ai_needs(node: Any) -> Dict[str, Any]:
    """Which engines *this* graph node pulls: ``models`` / ``embedding`` / ``laya`` / ``ocr``.

    Best-effort per node TYPE (the graph node shape, unlike the chain_config
    lists the chain-start preload scans): llm/conditional/input/orchestrator/
    code carry a generation GGUF (llm/code only when llamacpp is on),
    form_filler ranks with the embedding server and scores with Laya, handle
    drives LocateAnything, and any node reading its input by OCR
    (``input_source`` ocr/screen, or a picked ``ocr_region``) pulls the
    resident paddle worker.  Properties are read from BOTH shapes a node
    uses: nested ``data`` / ``llm_configuration`` and the graph-UI
    TOP-LEVEL shape (an empty ``data``).
    """
    needs: Dict[str, Any] = {"models": [], "embedding": False, "laya": False,
                             "ocr": False}
    if not isinstance(node, dict):
        return needs
    ntype = str(node.get("type") or "").strip().lower()
    data = node.get("data") or {}
    if not isinstance(data, dict):
        data = {}
    merged = dict(data)
    conf = data.get("llm_configuration")
    if isinstance(conf, dict):
        merged.update(conf)

    if ntype in _EMBED_TYPES:
        needs["embedding"] = True
    if ntype in _LAYA_TYPES:
        needs["laya"] = True
    if ntype == "handle":
        needs["models"].append(_HANDLE_MODEL)
    elif ntype in _GEN_TYPES:
        path = ""
        if ntype == "conditional":
            engine = str(node.get("llm_engine")
                         or merged.get("llm_engine") or "llamacpp").strip().lower()
            if engine in ("llamacpp", "llama.cpp", "llama_cpp"):
                path = str(node.get("llm_model") or node.get("model")
                           or merged.get("llm_model") or "").strip()
        elif ntype in ("llm", "code") and not (
                _truthy(merged.get("use_llamacpp"))
                or _truthy(node.get("use_llamacpp"))):
            # llm/code pull a local model only when llamacpp is on; the flag
            # lives in data OR at the node top level (graph-UI shape).
            path = ""
        else:
            path = str(merged.get("llamacpp_model_path")
                       or node.get("llamacpp_model_path")
                       or merged.get("model")
                       or node.get("model") or "").strip()
        if path:
            needs["models"].append(path)
    if _node_uses_ocr(node):
        needs["ocr"] = True
    return needs


def _window_jobs(state: Dict[str, Any], positions: List[int],
                workflow_graph: Dict[str, Any]) -> List[tuple]:
    """Engine jobs for the ladder *positions*, each with its consumer's
    ladder position so the worker can drop stale jobs later.

    Job shapes: ``("embed", pos)`` / ``("laya", pos)`` / ``("ocr", pos)`` /
    ``("gen", model, pos)``.  Embed/Laya/OCR appear at most once (earliest
    consumer); generation appears once per distinct model (earliest consumer
    first - the single engine warms them in ladder order).
    """
    ladder = state.get("ladder") or []
    jobs: List[tuple] = []
    seen_models = set()
    embed_pos = laya_pos = ocr_pos = None
    for pos in positions:
        if pos < 0 or pos >= len(ladder):
            continue
        needs = node_ai_needs(workflow_graph.get(ladder[pos]) or {})
        if needs["embedding"] and embed_pos is None:
            embed_pos = pos
        if needs["laya"] and laya_pos is None:
            laya_pos = pos
        if needs.get("ocr") and ocr_pos is None:
            ocr_pos = pos
        for model in needs["models"]:
            if model not in seen_models:
                seen_models.add(model)
                jobs.append(("gen", model, pos))
    # The independent engines go first: cheap holds, quick wins, and the
    # generation cold load (the slow one) runs last.
    if embed_pos is not None:
        jobs.insert(0, ("embed", embed_pos))
    if laya_pos is not None:
        jobs.insert(0, ("laya", laya_pos))
    if ocr_pos is not None:
        jobs.insert(0, ("ocr", ocr_pos))
    return jobs


def _stop_requested(state: Dict[str, Any]) -> bool:
    """True once ``end_chain`` has set the stop event."""
    stop = state.get("stop")
    try:
        return bool(stop is not None and stop.is_set())
    except Exception:  # noqa: BLE001
        return False


def _stale(state: Dict[str, Any], pos: int) -> bool:
    """True when the executor already reached ladder position *pos*.

    The consumer is running (or done): warming for it now is pointless - the
    node loads the engine through its own path from here.
    """
    with state.get("lock") or _NULL_LOCK:
        exec_index = int(state.get("exec_index", -1))
    return pos >= 0 and exec_index >= pos


def _gen_window_open(state: Dict[str, Any], pos: int,
                    workflow_graph: Dict[str, Any]) -> bool:
    """True when switching the generation engine NOW is safe AND useful.

    Dropped when the consumer is already reached, or when the node the
    executor is on RIGHT NOW owns the engine (the kick-time ``gen_safe``
    check is a snapshot - the executor may have moved on since).
    """
    with state.get("lock") or _NULL_LOCK:
        exec_index = int(state.get("exec_index", -1))
    if pos >= 0 and exec_index >= pos:
        return False
    ladder = state.get("ladder") or []
    if 0 <= exec_index < len(ladder):
        current = node_ai_needs(
            workflow_graph.get(ladder[exec_index]) or {})
        if current["models"]:
            return False
    return True


# ------------------------------------------------------------- chain state ---

def start_chain(workflow_graph: Dict[str, Any], log_fn=None) -> Optional[Dict[str, Any]]:
    """Arm lookahead for one run; None when the profile has no lookahead.

    ``low`` (depth 0) and ``free`` (chain-start preload covers it) return
    None — the executor then never calls the hooks.
    """
    try:
        from AI.engine_residency import consumption_profile, lookahead_steps
        profile = consumption_profile()
        depth = int(lookahead_steps())
    except Exception as exc:  # noqa: BLE001
        logger.debug("[prefetch] profile unavailable: %s", exc)
        return None
    if depth <= 0:
        logger.info("[prefetch] not armed: profile=%s (lookahead depth %d)",
                    profile, depth)
        return None
    ladder = build_ladder(workflow_graph)
    if len(ladder) < 2:
        logger.info("[prefetch] not armed: profile=%s ladder has %d node(s)",
                    profile, len(ladder))
        return None
    logger.info("[prefetch] armed: profile=%s depth=%d ladder=%d node(s)",
                profile, depth, len(ladder))
    state = {
        "profile": profile,
        "depth": depth,
        "ladder": ladder,
        "index": {nid: i for i, nid in enumerate(ladder)},
        "lock": threading.Lock(),
        "exec_index": -1,
        "gen_held": False,
        "gen_model": "",
        "embed_held": False,
        "laya_held": False,
        "ocr_held": False,
        "gen_running": False,
        "embed_running": False,
        "laya_running": False,
        "ocr_running": False,
        "stop": threading.Event(),
        "log_fn": log_fn,
    }
    # Kick the HEAD of the ladder immediately: the first nodes get the whole
    # chain-start setup window as lead time, not just the node before them.
    _spawn_prefetch(state, None, workflow_graph)
    return state


def _log(state: Dict[str, Any], message: str, *args) -> None:
    if args:
        try:
            message = message % args
        except Exception:  # noqa: BLE001 - a format miss must not lose the log
            pass
    logger.info("[prefetch] %s", message)
    fn = state.get("log_fn")
    if fn:
        try:
            fn("[prefetch] %s" % message)
        except Exception:  # noqa: BLE001
            pass


def before_node(state: Optional[Dict[str, Any]], node_id: str,
                workflow_graph: Dict[str, Any]) -> None:
    """Hook run right BEFORE *node_id* executes.

    Records the executor's ladder position (the workers' staleness gate),
    releases a stale generation lease, then queues the lookahead jobs for
    the window ahead.  Never raises, never blocks on cold work: the worker
    runs on its own daemon thread and holds no lock while warming.
    """
    if not isinstance(state, dict) or not state.get("ladder"):
        return
    try:
        with state.get("lock") or _NULL_LOCK:
            state["exec_index"] = int(
                (state.get("index") or {}).get(node_id, -1))
        _release_gen_lease(state, node_id, workflow_graph)
        _spawn_prefetch(state, node_id, workflow_graph)
    except Exception as exc:  # noqa: BLE001
        logger.debug("[prefetch] before_node(%s) failed: %s", node_id, exc)


def _release_gen_lease(state: Dict[str, Any], node_id: str,
                       workflow_graph: Dict[str, Any]) -> None:
    """Drop the generation lease once the running node needs the engine.

    The node manages the engine through its own burst path from here; keeping
    the prefetch hold would only pin a model this node is about to replace.
    """
    with state.get("lock") or _NULL_LOCK:
        if not state.get("gen_held"):
            return
        current = node_ai_needs(workflow_graph.get(node_id) or {})
        if not current["models"]:
            return
        state["gen_held"] = False
        state["gen_model"] = ""
    try:
        from AI import generation_hold
        generation_hold.unhold()
        _log(state, "generation lease released (node %s owns the engine)",
             node_id)
    except Exception:  # noqa: BLE001
        pass


def _spawn_prefetch(state: Dict[str, Any], node_id: Optional[str],
                    workflow_graph: Dict[str, Any]) -> None:
    """Queue the lookahead jobs for the window ahead of the executor.

    ``node_id=None`` (the chain-start kick) warms the HEAD of the ladder -
    positions 0..depth-1 - with the generation engine safe to pre-start
    (nothing is running yet).  Otherwise the window is the *depth* nodes
    after *node_id*, and the generation engine may only be pre-started when
    *node_id* itself needs no generation model.

    Never blocks and never suppresses another engine's kick: ONE worker per
    engine KIND, so independent engines warm in PARALLEL (a 12 s OCR cold
    load must not delay a 6 s generation pre-start for the SAME consumer),
    and per-engine in-flight flags inside keep kicks from colliding.
    """
    depth = int(state.get("depth") or 0)
    if depth <= 0:
        return
    index = state.get("index") or {}
    if node_id is None:
        # Chain-start kick: at least TWO steps even for mid (depth 1).  A
        # depth-1 head window can land on a single non-AI node and warm
        # nothing, leaving the first AI node's engine (and the B-model the
        # SECOND AI node needs) to start one short op late.
        positions = list(range(0, max(depth, 2)))
        gen_safe = True
    else:
        idx = index.get(node_id)
        if idx is None:
            return
        positions = list(range(idx + 1, idx + 1 + depth))
        gen_safe = not node_ai_needs(
            workflow_graph.get(node_id) or {})["models"]
    jobs = _window_jobs(state, positions, workflow_graph)
    if not jobs:
        return
    for kind in ("embed", "laya", "ocr", "gen"):
        kind_jobs = [j for j in jobs if j[0] == kind]
        if not kind_jobs:
            continue
        try:
            threading.Thread(
                target=_prefetch_worker,
                args=(state, kind_jobs, workflow_graph, gen_safe),
                daemon=True,
            ).start()
        except Exception:  # noqa: BLE001 - a dead thread must not lose the run
            pass


def _hold_embed() -> bool:
    from AI import embedding_server
    return bool(embedding_server.hold())


def _release_embed() -> None:
    from AI import embedding_server
    embedding_server.unhold()


def _prewarm_embed() -> None:
    from AI import embedding_server
    embedding_server.get_embed_client()


def _hold_laya() -> bool:
    from AI import laya_client
    return bool(laya_client.hold())


def _release_laya() -> None:
    from AI import laya_client
    laya_client.unhold()


def _prewarm_laya() -> None:
    from AI import laya_client
    laya_client.ensure_running()


def _hold_ocr() -> bool:
    from player import ocr_engine
    return bool(ocr_engine.hold())


def _release_ocr() -> None:
    from player import ocr_engine
    ocr_engine.unhold()


def _prewarm_ocr() -> None:
    from player import ocr_engine
    ocr_engine.ensure_warm()


def _warm_engine_job(state: Dict[str, Any], pos: int,
                     hold_fn, release_fn, prewarm_fn,
                     held_key: str, run_key: str,
                     label: str) -> None:
    """Hold + pre-start one independent engine for the job's consumer.

    The state lock is held only for the fast bookkeeping (held/running
    flags); the cold pre-start runs OUTSIDE it so ``before_node`` /
    ``end_chain`` on the executor thread never wait for this worker.  If
    ``end_chain`` set the stop event while this job was holding, the hold
    is given straight back - a finished chain must not leak one.
    """
    if _stop_requested(state) or _stale(state, pos):
        return
    with state.get("lock") or _NULL_LOCK:
        if state.get(held_key) or state.get(run_key):
            return  # already held, or another worker is warming it now
        state[run_key] = True
    try:
        try:
            held = bool(hold_fn())
        except Exception:  # noqa: BLE001
            held = False
        if not held:
            return
        if _stop_requested(state):
            try:
                release_fn()
            except Exception:  # noqa: BLE001
                pass
            return
        with state.get("lock") or _NULL_LOCK:
            state[held_key] = True
        _log(state, "%s held for the lookahead (consumer at ladder %d)",
             label, pos)
        try:
            prewarm_fn()
            _log(state, "%s pre-warmed", label)
        except Exception:  # noqa: BLE001
            pass
    finally:
        with state.get("lock") or _NULL_LOCK:
            state[run_key] = False


def _warm_gen_job(state: Dict[str, Any], model: str, pos: int,
                 workflow_graph: Dict[str, Any],
                 gen_safe: bool) -> None:
    """Pre-start + lease the generation engine for one generation job.

    One generation warm runs at a time (``gen_running``); the job is dropped
    when the engine is already leased by an earlier kick, when the consumer
    is reached, or when the node the executor is on now owns the engine.
    """
    if not gen_safe or _stop_requested(state):
        return
    with state.get("lock") or _NULL_LOCK:
        if state.get("gen_running") or state.get("gen_held"):
            return  # one warm at a time; an existing lease has priority
        state["gen_running"] = True
    try:
        if not _gen_window_open(state, pos, workflow_graph):
            _log(state, "generation warm dropped (consumer %d reached, "
                 "or the engine is busy)", pos)
            return
        _warm_generation(state, model)
    finally:
        with state.get("lock") or _NULL_LOCK:
            state["gen_running"] = False


def _prefetch_worker(state: Dict[str, Any], jobs: List[tuple],
                     workflow_graph: Dict[str, Any],
                     gen_safe: bool) -> None:
    """Consume one engine kind's jobs (``_spawn_prefetch`` starts one worker
    per kind, so independent engines warm in parallel).  Per-engine
    in-flight flags keep concurrent kicks from colliding; the generation
    job is gated by ``gen_safe`` and the staleness/lease checks above.
    """
    try:
        from AI.engine_residency import resident_allowed
        if not resident_allowed():
            logger.debug("[prefetch] skipped: residency refused (budget)")
            return
        for job in jobs:
            if _stop_requested(state):
                return
            kind = job[0]
            if kind == "gen":
                _warm_gen_job(state, job[1], job[2], workflow_graph,
                              gen_safe)
            elif kind == "embed":
                _warm_engine_job(state, job[1], _hold_embed, _release_embed,
                                 _prewarm_embed, "embed_held",
                                 "embed_running", "embedding server")
            elif kind == "laya":
                _warm_engine_job(state, job[1], _hold_laya, _release_laya,
                                 _prewarm_laya, "laya_held", "laya_running",
                                 "Laya")
            elif kind == "ocr":
                _warm_engine_job(state, job[1], _hold_ocr, _release_ocr,
                                 _prewarm_ocr, "ocr_held", "ocr_running",
                                 "OCR engine")
    except Exception as exc:  # noqa: BLE001
        logger.debug("[prefetch] worker failed: %s", exc)


def _gateway_url() -> str:
    try:
        from AI.config_loader import get_api_url
        return str(get_api_url() or "").rstrip("/")
    except Exception:  # noqa: BLE001
        return ""


def _warm_generation(state: Dict[str, Any], model: str) -> bool:
    """Pre-start *model* on the gateway engine and pin it; True = leased.

    Refuses when the gateway is unreachable or the GGUF is missing.  A
    DIFFERENT model running is switched: chains execute in a single slot and
    the gateway serialises engine lifecycles, so the running model can only
    be a leftover of this chain's previous node - switching it IS the
    prefetch win (the node's own _ensure_llamacpp_engine then finds its
    model loaded and skips the cold start).
    """
    resolved = _resolve_model(model)
    if not resolved:
        return False
    url = _gateway_url()
    if not url:
        return False
    try:
        import requests
        status = requests.get(url + "/llamacpp/status", timeout=_START_TIMEOUT)
        running = ""
        if status.status_code == 200:
            data = status.json()
            if isinstance(data, dict):
                running = str(data.get("model_path") or data.get("model") or "")
    except Exception:  # noqa: BLE001
        return False
    same = (running and
            os.path.normcase(os.path.abspath(running))
            == os.path.normcase(os.path.abspath(resolved)))
    if not same:
        try:
            resp = requests.post(url + "/llamacpp/start",
                                 json={"model_path": resolved},
                                 timeout=180)
            if resp.status_code != 200:
                logger.debug("[prefetch] /llamacpp/start failed: %s",
                             resp.status_code)
                return False
        except Exception:  # noqa: BLE001
            return False
    return _take_gen_lease(state, resolved)


def _take_gen_lease(state: Dict[str, Any], resolved: str) -> bool:
    if _stop_requested(state):
        return False  # the chain is over: do not pin a new lease
    with state.get("lock") or _NULL_LOCK:
        if _stop_requested(state):
            return False
        if state.get("gen_held") and state.get("gen_model") == resolved:
            return True
        state["gen_held"] = True
        state["gen_model"] = resolved
    try:
        from AI import generation_hold
        if generation_hold.hold():
            _log(state, "generation engine pre-started + held: %s",
                 os.path.basename(resolved))
            return True
    except Exception:  # noqa: BLE001
        pass
    # The hold was refused (budget) but the model IS loaded: keep the lease
    # bookkeeping so end_chain stays consistent; the burst policy may unload
    # it early, which is exactly the degradation mid/high accept.
    _log(state, "generation pre-started without a hold (budget refused): %s",
         os.path.basename(resolved))
    return True


class _NullLock:
    def __enter__(self):
        return None

    def __exit__(self, *args):
        return False


_NULL_LOCK = _NullLock()


def end_chain(state: Optional[Dict[str, Any]], log_fn=None) -> None:
    """Release every lease the prefetch took (idempotent, never raises).

    Also sets the stop event: in-flight workers must not hold NEW engines
    after the chain is over (a warm already in progress finishes its call;
    its hold is released here like any other).
    """
    if not isinstance(state, dict):
        return
    try:
        stop = state.get("stop")
        if stop is not None:
            stop.set()
    except Exception:  # noqa: BLE001
        pass
    released = []
    with state.get("lock") or _NULL_LOCK:
        if state.get("gen_held"):
            state["gen_held"] = False
            state["gen_model"] = ""
            released.append("generation")
        if state.get("embed_held"):
            state["embed_held"] = False
            released.append("embedding")
        if state.get("laya_held"):
            state["laya_held"] = False
            released.append("laya")
        if state.get("ocr_held"):
            state["ocr_held"] = False
            released.append("ocr")
    if "generation" in released:
        try:
            from AI import generation_hold
            generation_hold.unhold()
        except Exception:  # noqa: BLE001
            pass
    if "embedding" in released:
        try:
            from AI import embedding_server
            embedding_server.unhold()
        except Exception:  # noqa: BLE001
            pass
    if "laya" in released:
        try:
            from AI import laya_client
            laya_client.unhold()
        except Exception:  # noqa: BLE001
            pass
    if "ocr" in released:
        try:
            from player import ocr_engine
            ocr_engine.unhold()
        except Exception:  # noqa: BLE001
            pass
    if released:
        _log(state, "lookahead leases released: %s", ", ".join(released))