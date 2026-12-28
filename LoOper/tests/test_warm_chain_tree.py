"""Warm chain tree: steady-state benchmark reporting + chain-start warm overlap.

Covers the changes planned in ``agents/plans/2026-12-28-warm-chain-tree.md``:

* Phase A: op-sequence gaps are labelled as prefetch windows (deliberate
  sleeps, not slow nodes), the ladder work window defaults to steady state,
  and the report distinguishes the cold-start repeat from steady-state
  repeats (cards, level chips, timeline lanes, meta line);
* Phase B: the chain-start prefetch kick covers at least TWO ladder steps
  (mid's depth-1 head window must not warm nothing), and the free-profile
  engine pre-warm runs on a daemon thread so it overlaps the chain-start
  web browser warm instead of blocking chain start;
* Phase C: ``SequenceExecutor.prewarm_web_browser`` starts the chain's
  shared browser at chain start on a background thread, gated so isolated
  (disposable) runs and live/in-flight sessions never double-launch, and
  browser creation is serialized by a lock shared by the pre-warm thread
  and the first web node.

Run:  python -m pytest LoOper/tests/test_warm_chain_tree.py
"""

import inspect
import os
import sys
import threading
import types

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BENCH = os.path.join(ROOT, "benchmarks")
if BENCH not in sys.path:
    sys.path.insert(0, BENCH)

import bench_ops  # noqa: E402
import bench_toggle  # noqa: E402

import AI.chain_model_preload as preload_mod  # noqa: E402
import AI.chain_prefetch as prefetch_mod  # noqa: E402
import player.multi_sequence.sequence_executor as se_mod  # noqa: E402


# ------------------------------------------------------------- Phase A ---

def test_gap_seconds_follow_seq_work():
    """The ladder work window is what the gap nodes sleep (steady state)."""
    ops = bench_ops.build_sequence({"seq_work": 1.0, "ops": ["gen"]})
    gaps = [o for o in ops if o["op"] == "gap"]
    assert gaps, "expected gap nodes in the ladder"
    assert all(g["seconds"] == 1.0 for g in gaps)


def test_gap_events_labelled_prefetch_window():
    """Gap rows say what they ARE: a prefetch sleep window, not a slow node."""
    src = inspect.getsource(bench_ops.run_profile_sequence)
    assert "prefetch window (%s sleep %.1f s)" in src


def test_prewarm_wait_only_blocks_on_missing_engine():
    """An op blocks ONLY on an in-flight warm it does not already have."""
    src = inspect.getsource(bench_ops.run_profile_sequence)
    assert 'engine_name in state["warming"]' in src
    assert 'engine_name not in state["warm"]' in src


def test_benchmark_defaults_are_steady_state():
    """--seq-work defaults to the 1.0 s steady-state window; repeats = 2."""
    src = inspect.getsource(bench_toggle.main)
    assert '"--seq-work", type=float, default=1.0' in src
    assert '"--seq-repeats", type=int, default=2' in src


def _fake_seq(profile, repeat, repeats):
    return {
        "profile": profile, "repeat": repeat, "repeats": repeats,
        "wall": 12.3, "device": "GPU CUDA0 (999 layers)", "skips": [],
        "events": [
            {"op": "gap", "label": "sequence", "t0": 0.0, "t1": 1.0,
             "device": "",
             "detail": "prefetch window (sequence sleep 1.0 s)"},
            {"op": "gen", "label": "gen#1", "t0": 1.0, "t1": 3.0,
             "device": "GPU CUDA0 (999 layers)", "detail": "13 tok"},
        ],
        "ram_trace": [(0.0, 500.0), (1.0, 700.0)],
    }


def _fake_meta(**extra):
    meta = {"shapes": [], "profiles": ["low", "free"], "fields": 8,
            "repeats": 1, "gap": 0.5, "seq_work": 1.0, "seq_repeats": 2,
            "budget": 5120, "available": 15000, "timestamp": "test",
            "combinations": "0 shape(s) x 2 profile(s) x 1 repeat(s)"}
    meta.update(extra)
    return meta


