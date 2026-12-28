"""Resident OCR worker lifecycle (player/ocr_engine.py hold API).

No paddle is imported and no real worker is spawned: the hold/unhold
refcounts, the residency gate, the ensure_warm gating, the protocol
dispatch, the worker-exit wake-up and the metrics parsing are covered with
the spawn/stop calls monkeypatched.
"""
import json
import os
import queue
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from player import ocr_engine as oe  # noqa: E402


@pytest.fixture(autouse=True)
def _reset_ocr_state():
    """No test may leak resident state (holds, worker, waiters) onward."""
    yield
    with oe._RESIDENT_LOCK:
        oe._RESIDENT_PROC = None
        oe._RESIDENT_HOLDS = 0
        oe._RESIDENT_STOPPING = False
        oe._RESIDENT_READY.clear()
    with oe._WAITER_LOCK:
        oe._WAITERS.clear()


@pytest.fixture
def _ocr_on(monkeypatch):
    """OCR available + the residency budget allows holding."""
    from AI import engine_residency as er
    monkeypatch.setattr(oe, "ocr_available", lambda: True)
    monkeypatch.setattr(er, "resident_allowed", lambda: True)


class _FakeRecorder:
    def __init__(self, sink):
        self._sink = sink

    def engine_code(self, name):
        return 4 if str(name).lower() == "ocr" else 0

    def record(self, kind, **fields):
        self._sink.append((kind, fields))


# ------------------------------------------------------------------- hold ---

def test_hold_refused_when_ocr_unavailable(monkeypatch):
    monkeypatch.setattr(oe, "ocr_available", lambda: False)
    assert oe.hold() is False
    assert oe.held() is False


def test_hold_refused_below_budget(monkeypatch):
    from AI import engine_residency as er
    monkeypatch.setattr(oe, "ocr_available", lambda: True)
    monkeypatch.setattr(er, "resident_allowed", lambda: False)
    assert oe.hold() is False
    assert oe.held() is False


def test_hold_unhold_refcounts_and_stops_on_last(monkeypatch, _ocr_on):
    stops = []
    monkeypatch.setattr(oe, "_stop_resident", lambda: stops.append("stop"))
    assert oe.hold() is True
    assert oe.hold() is True
    assert oe.held() is True
    oe.unhold()
    assert not stops           # one hold remains: the worker stays
    oe.unhold()
    assert stops == ["stop"]   # the last hold stops the resident worker
    oe.unhold()                # floor at zero, never raises
    assert stops == ["stop"]


def test_status_vocabulary(_ocr_on):
    assert oe.status() == "down"      # no worker yet
    assert oe.resident_pid() is None


# ------------------------------------------------------------ ensure_warm ---

def test_ensure_warm_requires_a_hold(_ocr_on, monkeypatch):
    spawned = []
    monkeypatch.setattr(oe, "_spawn_resident", lambda: spawned.append(1))
    assert oe.ensure_warm(timeout=0.1) is False
    assert not spawned               # no hold -> nothing is started


def test_ensure_warm_spawns_and_waits(_ocr_on, monkeypatch):
    oe.hold()

    def fake_spawn():
        oe._RESIDENT_READY.set()     # the worker's ready line, delivered
        return object()

    monkeypatch.setattr(oe, "_spawn_resident", fake_spawn)
    assert oe.ensure_warm(timeout=1.0) is True


def test_ensure_warm_reports_a_failed_spawn(_ocr_on, monkeypatch):
    oe.hold()
    monkeypatch.setattr(oe, "_spawn_resident", lambda: None)
    assert oe.ensure_warm(timeout=0.1) is False


# --------------------------------------------------------------- protocol ---

def test_protocol_dispatch_ready_and_response(monkeypatch):
    monkeypatch.setattr(oe, "_resident_metrics", lambda: None)
    oe._dispatch_protocol(json.dumps({"ready": True, "load_ms": 1234.5}))
    assert oe._RESIDENT_READY.is_set()
    assert oe._RESIDENT_LOAD_MS == 1234.5
    with oe._WAITER_LOCK:
        q = queue.Queue(maxsize=1)
        oe._WAITERS[7] = q
    oe._dispatch_protocol(json.dumps(
        {"id": 7, "ok": True, "ms": 42.0, "elements": [{"text": "hi"}]}))
    data = q.get_nowait()
    assert data["ok"] is True
    assert data["elements"][0]["text"] == "hi"
    # foreign noise (paddle logs on stdout) never reaches the handlers
    oe._dispatch_protocol("not json at all")    # must not raise


