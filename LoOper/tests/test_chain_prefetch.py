"""Consumption-profile lookahead prefetch (AI/chain_prefetch.py).

Covers the ladder, the per-node engine scan, the profile resolution order
(override → config → legacy toggle → mid), the resident_allowed short-circuits
per profile, the arming rules per profile, the gen-lease release/hold
bookkeeping, and the mid/high skip in the chain-start preload.  No engine,
gateway or GGUF is touched: every hold/pre-start call site is monkeypatched.
"""
import os
import sys
import threading

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))


@pytest.fixture(autouse=True)
def _clean_residency():
    """No test may leak a forced toggle/profile into the next one."""
    from AI import engine_residency
    engine_residency.set_resident_mode(None)
    engine_residency.set_profile("")
    yield
    engine_residency.set_resident_mode(None)
    engine_residency.set_profile("")


@pytest.fixture
def _mid_profile(monkeypatch):
    from AI import engine_residency
    monkeypatch.setattr(engine_residency, "consumption_profile",
                        lambda: "mid")


def _graph():
    """a (sequence) -> b (form_filler) -> c (llm with a GGUF)."""
    return {
        "a": {"type": "sequence", "inputs": []},
        "b": {"type": "form_filler", "inputs": [{"from_node": "a"}]},
        "c": {"type": "llm", "inputs": [{"from_node": "b"}],
              "data": {"llm_configuration": {"use_llamacpp": "true",
                                             "llamacpp_model_path": "m.gguf"}}},
    }


# ------------------------------------------------------------------ ladder ---

def test_build_ladder_linear_order():
    from AI import chain_prefetch as cp
    assert cp.build_ladder(_graph()) == ["a", "b", "c"]


def test_build_ladder_handles_cycles_without_losing_nodes():
    from AI import chain_prefetch as cp
    graph = {
        "a": {"type": "llm", "inputs": [{"from_node": "b"}]},
        "b": {"type": "sequence", "inputs": [{"from_node": "a"}]},
    }
    ladder = cp.build_ladder(graph)
    assert sorted(ladder) == ["a", "b"]


def test_build_ladder_empty_and_missing_inputs():
    from AI import chain_prefetch as cp
    assert cp.build_ladder({}) == []
    assert cp.build_ladder(None) == []
    # an edge to a node outside the graph must not break the sort
    graph = {"a": {"type": "sequence", "inputs": [{"from_node": "ghost"}]}}
    assert cp.build_ladder(graph) == ["a"]


# ------------------------------------------------------------- node needs ---

def test_node_ai_needs_per_type():
    from AI import chain_prefetch as cp
    assert cp.node_ai_needs({"type": "sequence"}) == {
        "models": [], "embedding": False, "laya": False, "ocr": False}
    ff = cp.node_ai_needs({"type": "form_filler"})
    assert ff["embedding"] and ff["laya"] and not ff["models"]
    handle = cp.node_ai_needs({"type": "handle"})
    assert handle["models"] == ["LocateAnything-3B-Q8_0.gguf"]
    llm = cp.node_ai_needs({"type": "llm", "data": {"llm_configuration": {
        "use_llamacpp": "true", "llamacpp_model_path": "/m/x.gguf"}}})
    assert llm["models"] == ["/m/x.gguf"]
    # an llm node NOT using llamacpp pulls nothing local
    remote = cp.node_ai_needs({"type": "llm", "data": {
        "llm_configuration": {"use_llamacpp": "false"}}})
    assert remote["models"] == []
    cond = cp.node_ai_needs({"type": "conditional", "llm_engine": "llamacpp",
                             "llm_model": "c.gguf"})
    assert cond["models"] == ["c.gguf"]
    assert cp.node_ai_needs(None)["models"] == []
    # an OCR input source (or a picked region) pulls the resident paddle worker
    ocr_llm = cp.node_ai_needs({"type": "llm", "data": {
        "llm_configuration": {"use_llamacpp": "false",
                              "input_source": "ocr"}}})
    assert ocr_llm["ocr"] is True and not ocr_llm["models"]
    ocr_region = cp.node_ai_needs({"type": "llm", "data": {
        "ocr_region": "[10, 20, 300, 40]"}})
    assert ocr_region["ocr"] is True
    assert not cp.node_ai_needs({"type": "llm", "data": {
        "llm_configuration": {"input_source": "clipboard"}}})["ocr"]


