"""Unit tests for AI/recursive_vision_reasoner.py (RecursiveVisionReasoner).

Split out of test_vision_and_overwatch.py when the legacy AI/OverWatch
package was removed; the OverWatchAPIClient tests went with it.
"""

from AI.recursive_vision_reasoner import RecursiveVisionReasoner


# ---------------------------------------------------------------------------
# RecursiveVisionReasoner
# ---------------------------------------------------------------------------


def make_reasoner(**overrides):
    cfg = {
        "ollama_client": object(),
        "max_cycles": 3,
        "vision_model": "minicpm-v:latest",
        "temperature": 0.3,
        "confidence_threshold": 0.85,
    }
    cfg.update(overrides)
    return RecursiveVisionReasoner(**cfg)


def test_reasoner_init_defaults():
    r = make_reasoner()
    assert r.max_cycles == 3
    assert r.confidence_threshold == 0.85
    assert r.vision_model == "minicpm-v:latest"
    assert r.reasoning_model == r.vision_model  # defaults to vision model


def test_reasoner_max_cycles_clamped():
    assert make_reasoner(max_cycles=99).max_cycles == 5
    assert make_reasoner(max_cycles=0).max_cycles == 1


def test_reasoner_custom_reasoning_model():
    r = make_reasoner(reasoning_model="smollm3")
    assert r.reasoning_model == "smollm3"


def test_reset_clears_state():
    r = make_reasoner()
    r._reasoning_history = [{"x": 1}]
    r.reset()
    assert r._reasoning_history == []


def test_format_vision_context_dict():
    r = make_reasoner()
    text = r._format_vision_context({"labels": ["cat", "dog"], "count": 2})
    assert "cat" in text and "dog" in text


def test_format_vision_context_json_string():
    r = make_reasoner()
    text = r._format_vision_context('{"labels": ["a"]}')
    assert '"labels"' in text


def test_format_vision_context_plain_string():
    r = make_reasoner()
    assert r._format_vision_context("plain vision data") == "plain vision data"


def test_format_vision_context_none():
    r = make_reasoner()
    assert r._format_vision_context(None) == "No vision context available"


def test_synthesize_results_uses_call_llm_dict(monkeypatch):
    r = make_reasoner()
    monkeypatch.setattr(r, "_call_llm", lambda *a, **k: {
        "final_plan": ["step 1"], "summary": "plan", "confidence": 0.9})
    result = r._synthesize_results("describe scene", "context text")
    assert result["summary"] == "plan"
    assert result["final_plan"] == ["step 1"]
    assert result["cycles_used"] == 0


def test_synthesize_results_parse_error_fallback(monkeypatch):
    r = make_reasoner()
    r._reasoning_history = [
        {"task_breakdown": ["b1", "b2"], "confidence": 0.7},
    ]
    monkeypatch.setattr(r, "_call_llm", lambda *a, **k: {"parse_error": True})
    result = r._synthesize_results("task", "ctx")
    assert result["final_plan"] == ["b1", "b2"]
    assert result["summary"] == "Synthesized from recursive reasoning"


def test_quick_vision_reason_module_function(monkeypatch):
    from AI import recursive_vision_reasoner as rvr

    class FakeReasoner:
        def __init__(self, **kwargs):
            self.kwargs = kwargs

        def reason(self, task, vision_context, images):
            return {"final_plan": ["done"], "summary": "ok"}

    monkeypatch.setattr(rvr, "RecursiveVisionReasoner", FakeReasoner)
    result = rvr.quick_vision_reason(object(), "what is here", {"labels": ["a"]})
    assert result["summary"] == "ok"