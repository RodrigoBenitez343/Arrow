"""Tests for chain_model_preload + context-window reset."""
import os
import sys
import threading

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))


def _make_chain(tmp_path, models=None):
    models = models or []
    return {
        "llm_nodes": [
            {
                "data": {
                    "llm_configuration": {
                        "use_llamacpp": "true",
                        "llamacpp_model_path": p,
                    }
                }
            }
            for p in models
        ],
        "conditional_nodes": [],
        "input_nodes": [],
        "orchestrator_nodes": [],
        "handle_nodes": [],
    }


def _fake_models_dir(tmp_path, names):
    d = tmp_path / "models"
    d.mkdir()
    for n in names:
        (d / n).write_bytes(b"x")
    return str(d)


def test_preload_scan_dedups_and_caps_at_5(tmp_path, monkeypatch):
    from AI import chain_model_preload
    from AI import config_loader

    models = [f"m{i}.gguf" for i in range(5)]
    _fake_models_dir(tmp_path, models)
    monkeypatch.setattr(config_loader, "get_models_dir", lambda: str(tmp_path / "models"))
    monkeypatch.setattr("AI.engine_residency.consumption_profile",
                        lambda: "free")
    monkeypatch.setattr(
        "AI.engine_residency.resident_allowed", lambda: True
    )
    # The free profile pre-warms the engines it holds: isolate the real ones.
    warmed = []
    monkeypatch.setattr("AI.embedding_server.get_embed_client",
                        lambda *a, **k: warmed.append("embed"))
    monkeypatch.setattr("AI.laya_client.ensure_running",
                        lambda *a, **k: warmed.append("laya"))
    monkeypatch.setattr(chain_model_preload, "_resolve_model", lambda p: os.path.join(str(tmp_path/"models"), p) if p else None)
    # The generation hold is gateway HTTP and the first-model pre-start runs
    # on a background thread: isolate both (no gateway in tests).
    monkeypatch.setattr("AI.generation_hold.hold", lambda *a, **k: True)
    monkeypatch.setattr("AI.generation_hold.unhold", lambda *a, **k: None)
    monkeypatch.setattr(chain_model_preload, "_prestart_generation",
                        lambda *a, **k: False)

    chain = {
        "llm_nodes": [{"data": {"llm_configuration": {"use_llamacpp": "true", "llamacpp_model_path": m}}} for m in models],
        "conditional_nodes": [],
        "input_nodes": [],
        "orchestrator_nodes": [],
        "handle_nodes": [],
        # embed/Laya holds are on-demand now: a form filler is what pulls them
        "form_filler_nodes": [{}],
    }
    models_seen = chain_model_preload._llm_nodes_models(chain)
    assert models_seen == models  # scan dedups but does not cap

    state = chain_model_preload.preload_chain_models(chain)
    assert len(state["models"]) <= 5
    assert state["models"][0].endswith("m0.gguf")
    # holding succeeded (gate patched on) -> both engines were pre-warmed.
    # The pre-warm runs on a daemon thread (it must not block chain start),
    # so wait for it to land instead of asserting synchronously.
    import time
    deadline = time.time() + 5.0
    while len(warmed) < 2 and time.time() < deadline:
        time.sleep(0.01)
    assert warmed == ["embed", "laya"]
    # give the module-level hold refcounts back (never leak into other tests)
    chain_model_preload.release_chain_models(state)


def test_preload_respects_residency_gate(monkeypatch):
    from AI import chain_model_preload
    monkeypatch.setattr("AI.engine_residency.consumption_profile",
                        lambda: "free")
    monkeypatch.setattr("AI.engine_residency.resident_allowed", lambda: False)
    state = chain_model_preload.preload_chain_models({"llm_nodes": []})
    assert state["skipped_reason"]
    assert not state["holds"]


# ------------------------------------------------- full-chain node scan ---

def test_scan_reads_graph_ui_top_level_shape():
    """demo.json regression: graph-UI nodes keep the LLM props at the TOP
    LEVEL with an empty data - the scan must still find model + OCR."""
    from AI import chain_model_preload as cmp_
    node = {
        "engine": "llamacpp",
        "use_llamacpp": True,                      # bool, not "true"
        "llamacpp_model_path": "llama-3.2-3b-instruct-q8_0.gguf",
        "model": "BitNet-b1.58-2B-4T/ggml-model-i2_s.gguf",
        "input_source": "ocr",
        "ocr_region": "[301, 143, 1139, 717]",
        "data": {},
        "llm_configuration": {},
    }
    # llamacpp_model_path wins over the hidden-combo 'model' property
    assert cmp_._llm_node_local_model(node) == "llama-3.2-3b-instruct-q8_0.gguf"
    needs = cmp_._scan_chain_needs({"llm_nodes": [node]})
    assert needs["models"] == ["llama-3.2-3b-instruct-q8_0.gguf"]
    assert needs["ocr"] is True


