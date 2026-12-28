"""Unit tests for the AI API gateway endpoints via FastAPI TestClient.

The gateway's outbound requests to Ollama are faked by patching the
module-level ``requests`` object; model directories are faked through
``AI.config_loader.get_models_dir``.
"""

import sys

import pytest

from AI import api as api_mod
from conftest import FakeResponse, FakeSession, build_fake_requests_module


def _has_testclient():
    try:
        from fastapi.testclient import TestClient  # noqa: F401
        return True
    except Exception:
        return False


pytestmark = pytest.mark.skipif(
    not _has_testclient(),
    reason="fastapi TestClient requires httpx",
)


@pytest.fixture(autouse=True)
def _reset_residency():
    """startup_event reads the real config and forces ``_FORCED_RESIDENT``;
    reset it after every test so the gateway policy never leaks into other
    test modules (they run in the same process)."""
    yield
    try:
        from AI.engine_residency import set_resident_mode
        set_resident_mode(None)
    except Exception:
        pass


@pytest.fixture(scope="module")
def client():
    from fastapi.testclient import TestClient

    with TestClient(api_mod.app) as c:
        yield c


def test_root_endpoint(client):
    resp = client.get("/")
    assert resp.status_code == 200
    body = resp.json()
    assert body["message"] == "Ollama API Gateway"
    assert body["server_info"]["host"] == "localhost"
    assert body["server_info"]["port"] == "8000"


def test_health_endpoint_ollama_down(client, monkeypatch):
    mod = build_fake_requests_module()

    def down(method, url, **kwargs):
        raise mod.exceptions.ConnectionError("connection refused")

    mod.get = lambda url, **kw: down("GET", url, **kw)  # requests.get(url, ...)
    monkeypatch.setitem(sys.modules, "requests", mod)
    monkeypatch.setattr(api_mod, "requests", mod)
    monkeypatch.setattr(api_mod, "get_ollama_base_url", lambda: "http://127.0.0.1:11434")
    monkeypatch.setattr(api_mod, "bootstrap_required_models", lambda: None)
    # The health endpoint raises HTTPException(503) when Ollama is unreachable
    resp = client.get("/health")
    assert resp.status_code == 503


def test_health_endpoint_ollama_up(client, monkeypatch):
    session = FakeSession({
        ("GET", "http://127.0.0.1:11434/api/tags"): FakeResponse(
            200, json_data={"models": [{"name": "llama3"}]}),
    })
    mod = build_fake_requests_module(session)
    monkeypatch.setitem(sys.modules, "requests", mod)
    monkeypatch.setattr(api_mod, "requests", mod)
    monkeypatch.setattr(api_mod, "get_ollama_base_url", lambda: "http://127.0.0.1:11434")
    resp = client.get("/health")
    body = resp.json()
    assert body["ollama_server"] == "running"
    assert body["status"] == "healthy"


def test_models_endpoint(client, monkeypatch):
    session = FakeSession({
        ("GET", "http://127.0.0.1:11434/api/tags"): FakeResponse(
            200, json_data={"models": [
                {"name": "llama3", "size": 100, "modified_at": "x",
                 "details": {"parameter_size": "8B", "quantization_level": "Q4"}},
                {"name": "phi3"},
            ]}),
    })
    mod = build_fake_requests_module(session)
    monkeypatch.setitem(sys.modules, "requests", mod)
    monkeypatch.setattr(api_mod, "requests", mod)
    monkeypatch.setattr(api_mod, "get_ollama_base_url", lambda: "http://127.0.0.1:11434")
    # The GGUF listing is covered separately; this test is the Ollama leg.
    monkeypatch.setattr(api_mod, "_gguf_model_files", lambda: [])
    resp = client.get("/models")
    assert resp.status_code == 200
    models = resp.json()
    assert isinstance(models, list)
    assert models[0]["name"] == "llama3"


def test_llamacpp_models_endpoint(client, monkeypatch, tmp_path):
    models_dir = tmp_path / "models"
    models_dir.mkdir()
    (models_dir / "SmolLM3-Q4_K_M.gguf").write_bytes(b"GGUF")
    (models_dir / "not-a-model.txt").write_text("x", encoding="utf-8")
    (models_dir / "mmproj.bin").write_bytes(b"x")

    import AI.config_loader as cl
    monkeypatch.setattr(cl, "get_models_dir", lambda: str(models_dir))
    resp = client.get("/llamacpp/models")
    assert resp.status_code == 200
    body = resp.json()
    names = [m["name"] for m in body["models"]] if isinstance(body, dict) else body
    assert any("SmolLM3-Q4_K_M" in n for n in names)
    assert not any("not-a-model" in n for n in names)


def test_chat_endpoint_requires_model(client, monkeypatch):
    session = FakeSession({
        ("GET", "http://127.0.0.1:11434/api/ps"): FakeResponse(200, json_data={"models": []}),
        ("POST", "http://127.0.0.1:11434/api/generate"): FakeResponse(
            200, json_data={"response": "answer", "done": True}),
    })
    mod = build_fake_requests_module(session)
    monkeypatch.setitem(sys.modules, "requests", mod)
    monkeypatch.setattr(api_mod, "requests", mod)
    monkeypatch.setattr(api_mod, "get_ollama_base_url", lambda: "http://127.0.0.1:11434")
    resp = client.post("/chat", json={"model": "llama3", "prompt": "hi"})
    assert resp.status_code == 200
    assert resp.json()["response"] == "answer"