def test_protocol_ready_records_the_load(monkeypatch):
    recorded = []
    monkeypatch.setattr(oe, "_resident_metrics",
                        lambda: _FakeRecorder(recorded))
    oe._dispatch_protocol(json.dumps({"ready": True, "load_ms": 900.0}))
    assert ("engine_load",
            {"engine_code": 4, "ms": 900.0, "load_ms": 900.0}) in recorded


def test_protocol_response_records_forward(monkeypatch):
    recorded = []
    monkeypatch.setattr(oe, "_resident_metrics",
                        lambda: _FakeRecorder(recorded))
    oe._dispatch_protocol(json.dumps(
        {"id": 1, "ok": True, "ms": 88.0, "elements": []}))
    assert ("forward", {"engine_code": 4, "ms": 88.0}) in recorded
    # a failed response carries no inference ms: nothing is recorded
    recorded.clear()
    oe._dispatch_protocol(json.dumps({"id": 2, "ok": False, "error": "x"}))
    assert not recorded


def test_resident_request_language_mismatch_falls_back(_ocr_on, monkeypatch):
    class FakeStdin:
        def __init__(self):
            self.written = []

        def write(self, data):
            self.written.append(data)

        def flush(self):
            pass

    class FakeProc:
        pid = 4242

        def __init__(self):
            self.stdin = FakeStdin()

        def poll(self):
            return None

    proc = FakeProc()
    oe.hold()
    with oe._RESIDENT_LOCK:
        oe._RESIDENT_PROC = proc
        oe._RESIDENT_LANG = "en"
        oe._RESIDENT_READY.set()
    # a different language is NOT served by the resident worker: the caller
    # falls back to the one-shot subprocess (None = unavailable)
    assert oe._resident_request("/tmp/x.png", 0.6, "chinese") is None
    assert not proc.stdin.written
    # the resident language DOES go out as a protocol request
    monkeypatch.setattr(oe, "_RESIDENT_REQUEST_TIMEOUT", 0.2)
    assert oe._resident_request("/tmp/x.png", 0.6, "english") == []
    req = json.loads(proc.stdin.written[0])
    assert req["cmd"] == "ocr" and req["image"] == "/tmp/x.png"


def test_resident_request_without_a_hold_falls_back(_ocr_on):
    # burst policy: no resident worker, no hold -> None (one-shot fallback)
    assert oe._resident_request("/tmp/x.png", 0.6, "en") is None


def test_worker_exit_wakes_waiters_and_records_unload(monkeypatch):
    recorded = []
    monkeypatch.setattr(oe, "_resident_metrics",
                        lambda: _FakeRecorder(recorded))

    class FakeProc:
        def poll(self):
            return 139    # a native crash code

    proc = FakeProc()
    with oe._RESIDENT_LOCK:
        oe._RESIDENT_PROC = proc
    with oe._WAITER_LOCK:
        q = queue.Queue(maxsize=1)
        oe._WAITERS[3] = q
    oe._on_resident_exit(proc)
    data = q.get_nowait()
    assert data["ok"] is False
    assert "worker exited" in data["error"]
    assert [kind for kind, _ in recorded] == ["engine_unload"]
    with oe._RESIDENT_LOCK:
        assert oe._RESIDENT_PROC is None
    # a REPLACED worker's exit must not clear the new one
    class Other:
        def poll(self):
            return None
    new = Other()
    with oe._RESIDENT_LOCK:
        oe._RESIDENT_PROC = new
    oe._on_resident_exit(proc)
    with oe._RESIDENT_LOCK:
        assert oe._RESIDENT_PROC is new


# ---------------------------------------------------------------- metrics ---

def test_record_worker_metrics_parses_the_split(monkeypatch):
    recorded = []
    monkeypatch.setattr(oe, "_resident_metrics",
                        lambda: _FakeRecorder(recorded))
    oe._record_worker_metrics(
        b"paddle noise\n__OCR_METRICS__ load_ms=100.0 infer_ms=50.0\n")
    assert ("engine_load",
            {"engine_code": 4, "ms": 100.0, "load_ms": 100.0}) in recorded
    assert ("forward", {"engine_code": 4, "ms": 50.0}) in recorded
    # noise alone records nothing
    recorded.clear()
    oe._record_worker_metrics(b"just logs\n")
    assert not recorded


def test_resident_lang_normalizes_env(monkeypatch):
    monkeypatch.setenv("LOOPER_OCR_LANG", "chinese")
    assert oe._resident_lang() == "ch"
    monkeypatch.delenv("LOOPER_OCR_LANG", raising=False)
    assert oe._resident_lang() == "en"