def test_node_ai_needs_reads_top_level_and_code_nodes():
    from AI import chain_prefetch as cp
    # graph-UI TOP-LEVEL shape (empty data): props live on the node itself
    top = cp.node_ai_needs({"type": "llm", "use_llamacpp": True,
                            "llamacpp_model_path": "/m/top.gguf",
                            "data": {}})
    assert top["models"] == ["/m/top.gguf"]
    # a code node with llamacpp on pulls its GGUF; off pulls nothing
    code_on = cp.node_ai_needs({"type": "code", "data": {
        "use_llamacpp": "true", "llamacpp_model_path": "c.gguf"}})
    assert code_on["models"] == ["c.gguf"]
    code_off = cp.node_ai_needs({"type": "code", "data": {
        "use_llamacpp": "false", "llamacpp_model_path": "c.gguf"}})
    assert code_off["models"] == []
    # the llamacpp gate folds BOTH shapes: top-level true beats data false
    mixed = cp.node_ai_needs({"type": "llm", "use_llamacpp": "true",
                              "data": {"llm_configuration": {
                                  "use_llamacpp": "false",
                                  "llamacpp_model_path": "z.gguf"}}})
    assert mixed["models"] == ["z.gguf"]
    # a sequence node never pulls a model, whatever its top level carries
    seq = cp.node_ai_needs({"type": "sequence", "llamacpp_model_path": "s.gguf"})
    assert seq["models"] == []


# ---------------------------------------------------------------- profile ---

def test_profile_override_wins():
    from AI import engine_residency as er
    er.set_profile("HIGH")
    assert er.consumption_profile() == "high"
    assert er.lookahead_steps() == 3
    er.set_profile("bogus")           # invalid clears the override
    assert er.profile_forced() is False


def test_profile_resolution_falls_back_to_legacy_toggle(monkeypatch):
    from AI import config_loader, engine_residency as er
    monkeypatch.setattr(config_loader, "get_consumption_profile",
                        lambda: None)
    monkeypatch.setattr(config_loader, "get_keep_engines_loaded",
                        lambda: True)
    assert er.consumption_profile() == "free"
    monkeypatch.setattr(config_loader, "get_keep_engines_loaded",
                        lambda: False)
    assert er.consumption_profile() == "low"
    monkeypatch.setattr(config_loader, "get_keep_engines_loaded",
                        lambda: None)
    assert er.consumption_profile() == "mid"


def test_resident_allowed_short_circuits_per_profile(monkeypatch):
    from AI import engine_residency as er
    monkeypatch.setattr(er, "residents_allowed", lambda: True)
    er.set_profile("low")
    er.set_resident_mode(True)        # the toggle must NOT override low
    assert er.resident_allowed() is False
    er.set_profile("free")
    er.set_resident_mode(False)       # ...nor free
    assert er.resident_allowed() is True
    # mid/high fall through to the forced toggle, then the budget gate
    er.set_profile("mid")
    er.set_resident_mode(True)
    assert er.resident_allowed() is True
    er.set_resident_mode(False)
    assert er.resident_allowed() is False
    er.set_resident_mode(None)
    monkeypatch.setattr(er, "residents_allowed", lambda: False)
    assert er.resident_allowed() is False


def test_consumption_profile_config_validation(monkeypatch):
    from AI import config_loader
    for raw, expected in (("high", "high"), (" LOW ", "low"),
                          ("bogus", None), ("", None)):
        monkeypatch.setattr(config_loader, "get_llamacpp_config",
                            lambda raw=raw: {"consumption_profile": raw})
        assert config_loader.get_consumption_profile() == expected
    monkeypatch.setattr(config_loader, "get_llamacpp_config", lambda: {})
    assert config_loader.get_consumption_profile() is None


# ----------------------------------------------------------- chain arming ---