def test_scan_covers_code_nodes_and_both_shapes():
    from AI import chain_model_preload as cmp_
    on = {"use_llamacpp": "true", "llamacpp_model_path": "c.gguf", "data": {}}
    off = {"use_llamacpp": "false", "llamacpp_model_path": "c.gguf", "data": {}}
    nested = {"data": {"llm_configuration": {"use_llamacpp": "true",
                                             "llamacpp_model_path": "n.gguf"}}}
    needs = cmp_._scan_chain_needs({"code_nodes": [on, off],
                                    "llm_nodes": [nested]})
    assert needs["models"] == ["c.gguf", "n.gguf"]


def test_embed_laya_holds_follow_form_filler_nodes(monkeypatch):
    from AI import chain_model_preload
    from AI import embedding_server, laya_client
    monkeypatch.setattr("AI.engine_residency.consumption_profile",
                        lambda: "free")
    monkeypatch.setattr("AI.engine_residency.resident_allowed", lambda: True)
    monkeypatch.setattr(chain_model_preload, "_resolve_model",
                        lambda p: "/m/" + p if p else None)
    monkeypatch.setattr(chain_model_preload, "_prestart_generation",
                        lambda *a, **k: False)
    monkeypatch.setattr("AI.generation_hold.hold", lambda *a, **k: True)
    monkeypatch.setattr("AI.generation_hold.unhold", lambda *a, **k: None)
    holds = []
    monkeypatch.setattr(embedding_server, "hold",
                        lambda *a, **k: holds.append("embed") or True)
    monkeypatch.setattr(embedding_server, "unhold", lambda *a, **k: None)
    monkeypatch.setattr(embedding_server, "get_embed_client",
                        lambda *a, **k: None)
    monkeypatch.setattr(laya_client, "hold",
                        lambda *a, **k: holds.append("laya") or True)
    monkeypatch.setattr(laya_client, "unhold", lambda *a, **k: None)
    monkeypatch.setattr(laya_client, "ensure_running", lambda *a, **k: None)

    chain = {"llm_nodes": [{"data": {"llm_configuration": {
        "use_llamacpp": "true", "llamacpp_model_path": "m.gguf"}}}]}
    # No form_filler node -> embed/Laya must NOT be held.
    state = chain_model_preload.preload_chain_models(chain)
    assert state["holds"] == ["generation"]
    assert holds == []
    chain_model_preload.release_chain_models(state)

    # With a form_filler node -> both held (and pre-warmed above).
    chain["form_filler_nodes"] = [{}]
    state = chain_model_preload.preload_chain_models(chain)
    assert "embedding" in state["holds"]
    assert "laya" in state["holds"]
    assert sorted(holds) == ["embed", "laya"]
    chain_model_preload.release_chain_models(state)


def test_preload_logs_every_skip_reason(monkeypatch):
    from AI import chain_model_preload
    notes = []
    log_fn = notes.append
    monkeypatch.setattr("AI.engine_residency.consumption_profile",
                        lambda: "low")
    state = chain_model_preload.preload_chain_models({"llm_nodes": []},
                                                     log_fn=log_fn)
    assert state["skipped_reason"] == "consumption profile low (pure burst)"
    assert any("pure burst" in n for n in notes)

    monkeypatch.setattr("AI.engine_residency.consumption_profile",
                        lambda: "mid")
    notes.clear()
    state = chain_model_preload.preload_chain_models({"llm_nodes": []},
                                                     log_fn=log_fn)
    assert "lookahead prefetch" in state["skipped_reason"]
    assert any("lookahead" in n for n in notes)

    # free with no models at all: the skip reason must be visible too
    monkeypatch.setattr("AI.engine_residency.consumption_profile",
                        lambda: "free")
    monkeypatch.setattr("AI.engine_residency.resident_allowed", lambda: True)
    notes.clear()
    state = chain_model_preload.preload_chain_models(
        {"llm_nodes": [], "form_filler_nodes": []}, log_fn=log_fn)
    assert state["skipped_reason"] == "no generation models in chain"
    assert any("no generation models" in n for n in notes)


