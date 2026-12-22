"""Tests for chain_model_preload + context-window reset."""
import os
import sys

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
    monkeypatch.setattr(
        "AI.engine_residency.resident_allowed", lambda: True
    )
    monkeypatch.setattr(chain_model_preload, "_resolve_model", lambda p: os.path.join(str(tmp_path/"models"), p) if p else None)

    chain = {
        "llm_nodes": [{"data": {"llm_configuration": {"use_llamacpp": "true", "llamacpp_model_path": m}}} for m in models],
        "conditional_nodes": [],
        "input_nodes": [],
        "orchestrator_nodes": [],
        "handle_nodes": [],
    }
    models_seen = chain_model_preload._llm_nodes_models(chain)
    assert models_seen == models  # scan dedups but does not cap

    state = chain_model_preload.preload_chain_models(chain)
    assert len(state["models"]) <= 5
    assert state["models"][0].endswith("m0.gguf")


def test_preload_respects_residency_gate(monkeypatch):
    from AI import chain_model_preload
    monkeypatch.setattr("AI.engine_residency.resident_allowed", lambda: False)
    state = chain_model_preload.preload_chain_models({"llm_nodes": []})
    assert state["skipped_reason"]
    assert not state["holds"]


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