def test_start_chain_arms_only_mid_and_high(_mid_profile, monkeypatch):
    from AI import chain_prefetch as cp
    # the head-window kick is out of scope for the arming assertions
    monkeypatch.setattr(cp, "_prefetch_worker", lambda *a, **k: None)
    state = cp.start_chain(_graph())
    assert state is not None
    assert state["depth"] == 1 and state["ladder"] == ["a", "b", "c"]


def test_start_chain_off_for_low_and_free(monkeypatch):
    from AI import chain_prefetch as cp, engine_residency as er
    monkeypatch.setattr(cp, "_prefetch_worker", lambda *a, **k: None)
    for profile, depth in (("low", 0), ("free", 0), ("high", 3)):
        monkeypatch.setattr(er, "consumption_profile", lambda p=profile: p)
        monkeypatch.setattr(er, "lookahead_steps",
                            lambda d=depth: d)
        state = cp.start_chain(_graph())
        if depth <= 0:
            assert state is None
        else:
            assert state["depth"] == 3


def test_start_chain_needs_at_least_two_nodes(monkeypatch):
    from AI import chain_prefetch as cp, engine_residency as er
    monkeypatch.setattr(er, "consumption_profile", lambda: "mid")
    assert cp.start_chain({"a": {"type": "sequence"}}) is None


# ------------------------------------------------------- prefetch behaviour ---

def _wait_calls(calls, n, timeout=3.0):
    """Wait until *n* worker calls were recorded (one worker per engine
    kind, started in parallel - the order is not deterministic)."""
    import time
    deadline = time.time() + timeout
    while len(calls) < n and time.time() < deadline:
        time.sleep(0.01)
    return len(calls) == n


def test_before_node_warms_upcoming_engines(_mid_profile, monkeypatch):
    from AI import chain_prefetch as cp
    calls = []

    def fake_worker(state, jobs, graph, gen_safe):
        calls.append((list(jobs), gen_safe))

    monkeypatch.setattr(cp, "_prefetch_worker", fake_worker)
    graph = _graph()
    state = cp.start_chain(graph)
    # The chain-start kick covers at least TWO ladder steps even for mid
    # (depth 1): b's embed+laya start warming at chain start as lead time,
    # so two workers are already on their way.
    assert _wait_calls(calls, 2)
    n_head = len(calls)
    # node "a" (no AI) runs -> the window covers b (embed+laya) at depth 1;
    # one worker PER KIND, so embed and laya warm in parallel.  At runtime
    # the held/running flags de-duplicate this kick against the head kick;
    # recording it twice here is expected.
    cp.before_node(state, "a", graph)
    assert _wait_calls(calls, n_head + 2)
    by_kind = {j[0][0][0]: j for j in calls[n_head:]}
    assert by_kind["laya"] == ([("laya", 1)], True)
    assert by_kind["embed"] == ([("embed", 1)], True)


def test_before_node_passes_ocr_need_from_the_window(_mid_profile,
                                                     monkeypatch):
    from AI import chain_prefetch as cp
    calls = []

    def fake_worker(state, jobs, graph, gen_safe):
        calls.append((list(jobs), gen_safe))

    monkeypatch.setattr(cp, "_prefetch_worker", fake_worker)
    graph = {
        "a": {"type": "sequence", "inputs": []},
        "b": {"type": "llm", "inputs": [{"from_node": "a"}],
              "data": {"llm_configuration": {"input_source": "ocr"}}},
    }
    state = cp.start_chain(graph)
    # The chain-start kick (mid kicks >= 2 steps) already covers b's OCR need
    assert _wait_calls(calls, 1)
    n_head = len(calls)
    cp.before_node(state, "a", graph)   # window = b: OCR input, no GGUF
    assert _wait_calls(calls, n_head + 1)
    assert calls[n_head:] == [([("ocr", 1)], True)]