def test_free_preload_prestarts_first_model_in_background(monkeypatch):
    from AI import chain_model_preload
    monkeypatch.setattr("AI.engine_residency.consumption_profile",
                        lambda: "free")
    monkeypatch.setattr("AI.engine_residency.resident_allowed", lambda: True)
    monkeypatch.setattr(chain_model_preload, "_resolve_model",
                        lambda p: "/m/" + p if p else None)
    monkeypatch.setattr("AI.generation_hold.hold", lambda *a, **k: True)
    unholds = []
    monkeypatch.setattr("AI.generation_hold.unhold",
                        lambda *a, **k: unholds.append("gen"))
    seen, done = [], threading.Event()

    def fake_prestart(model_path, log_fn=None):
        seen.append(model_path)
        done.set()
        return True

    monkeypatch.setattr(chain_model_preload, "_prestart_generation",
                        fake_prestart)
    chain = {
        "llm_nodes": [
            {"data": {"llm_configuration": {"use_llamacpp": "true",
                                            "llamacpp_model_path": "a.gguf"}}},
            {"data": {"llm_configuration": {"use_llamacpp": "true",
                                            "llamacpp_model_path": "b.gguf"}}},
        ],
    }
    state = chain_model_preload.preload_chain_models(chain)
    assert state["holds"] == ["generation"]
    assert state["models"] == ["/m/a.gguf", "/m/b.gguf"]
    # the FIRST scanned model is pre-started in the background
    assert done.wait(3.0)
    assert seen == ["/m/a.gguf"]
    chain_model_preload.release_chain_models(state)
    assert unholds == ["gen"]


# ------------------------------------------------------------------- OCR ---

def test_chain_ocr_scan():
    from AI import chain_model_preload as cmp_
    assert cmp_._node_uses_ocr(
        {"data": {"llm_configuration": {"input_source": "ocr"}}})
    assert cmp_._node_uses_ocr(
        {"data": {"llm_configuration": {"input_source": "1"}}})
    assert cmp_._node_uses_ocr({"data": {"ocr_region": "[1, 2, 3, 4]"}})
    assert not cmp_._node_uses_ocr(
        {"data": {"llm_configuration": {"input_source": "clipboard"}}})
    assert not cmp_._node_uses_ocr({"data": {"ocr_region": "null"}})
    assert not cmp_._node_uses_ocr(None)
    chain = {"llm_nodes": [
        {"data": {"llm_configuration": {"input_source": "screen"}}} ]}
    assert cmp_._chain_uses_ocr(chain)
    assert not cmp_._chain_uses_ocr({"llm_nodes": []})
    assert not cmp_._chain_uses_ocr(None)


def test_preload_holds_and_prewarms_ocr_for_ocr_chains(monkeypatch):
    from AI import chain_model_preload
    from player import ocr_engine as oe
    monkeypatch.setattr("AI.engine_residency.consumption_profile",
                        lambda: "free")
    monkeypatch.setattr("AI.engine_residency.resident_allowed",
                        lambda: True)
    warmed, unholds = [], []
    monkeypatch.setattr(oe, "hold", lambda: True)
    monkeypatch.setattr(oe, "ensure_warm",
                        lambda *a, **k: warmed.append("ocr"))
    monkeypatch.setattr(oe, "unhold", lambda *a, **k: unholds.append("ocr"))
    # NO local models at all: OCR holding must not depend on the model scan
    chain = {
        "llm_nodes": [
            {"data": {"llm_configuration": {"input_source": "ocr"}}}],
        "conditional_nodes": [], "input_nodes": [],
        "orchestrator_nodes": [], "handle_nodes": [],
    }
    state = chain_model_preload.preload_chain_models(chain)
    assert "ocr" in state["holds"]
    assert warmed == ["ocr"]
    chain_model_preload.release_chain_models(state)
    assert unholds == ["ocr"]


def test_preload_skips_ocr_for_chains_without_ocr_input(monkeypatch):
    from AI import chain_model_preload
    from player import ocr_engine as oe
    monkeypatch.setattr("AI.engine_residency.consumption_profile",
                        lambda: "free")
    monkeypatch.setattr("AI.engine_residency.resident_allowed",
                        lambda: True)
    monkeypatch.setattr(oe, "hold", lambda: (_ for _ in ()).throw(
        AssertionError("hold must not be attempted without OCR input")))
    chain = {
        "llm_nodes": [
            {"data": {"llm_configuration": {
                "use_llamacpp": "true", "llamacpp_model_path": "m.gguf",
                "input_source": "clipboard"}}}],
        "conditional_nodes": [], "input_nodes": [],
        "orchestrator_nodes": [], "handle_nodes": [],
    }
    state = chain_model_preload.preload_chain_models(chain)
    assert "ocr" not in state["holds"]


def test_erase_context_calls_slots_endpoint(monkeypatch):
    from AI.llama_cpp_engine import LlamaCppEngine

    called = []

    class FakeResp:
        status_code = 200
        text = '{"slots": [{"id": 0}, {"id": 1}]}'
        def json(self):
            return {"slots": [{"id": 0}, {"id": 1}]}

    class FakeReq:
        def get(self, url, timeout=5):
            called.append(("get", url))
            return FakeResp()
        def post(self, url, timeout=5):
            called.append(("post", url))
            return FakeResp()

    monkeypatch.setattr("requests.get", FakeReq().get)
    monkeypatch.setattr("requests.post", FakeReq().post)

    eng = LlamaCppEngine({"server_port": 9999})
    ok = eng.erase_context()
    assert ok is True
    posts = [u for kind, u in called if kind == "post"]
    assert any("erase" in u for u in posts)