def test_report_separates_cold_start_from_steady_state():
    sequences = [_fake_seq("low", 1, 2), _fake_seq("low", 2, 2),
                 _fake_seq("free", 1, 2), _fake_seq("free", 2, 2)]
    page = bench_toggle.build_matrix_html({}, _fake_meta(), sequences)
    # meta line carries the new knobs
    assert "seq work 1.0 s" in page
    assert "seq repeats 2" in page
    # per-repeat cards: cold start vs steady state
    assert "repeat 1/2 (cold start)" in page
    assert "repeat 2/2 (steady state)" in page
    # timeline lanes are per repeat
    assert "low #1 (cold)" in page
    assert "free #2 (steady)" in page
    # the honest gap labelling reaches the page
    assert "prefetch window (sequence sleep 1.0 s)" in page


def test_levels_chip_reports_steady_run():
    fake_pass = {
        "shape": "mixed", "profile": "low",
        "rows": [{"field": 1, "embed_ms": 100.0, "laya_ms": 100.0,
                  "total_ms": 200.0, "loads": 1, "cum_load_ms": 100.0,
                  "engine_mb": 500.0, "free_mb": 14000.0}],
        "loads": 1, "load_ms": 100.0, "held": [],
        "resources": {"measured": False},
    }
    matrix = {"mixed": {"low": [dict(fake_pass, profile="low")],
                        "free": [dict(fake_pass, profile="free")]}}
    seqs = [_fake_seq("low", 1, 2), _fake_seq("low", 2, 2)]
    levels = bench_toggle._levels_section(["mixed"], ["low"], matrix, seqs)
    assert "steady, repeat 2/2" in levels
    # a single run IS the cold start and is labelled as such
    levels1 = bench_toggle._levels_section(
        ["mixed"], ["low"], {"mixed": {"low": [dict(fake_pass)]}},
        [_fake_seq("low", 1, 1)])
    assert "cold start" in levels1


# ------------------------------------------------------------- Phase B ---

def test_mid_head_kick_covers_two_steps(monkeypatch):
    """mid (depth 1) kicks a 2-step head window; high (depth 3) unchanged."""
    graph = {"a": {"type": "sequence"}, "b": {"type": "sequence"},
             "c": {"type": "llm"}}
    captured = {}

    def fake_jobs(state, positions, workflow_graph):
        captured["positions"] = list(positions)
        return []  # no jobs -> no worker threads spawned

    monkeypatch.setattr(prefetch_mod, "_window_jobs", fake_jobs)

    def state(depth):
        return {"profile": "mid", "depth": depth,
                "ladder": ["a", "b", "c"],
                "index": {"a": 0, "b": 1, "c": 2}, "lock": None,
                "exec_index": -1, "gen_held": False, "gen_model": "",
                "embed_held": False, "laya_held": False, "ocr_held": False,
                "gen_running": False, "embed_running": False,
                "laya_running": False, "ocr_running": False}

    prefetch_mod._spawn_prefetch(state(1), None, graph)
    assert captured["positions"] == [0, 1]
    prefetch_mod._spawn_prefetch(state(3), None, graph)
    assert captured["positions"] == [0, 1, 2]


def test_preload_engine_prewarm_runs_async():
    """Holds stay synchronous; the slow engine starts go to a daemon thread
    so they overlap the chain-start browser warm instead of chain start."""
    src = inspect.getsource(preload_mod.preload_chain_models)
    assert "def _spawn_engine_prewarm()" in src
    assert "daemon=True" in src
    # def + the two exit-path call sites (no-models path and the full path)
    assert src.count("_spawn_engine_prewarm()") == 3
    # the OCR block holds WITHOUT an inline ensure_warm ...
    ocr_block = src.split('if needs["ocr"]:')[1].split("# Embedding + Laya")[0]
    assert "holding OCR engine" in ocr_block
    assert "ensure_warm" not in ocr_block
    # ... the pre-warm moved into the held-engine pre-warm body
    body = src.split("def _prewarm_held_engines")[1]
    assert 'if "ocr" in state["holds"]' in body
    assert "ensure_warm()" in body