def test_before_node_never_switches_gen_under_an_ai_node(_mid_profile,
                                                          monkeypatch):
    from AI import chain_prefetch as cp
    calls = []

    def fake_worker(state, jobs, graph, gen_safe):
        calls.append((list(jobs), gen_safe))

    monkeypatch.setattr(cp, "_prefetch_worker", fake_worker)
    graph = {
        "x0": {"type": "sequence", "inputs": []},
        "x": {"type": "llm", "inputs": [{"from_node": "x0"}],
              "data": {"llm_configuration": {"use_llamacpp": "true",
                                             "llamacpp_model_path": "x.gguf"}}},
        "y": {"type": "form_filler", "inputs": [{"from_node": "x"}]},
    }
    state = cp.start_chain(graph)
    # The chain-start kick (mid kicks >= 2 steps) covers x: its gen model
    # pre-starts at chain start (nothing is running yet -> gen_safe True).
    assert _wait_calls(calls, 1)
    n_head = len(calls)
    assert calls[0] == ([("gen", "x.gguf", 1)], True)
    cp.before_node(state, "x", graph)   # x NEEDS gen: gen_safe must be False
    assert _wait_calls(calls, n_head + 2)
    # the window is y at ladder position 2 (x0, x, y); gen stays off
    by_kind = {j[0][0][0]: j for j in calls[n_head:]}
    assert by_kind["laya"] == ([("laya", 2)], False)
    assert by_kind["embed"] == ([("embed", 2)], False)
    assert "gen" not in by_kind


def test_start_chain_kicks_head_window(_mid_profile, monkeypatch):
    from AI import chain_prefetch as cp
    calls = []

    def fake_worker(state, jobs, graph, gen_safe):
        calls.append((list(jobs), gen_safe))

    monkeypatch.setattr(cp, "_prefetch_worker", fake_worker)
    graph = {
        "a": {"type": "form_filler", "inputs": []},
        "b": {"type": "sequence", "inputs": [{"from_node": "a"}]},
    }
    cp.start_chain(graph)
    assert _wait_calls(calls, 2)
    # The head window covers at least TWO steps even for mid (depth 1):
    # position 0 (a form filler -> laya+embed) kicked at chain start so
    # node "a" gets the whole setup as lead time; position 1 (b, no AI)
    # contributes nothing.
    by_kind = {j[0][0][0]: j for j in calls}
    assert by_kind["laya"] == ([("laya", 0)], True)
    assert by_kind["embed"] == ([("embed", 0)], True)


def test_before_node_tracks_executor_position(_mid_profile, monkeypatch):
    from AI import chain_prefetch as cp
    monkeypatch.setattr(cp, "_prefetch_worker", lambda *a, **k: None)
    graph = _graph()
    state = cp.start_chain(graph)
    assert state["exec_index"] == -1
    cp.before_node(state, "b", graph)
    assert state["exec_index"] == 1


def test_before_node_ignores_unknown_nodes(_mid_profile):
    from AI import chain_prefetch as cp
    state = cp.start_chain(_graph())
    cp.before_node(state, "not-in-ladder", _graph())   # must not raise
    cp.before_node(None, "a", _graph())                # must not raise


# ------------------------------------------------- worker pre-start (warm) ---

def _worker_state():
    return {"lock": threading.Lock(), "embed_held": False,
            "laya_held": False, "gen_held": False, "gen_model": "",
            "ocr_held": False, "log_fn": None, "exec_index": -1,
            "gen_running": False, "embed_running": False,
            "laya_running": False, "ocr_running": False,
            "stop": threading.Event(), "ladder": [], "depth": 1}


def test_prefetch_worker_holds_and_prestarts_both_engines(monkeypatch):
    from AI import chain_prefetch as cp, engine_residency as er
    import AI.embedding_server as es
    import AI.laya_client as lc
    monkeypatch.setattr(er, "resident_allowed", lambda: True)
    warmed = []
    monkeypatch.setattr(es, "hold", lambda: True)
    monkeypatch.setattr(es, "get_embed_client",
                        lambda *a, **k: warmed.append("embed"))
    monkeypatch.setattr(lc, "hold", lambda: True)
    monkeypatch.setattr(lc, "ensure_running",
                        lambda *a, **k: warmed.append("laya"))
    state = _worker_state()
    cp._prefetch_worker(state, [("embed", 1), ("laya", 1)], {}, True)
    assert state["embed_held"] is True and state["laya_held"] is True
    # a hold alone would only protect an ALREADY-loaded engine: the worker
    # must pre-start both so the next node pays no cold load
    assert warmed == ["embed", "laya"]
    assert state["embed_running"] is False
    assert state["laya_running"] is False