def test_chat_endpoint_without_prompt_ok(client, monkeypatch):
    # prompt is Optional — the endpoint handles a missing prompt gracefully
    session = FakeSession({
        ("GET", "http://127.0.0.1:11434/api/ps"): FakeResponse(200, json_data={"models": []}),
        ("POST", "http://127.0.0.1:11434/api/generate"): FakeResponse(
            200, json_data={"response": "", "done": True}),
    })
    mod = build_fake_requests_module(session)
    monkeypatch.setitem(sys.modules, "requests", mod)
    monkeypatch.setattr(api_mod, "requests", mod)
    monkeypatch.setattr(api_mod, "get_ollama_base_url", lambda: "http://127.0.0.1:11434")
    resp = client.post("/chat", json={"model": "llama3"})
    assert resp.status_code == 200


def test_embeddings_endpoint(client, monkeypatch):
    session = FakeSession({
        ("GET", "http://127.0.0.1:11434/api/ps"): FakeResponse(200, json_data={"models": []}),
        ("POST", "http://127.0.0.1:11434/api/embed"): FakeResponse(
            200, json_data={"embeddings": [[0.1, 0.2], [0.3, 0.4]]},
            text='{"embeddings": [[0.1, 0.2], [0.3, 0.4]]}'),
    })
    mod = build_fake_requests_module(session)
    monkeypatch.setitem(sys.modules, "requests", mod)
    monkeypatch.setattr(api_mod, "requests", mod)
    monkeypatch.setattr(api_mod, "get_ollama_base_url", lambda: "http://127.0.0.1:11434")
    resp = client.post("/embeddings", json={"model": "nomic-embed-text", "inputs": ["a", "b"]})
    assert resp.status_code == 200
    body = resp.json()
    assert body["embeddings"] == [[0.1, 0.2], [0.3, 0.4]]


def test_cleanup_endpoint(client, monkeypatch):
    # The endpoint delegates to _cleanup_all_exact (process-level cleanup);
    # mock it so the test never touches real processes.
    calls = []

    def fake_cleanup(max_passes=3, wait_s=0.5):
        calls.append((max_passes, wait_s))
        return True

    monkeypatch.setattr(api_mod, "_cleanup_all_exact", fake_cleanup)
    resp = client.post("/cleanup", json={"all": True, "retries": 5, "wait": 0.1})
    assert resp.status_code == 200
    assert resp.json() == {"ok": True}
    assert calls == [(5, 0.1)]


def test_residency_endpoint_pushes_to_gateway_policy(client, monkeypatch):
    """The dialog pushes the toggle here; the gateway must honour it.

    Without this push the gateway subprocess keeps its own (empty)
    ``_FORCED_RESIDENT`` and falls back to the RAM budget gate, refusing
    generation holds even when the operator forced the resident set on.
    """
    import AI.config_loader as cl
    import AI.engine_residency as residency
    monkeypatch.setattr(residency, "_FORCED_RESIDENT", None)
    # Pin the consumption profile to the legacy gate: the real config.json on
    # a dev machine forces ``free``, which would short-circuit the keep=False
    # assertion below (free accepts holds regardless of the toggle).
    monkeypatch.setattr(residency, "_PROFILE_OVERRIDE", "mid")
    monkeypatch.setattr(cl, "get_consumption_profile", lambda: None)
    monkeypatch.setattr(cl, "get_keep_engines_loaded", lambda: None)

    resp = client.post("/llamacpp/residency", json={"keep": True})
    assert resp.status_code == 200
    assert resp.json() == {"forced": True, "allowed": True, "profile": "mid"}
    assert residency.resident_allowed() is True

    resp = client.post("/llamacpp/residency", json={"keep": False})
    assert resp.json() == {"forced": True, "allowed": False, "profile": "mid"}
    assert residency.resident_allowed() is False

    # null hands the decision back to the RAM budget gate
    resp = client.post("/llamacpp/residency", json={"keep": None})
    assert resp.json()["forced"] is False
    assert residency._FORCED_RESIDENT is None

    # a profile push reaches the gateway policy too
    resp = client.post("/llamacpp/residency", json={"profile": "low"})
    assert resp.json()["profile"] == "low"
    assert residency.consumption_profile() == "low"
    resp = client.post("/llamacpp/residency", json={"profile": "bogus"})
    assert resp.json()["profile"] == "mid"  # invalid clears, default decides


def test_gateway_startup_applies_config_toggle(monkeypatch):
    """startup_event must apply the toggle in the gateway process too."""
    import AI.config_loader as cl
    import AI.engine_residency as residency
    monkeypatch.setattr(residency, "_FORCED_RESIDENT", None)

    monkeypatch.setattr(cl, "get_keep_engines_loaded", lambda: True)
    api_mod._apply_residency_toggle_from_config()
    assert residency.resident_allowed() is True

    monkeypatch.setattr(cl, "get_keep_engines_loaded", lambda: False)
    api_mod._apply_residency_toggle_from_config()
    assert residency.resident_allowed() is False

    # Absent setting: the helper leaves the mode untouched (the RAM budget
    # gate stays in charge), exactly like main.py's startup block.
    monkeypatch.setattr(residency, "_FORCED_RESIDENT", None)
    monkeypatch.setattr(cl, "get_keep_engines_loaded", lambda: None)
    api_mod._apply_residency_toggle_from_config()
    assert residency.resident_forced() is False, "unset leaves the gate in charge"