# ------------------------------------------------------------- Phase C ---

def _stub_web_engine(monkeypatch):
    """Keep the pre-warm worker off the real player.web import stack."""
    web_pkg = types.ModuleType("player.web")
    web_pkg.__path__ = []  # type: ignore[attr-defined]
    engine = types.ModuleType("player.web.engine")
    engine.replay_config_from_item = lambda item: {"headless": False}
    monkeypatch.setitem(sys.modules, "player.web", web_pkg)
    monkeypatch.setitem(sys.modules, "player.web.engine", engine)


class _FakeDriver:
    def execute_script(self, _script):
        return 1


def test_driver_wrapper_serializes_creation(monkeypatch):
    """_get_or_create_web_driver runs the factory under the shared lock."""
    ex = se_mod.SequenceExecutor()
    holder = []

    def fake_locked(config):
        # The wrapper must HOLD the lock while the factory runs: a nested
        # non-blocking acquire can only fail.
        holder.append(not ex._web_driver_lock.acquire(blocking=False))
        return "SENTINEL"

    monkeypatch.setattr(ex, "_get_or_create_web_driver_locked", fake_locked)
    assert ex._get_or_create_web_driver({"headless": False}) == "SENTINEL"
    assert holder == [True], "factory ran without holding the driver lock"


def test_driver_wrapper_survives_init_less_instances(monkeypatch):
    """Instances built via __new__ (test doubles) get a lazy lock instead of
    crashing the wrapper with an attribute miss."""
    ex = se_mod.SequenceExecutor.__new__(se_mod.SequenceExecutor)
    monkeypatch.setattr(ex, "_get_or_create_web_driver_locked",
                        lambda config: "OK")
    assert ex._get_or_create_web_driver({"headless": False}) == "OK"


def test_prewarm_web_browser_gating(monkeypatch):
    """Isolated runs never pre-warm; live/in-flight sessions are no-ops;
    a normal run launches the browser on a background thread exactly once."""
    _stub_web_engine(monkeypatch)
    calls = []
    done = threading.Event()

    def fake_locked(config):
        calls.append(config)
        done.set()
        return _FakeDriver()

    ex = se_mod.SequenceExecutor()
    monkeypatch.setattr(ex, "_get_or_create_web_driver_locked", fake_locked)

    # isolated (disposable) run: never pre-warm, never inherit a session
    ex.web_isolated = True
    ex.prewarm_web_browser([{"name": "a"}])
    done.clear()
    assert not done.wait(0.5)
    assert calls == []

    # live driver: no-op
    ex.web_isolated = False
    ex._web_session_driver = _FakeDriver()
    ex.prewarm_web_browser([{"name": "a"}])
    assert not done.wait(0.2)
    assert calls == []
    ex._web_session_driver = None

    # in-flight pre-warm: a second kick is a no-op
    ex._web_prewarm_inflight = True
    ex.prewarm_web_browser([{"name": "a"}])
    assert not done.wait(0.2)
    assert calls == []
    ex._web_prewarm_inflight = False

    # normal run: the background thread creates the browser exactly once
    ex.prewarm_web_browser([{"name": "a"}, {"name": "b"}])
    assert done.wait(5.0), "pre-warm thread never created the browser"
    assert len(calls) == 1
    # the flag is cleared once the launch finishes
    for _ in range(50):
        if not ex._web_prewarm_inflight:
            break
        threading.Event().wait(0.05)
    assert not ex._web_prewarm_inflight


def test_player_kicks_browser_prewarm_at_chain_start():
    """Top-level runs with web_sequence nodes kick the pre-warm; isolated
    runs and the preload gate stay intact."""
    import player.multi_sequence_player as msp
    src = inspect.getsource(msp)
    assert "prewarm_web_browser(" in src
    assert "self.web_sequences" in src
    assert "web_isolated" in src