def test_prefetch_worker_survives_a_prestart_failure(monkeypatch):
    from AI import chain_prefetch as cp, engine_residency as er
    import AI.embedding_server as es
    import AI.laya_client as lc
    monkeypatch.setattr(er, "resident_allowed", lambda: True)
    monkeypatch.setattr(es, "hold", lambda: True)

    def _boom(*a, **k):
        raise RuntimeError("server refused to start")

    monkeypatch.setattr(es, "get_embed_client", _boom)
    monkeypatch.setattr(lc, "hold", lambda: True)
    monkeypatch.setattr(lc, "ensure_running", _boom)
    state = _worker_state()
    cp._prefetch_worker(state, [("embed", 1), ("laya", 1)], {}, True)  # no raise
    # the holds survived even though the pre-starts failed
    assert state["embed_held"] is True and state["laya_held"] is True


def test_prefetch_worker_holds_and_prewarms_ocr(monkeypatch):
    from AI import chain_prefetch as cp, engine_residency as er
    from player import ocr_engine as oe
    monkeypatch.setattr(er, "resident_allowed", lambda: True)
    warmed = []
    monkeypatch.setattr(oe, "hold", lambda: True)
    monkeypatch.setattr(oe, "ensure_warm",
                        lambda *a, **k: warmed.append("ocr"))
    state = _worker_state()
    cp._prefetch_worker(state, [("ocr", 1)], {}, True)
    assert state["ocr_held"] is True
    # a hold alone would only protect an ALREADY-loaded engine: the worker
    # must pre-warm it so the next OCR node pays no cold load
    assert warmed == ["ocr"]
    assert state["ocr_running"] is False
    oe.unhold()   # give the (monkeypatched) refcount back


def test_prefetch_worker_refuses_ocr_below_the_budget(monkeypatch):
    from AI import chain_prefetch as cp, engine_residency as er
    from player import ocr_engine as oe
    monkeypatch.setattr(er, "resident_allowed", lambda: False)
    monkeypatch.setattr(oe, "hold", lambda: (_ for _ in ()).throw(
        AssertionError("hold must not be attempted when refused")))
    state = _worker_state()
    cp._prefetch_worker(state, [("ocr", 1)], {}, True)
    assert state["ocr_held"] is False and state["ocr_running"] is False


def test_prefetch_worker_refuses_below_the_budget(monkeypatch):
    from AI import chain_prefetch as cp, engine_residency as er
    import AI.embedding_server as es
    monkeypatch.setattr(er, "resident_allowed", lambda: False)
    monkeypatch.setattr(es, "hold", lambda: (_ for _ in ()).throw(
        AssertionError("hold must not be attempted when refused")))
    state = _worker_state()
    cp._prefetch_worker(state, [("embed", 1)], {}, True)
    assert state["embed_held"] is False and state["embed_running"] is False


# ------------------------------------------------- gen job gating (stale) ---

def _gen_job_setup(monkeypatch):
    from AI import chain_prefetch as cp
    warmed = []
    monkeypatch.setattr(cp, "_warm_generation",
                        lambda state, model: warmed.append(model) or True)
    return cp, warmed


def test_gen_job_dropped_when_consumer_reached(monkeypatch):
    cp, warmed = _gen_job_setup(monkeypatch)
    state = _worker_state()
    state["exec_index"] = 2
    cp._warm_gen_job(state, "x.gguf", 1, {}, True)
    assert warmed == []          # consumer at ladder 1 already reached
    assert state["gen_running"] is False


def test_gen_job_dropped_when_engine_already_held(monkeypatch):
    cp, warmed = _gen_job_setup(monkeypatch)
    state = _worker_state()
    state["gen_held"] = True
    cp._warm_gen_job(state, "x.gguf", 3, {}, True)
    assert warmed == []          # an earlier kick's lease has priority


def test_gen_job_warms_when_window_open(monkeypatch):
    cp, warmed = _gen_job_setup(monkeypatch)
    state = _worker_state()      # exec_index -1: nothing running yet
    cp._warm_gen_job(state, "x.gguf", 1, {}, True)
    assert warmed == ["x.gguf"]
    assert state["gen_running"] is False


def test_gen_job_dropped_under_a_live_ai_node(monkeypatch):
    cp, warmed = _gen_job_setup(monkeypatch)
    state = _worker_state()
    state["exec_index"] = 0
    state["ladder"] = ["x", "y"]
    graph = {"x": {"type": "llm", "data": {"llm_configuration": {
        "use_llamacpp": "true", "llamacpp_model_path": "x.gguf"}}}}
    cp._warm_gen_job(state, "y.gguf", 1, graph, True)
    assert warmed == []          # the node on the executor owns the engine


def test_end_chain_sets_the_stop_event(_mid_profile):
    from AI import chain_prefetch as cp
    state = cp.start_chain(_graph())
    cp.end_chain(state)
    assert state["stop"].is_set()


# -------------------------------------------------------------- gen lease ---

def test_gen_lease_taken_and_released_when_node_owns_engine(_mid_profile,
                                                             monkeypatch):
    from AI import chain_prefetch as cp, generation_hold
    unholds = []
    monkeypatch.setattr(generation_hold, "unhold",
                        lambda *a, **k: unholds.append(1))
    # the prefetch worker itself is out of scope here: isolate it
    monkeypatch.setattr(cp, "_prefetch_worker", lambda *a, **k: None)
    graph = _graph()
    state = cp.start_chain(graph)
    state["gen_held"] = True
    state["gen_model"] = "/m/next.gguf"
    # a non-AI node runs: the lease survives (the engine is still free)
    cp.before_node(state, "a", graph)
    assert state["gen_held"] is True and not unholds
    # the AI node arrives: it owns the engine now, the lease is dropped
    cp.before_node(state, "c", graph)
    assert state["gen_held"] is False and state["gen_model"] == ""
    assert len(unholds) == 1


def test_take_gen_lease_bookkeeping(_mid_profile, monkeypatch):
    from AI import chain_prefetch as cp, generation_hold
    monkeypatch.setattr(generation_hold, "hold", lambda *a, **k: True)
    state = cp.start_chain(_graph())
    assert cp._take_gen_lease(state, "/m/x.gguf") is True
    assert state["gen_held"] and state["gen_model"] == "/m/x.gguf"
    # a second take for the SAME model is idempotent, no double hold
    holds = []
    monkeypatch.setattr(generation_hold, "hold",
                        lambda *a, **k: holds.append(1) or True)
    assert cp._take_gen_lease(state, "/m/x.gguf") is True
    assert not holds


# ------------------------------------------------------------- end_chain ---

def test_end_chain_releases_every_lease_once(_mid_profile, monkeypatch):
    from AI import chain_prefetch as cp
    import AI.embedding_server as embedding_server
    import AI.laya_client as laya_client
    import AI.generation_hold as generation_hold
    from player import ocr_engine as oe
    calls = []
    monkeypatch.setattr(embedding_server, "unhold",
                        lambda *a, **k: calls.append("embed"))
    monkeypatch.setattr(laya_client, "unhold",
                        lambda *a, **k: calls.append("laya"))
    monkeypatch.setattr(generation_hold, "unhold",
                        lambda *a, **k: calls.append("gen"))
    monkeypatch.setattr(oe, "unhold", lambda *a, **k: calls.append("ocr"))
    state = cp.start_chain(_graph())
    state.update({"gen_held": True, "gen_model": "/m/x.gguf",
                  "embed_held": True, "laya_held": True, "ocr_held": True})
    cp.end_chain(state)
    assert sorted(calls) == ["embed", "gen", "laya", "ocr"]
    assert not (state["gen_held"] or state["embed_held"]
                or state["laya_held"] or state["ocr_held"])
    cp.end_chain(state)                 # idempotent
    assert sorted(calls) == ["embed", "gen", "laya", "ocr"]
    cp.end_chain(None)                  # never raises