"""The op-sequence benchmark helpers: the multi-model ladder, lookahead
planning per depth, the residency policy mapping, model engines, hard device
metrics, prerequisite probes and the combined timeline chart.

No engine, GGUF, gateway or nvidia-smi is touched: every external call site
is monkeypatched.  bench_ops must import cleanly in a bare test env (all AI
imports are function-local), which is itself pinned here.
"""
import os
import re
import sys
import threading
import time

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BENCH = os.path.join(ROOT, "benchmarks")
if BENCH not in sys.path:
    sys.path.insert(0, BENCH)

import bench_ops  # noqa: E402


# ------------------------------------------------------------- sequences ---

def test_build_sequence_order_and_reps():
    cfg = {"ops": ("gen", "vlm", "crag", "comorag", "longdoc"),
           "gen_reps": 3, "vlm_reps": 2, "seq_work": 3.0}
    ops = bench_ops.build_sequence(cfg)
    # the realistic multi-model ladder: non-AI nodes in runs, consecutive
    # AI nodes on DIFFERENT models (gen#2 -> vlm#1) - the mid/high split
    assert [o["op"] for o in ops] == [
        "gap", "gap", "gen", "gen", "vlm", "gap", "crag", "gap", "gen",
        "gap", "comorag", "gap", "vlm", "longdoc"]
    assert [o["label"] for o in ops if o["op"] == "gap"] == [
        "sequence", "sequence", "web_sequence", "code", "context", "sequence"]
    assert [o["label"] for o in ops if o["op"] == "gen"] == [
        "gen#1", "gen#2", "gen#3"]
    assert [o["label"] for o in ops if o["op"] == "vlm"] == ["vlm#1", "vlm#2"]
    assert all(o["seconds"] == 3.0 for o in ops if o["op"] == "gap")


def test_build_sequence_respects_subsets_and_reps():
    # gen only, 2 reps: every non-AI node whose next AI op was dropped goes too
    cfg = {"ops": ("gen",), "gen_reps": 2, "seq_work": 1.0}
    assert [(o["op"], o.get("label")) for o in bench_ops.build_sequence(cfg)] == [
        ("gap", "sequence"), ("gap", "sequence"), ("gen", "gen#1"),
        ("gen", "gen#2")]
    assert bench_ops.build_sequence({"ops": ()}) == []
    # ops=None means "everything", one text rep: gen#2/#3 drop, the windows
    # that only served them drop too; webseq survives because crag survives
    ops = bench_ops.build_sequence({"gen_reps": 1})
    assert [o["op"] for o in ops] == [
        "gap", "gap", "gen", "vlm", "gap", "crag", "gap", "comorag", "gap",
        "vlm", "longdoc"]
    assert [o["label"] for o in ops if o["op"] == "gap"] == [
        "sequence", "sequence", "web_sequence", "context", "sequence"]


def test_op_engine_map_covers_every_op():
    for op in ("gen", "vlm", "crag", "comorag", "longdoc", "gap"):
        assert op in bench_ops.OP_ENGINES
        assert op in bench_ops.OP_COLORS
    # the two generation models are SEPARATE engines: that is what makes
    # multi-model residency measurable
    assert bench_ops.OP_ENGINES["gen"] == ("text",)
    assert bench_ops.OP_ENGINES["vlm"] == ("vlm",)
    assert bench_ops.OP_ENGINES["crag"] == ("embed",)
    assert bench_ops.OP_ENGINES["gap"] == ()


def test_lookahead_plan_per_depth():
    # the full ladder: seq, seq, gen#1, gen#2, vlm#1, webseq, crag, code,
    #                gen#3, context, comorag, seq, vlm#2, longdoc
    ops = bench_ops.build_sequence({"gen_reps": 3, "vlm_reps": 2,
                                    "seq_work": 1.0})
    assert bench_ops.lookahead_plan(ops, 0, 0) == set()      # low
    # mid (1) at seq1: the window is seq2 - no engines
    assert bench_ops.lookahead_plan(ops, 0, 1) == set()
    # high (3) at seq1: seq2 + gen#1 + gen#2 -> text, ONE NODE EARLIER than mid
    assert bench_ops.lookahead_plan(ops, 0, 3) == {"text"}
    # mid (1) at seq2: gen#1 -> text
    assert bench_ops.lookahead_plan(ops, 1, 1) == {"text"}
    # mid (1) at gen#1: the window is gen#2, the SAME engine -> nothing to warm
    assert bench_ops.lookahead_plan(ops, 2, 1) == set()
    # high (3) at gen#1: gen#2 + vlm#1 + webseq -> vlm is already warming
    assert bench_ops.lookahead_plan(ops, 2, 3) == {"vlm"}
    # mid (1) at gen#2: vlm#1 -> the B pre-warm starts here, one short op late
    assert bench_ops.lookahead_plan(ops, 3, 1) == {"vlm"}


def test_residency_policy_per_profile():
    # low forces burst, free forces the resident set, mid/high leave the RAM
    # budget gate to decide (what _release_sibling_bursts inspects)
    assert bench_ops.residency_policy("low") == (False, 0)
    assert bench_ops.residency_policy("free") == (True, 0)
    assert bench_ops.residency_policy("mid") == (None, 1)
    assert bench_ops.residency_policy("high") == (None, 3)


# ------------------------------------------------------- model engines ----

def test_model_engines_lifecycle_and_ports(monkeypatch):
    import AI.llama_cpp_engine as lce

    class FakeEngine:
        def __init__(self, config):
            self.config = config
            self.is_running = False
            self._eff_gpu = 7
            self.context_size = 2048
            self.server_process = None

        def start_server(self, blocking=False):
            self.is_running = True
            return True

        def stop_server(self, quick=False):
            self.is_running = False

        def _find_server_executable(self):
            return ""

    created = []

    def factory(config):
        eng = FakeEngine(config)
        created.append(eng)
        return eng

    monkeypatch.setattr(lce, "LlamaCppEngine", factory)
    cfg = {"text_model": "t.gguf", "vlm_model": "v.gguf",
           "vlm_mmproj": "m.gguf", "gen_port": 8097}
    engines = bench_ops.ModelEngines(cfg)
    state = {"t_start": time.perf_counter(), "events": [],
             "lock": threading.Lock(), "warm": set(), "warming": set()}

    eng, load = engines.ensure("text", state)
    assert eng is not None
    assert created[-1].config["server_port"] == 8097
    # a second ensure on a running engine starts NOTHING (load 0)
    _eng2, load2 = engines.ensure("text", state)
    assert load2 == 0.0 and len(created) == 1
    # the vision model gets its OWN engine on its OWN port, with the mmproj
    veng, _vload = engines.ensure("vlm", state)
    assert veng is not None and len(created) == 2
    assert created[-1].config["server_port"] == 8098
    assert created[-1].config["mmproj_path"] == "m.gguf"
    # device facts land per engine (exe "" -> CPU label, no probe runs)
    assert engines.device["text"]["label"].startswith("CPU")

    engines.stop_all()
    assert not engines.is_running("text") and not engines.is_running("vlm")

    # a missing model file fails closed with a reason, never an exception
    engines2 = bench_ops.ModelEngines({"gen_port": 8097})
    eng3, _ = engines2.ensure("text", state)
    assert eng3 is None
    assert "no model file" in engines2.failed["text"]


def test_prewarm_worker_text_marks_warm_only_on_success():
    class FakeEngines:
        def __init__(self, ok):
            self.ok = ok

        def ensure(self, key, state):
            return (object(), 100.0) if self.ok else (None, 100.0)

    event = {"op": "prewarm", "label": "pw:text", "t0": 0.0, "t1": 0.0,
             "device": "", "detail": ""}
    state = {"t_start": time.perf_counter(), "events": [],
             "lock": threading.Lock(), "warm": set(), "warming": set(),
             "engines": FakeEngines(True)}
    bench_ops._prewarm_worker(state, {}, "text", lambda _m: None, event)
    assert "text" in state["warm"] and "ok in 100 ms" in event["detail"]

    state = {"t_start": time.perf_counter(), "events": [],
             "lock": threading.Lock(), "warm": set(), "warming": set(),
             "engines": FakeEngines(False)}
    bench_ops._prewarm_worker(state, {}, "text", lambda _m: None, event)
    assert "text" not in state["warm"] and "FAILED" in event["detail"]


# ------------------------------------------------------- pre-warm contract ---

def _prewarm_state():
    return {"t_start": time.perf_counter(), "events": [],
            "lock": threading.Lock(), "warm": set(),
            "warming": set(), "engines": None}


def test_prewarm_worker_embed_marks_warm_only_on_success(monkeypatch):
    import AI.embedding_server as es
    event = {"op": "prewarm", "label": "pw:embed", "t0": 0.0, "t1": 0.0,
             "device": "", "detail": ""}

    monkeypatch.setattr(es, "get_embed_client", lambda: object())
    state = _prewarm_state()
    bench_ops._prewarm_worker(state, {}, "embed", lambda _m: None, event)
    assert "embed" in state["warm"]
    assert "ok" in event["detail"] and event["t1"] >= event["t0"]

    # a None return (GGUF missing / server refused) must NOT mark warm
    monkeypatch.setattr(es, "get_embed_client", lambda: None)
    state = _prewarm_state()
    bench_ops._prewarm_worker(state, {}, "embed", lambda _m: None, event)
    assert "embed" not in state["warm"]
    assert "FAILED" in event["detail"]

    # an exception must NOT mark warm either
    def boom():
        raise RuntimeError("port busy")

    monkeypatch.setattr(es, "get_embed_client", boom)
    state = _prewarm_state()
    bench_ops._prewarm_worker(state, {}, "embed", lambda _m: None, event)
    assert "embed" not in state["warm"] and "FAILED" in event["detail"]


def test_embed_fn_retries_once_after_a_sibling_kill(monkeypatch):
    import AI.embedding_server as es
    calls = []

    def fake(texts):
        calls.append(list(texts))
        return None if len(calls) == 1 else [[0.1, 0.2]]

    monkeypatch.setattr(es, "embed_texts", fake)
    assert bench_ops._embed_fn(["a"]) == [[0.1, 0.2]]
    assert len(calls) == 2

    # a persistent failure still degrades to [] (the op reports it)
    calls.clear()

    def fake_persistent(texts):
        calls.append(list(texts))
        return None

    monkeypatch.setattr(es, "embed_texts", fake_persistent)
    assert bench_ops._embed_fn(["a"]) == []
    assert len(calls) == 2


# ------------------------------------------------------- hard device facts ---

def test_nvidia_vram_rows_parses_csv(monkeypatch):
    class _Out:
        stdout = "NVIDIA GeForce RTX 4060, 4096, 12288\n"

    def fake_run(cmd, **kwargs):
        assert cmd[0] == "nvidia-smi"
        return _Out()

    monkeypatch.setattr(bench_ops.subprocess, "run", fake_run)
    rows = bench_ops.nvidia_vram_rows()
    assert rows == [{"name": "NVIDIA GeForce RTX 4060",
                     "used_mb": 4096.0, "free_mb": 12288.0}]


def test_vram_by_pid_parses_compute_apps(monkeypatch):
    class _Out:
        stdout = "1234, 4096\n5678, 1024\nnot-a-row\n"

    monkeypatch.setattr(bench_ops.subprocess, "run", lambda cmd, **k: _Out())
    rows = bench_ops.vram_by_pid()
    assert rows == [{"pid": 1234, "used_mb": 4096.0},
                    {"pid": 5678, "used_mb": 1024.0}]


def test_nvidia_is_silent_without_nvidia(monkeypatch):
    def boom(*a, **k):
        raise OSError("nvidia-smi not found")

    monkeypatch.setattr(bench_ops.subprocess, "run", boom)
    assert bench_ops.nvidia_vram_rows() == []
    assert bench_ops.vram_by_pid() == []


def test_device_report_gpu_and_cpu(monkeypatch):
    import AI.gpu_probe as gp
    monkeypatch.setattr(gp, "plan", lambda model, exe: (28, "CUDA0"))
    monkeypatch.setattr(gp, "pick", lambda exe: {"name": "CUDA0",
                                                 "backend": "CUDA"})
    report = bench_ops.device_report("m.gguf", "llama-server.exe")
    assert report["device"] == "GPU"
    assert report["label"] == "GPU CUDA0 (28 layers)"
    assert report["layers"] == 28

    monkeypatch.setattr(gp, "plan", lambda model, exe: (0, ""))
    monkeypatch.setattr(gp, "pick", lambda exe: None)
    report = bench_ops.device_report("m.gguf", "llama-server.exe")
    assert report["device"] == "CPU"
    assert report["label"] == "CPU (0 layers)"


def test_find_text_model_prefers_llama3b(tmp_path, monkeypatch):
    from AI import config_loader
    (tmp_path / "llama-3.2-3b-instruct-q8_0.gguf").write_bytes(b"x")
    (tmp_path / "mmproj-llama.gguf").write_bytes(b"x")
    monkeypatch.setattr(config_loader, "get_models_dir", lambda: str(tmp_path))
    found = bench_ops.find_text_model("")
    assert found is not None and found.endswith("llama-3.2-3b-instruct-q8_0.gguf")
    assert bench_ops.find_text_model("missing.gguf") is None
    explicit = tmp_path / "llama-3.2-3b-instruct-q8_0.gguf"
    assert bench_ops.find_text_model(str(explicit)) == str(explicit)


def test_find_vlm_model_with_mmproj_sibling(tmp_path, monkeypatch):
    from AI import config_loader
    vlm_dir = tmp_path / "LFM2.5-VL-450M-GGUF"
    vlm_dir.mkdir()
    model = vlm_dir / "LFM2.5-VL-450M-Q8_0.gguf"
    mmproj = vlm_dir / "mmproj-LFM2.5-VL-450m-Q8_0.gguf"
    model.write_bytes(b"x")
    mmproj.write_bytes(b"x")
    monkeypatch.setattr(config_loader, "get_models_dir", lambda: str(tmp_path))
    found, mm = bench_ops.find_vlm_model("")
    assert found == str(model)
    assert mm == str(mmproj)
    # an explicit name wins, and a missing one fails closed
    assert bench_ops.find_vlm_model(str(model))[0] == str(model)
    assert bench_ops.find_vlm_model("nope.gguf") == (None, "")


def test_embed_available_probes_the_server(monkeypatch):
    import AI.embedding_server as es
    monkeypatch.setattr(es, "embed_texts", lambda texts: [[0.1, 0.2]])
    assert bench_ops.embed_available() is True
    monkeypatch.setattr(es, "embed_texts", lambda texts: None)
    assert bench_ops.embed_available() is False


def test_run_profile_sequence_without_ops():
    result = bench_ops.run_profile_sequence(
        "mid", {"ops": ()}, log=lambda _m: None)
    assert result["events"] == []
    assert result["skips"] == ["no ops selected"]


# ------------------------------------------------------- combined timeline ---

def _lane(name="mid"):
    events = [
        {"op": "gap", "label": "sequence", "t0": 0.0, "t1": 2.0, "device": "",
         "detail": "non-AI node 2.0 s"},
        {"op": "gen", "label": "gen#1", "t0": 2.0, "t1": 8.5,
         "device": "GPU CUDA0 (28 layers)",
         "detail": "load 3000 ms | 96 tok in 5500 ms = 17.45 tok/s"},
        {"op": "vlm", "label": "vlm#1", "t0": 8.5, "t1": 11.0,
         "device": "GPU CUDA0 (28 layers)",
         "detail": "pre-warm wait 1200 ms | 48 tok"},
        {"op": "crag", "label": "crag", "t0": 11.0, "t1": 12.0,
         "device": "embed server", "detail": "12 forwards | verdict=correct"},
    ]
    ram = [(i * 0.5, 500.0 + (i % 3) * 100.0) for i in range(25)]
    return {"name": name, "events": events, "ram_trace": ram}


def test_timeline_chart_geometry_and_labels():
    chart = bench_ops.timeline_chart([_lane("low"), _lane("mid")])
    assert chart.startswith("<svg") and chart.endswith("</svg>")
    width, height = (int(v) for v in
                     re.search(r'viewBox="0 0 (\d+) (\d+)"', chart).groups())
    for rect in re.findall(r"<rect [^>]*>", chart):
        x = float(re.search(r'x="([\d.]+)"', rect).group(1))
        w = float(re.search(r'width="([\d.]+)"', rect).group(1))
        assert 0 <= x and x + w <= width + 0.5, rect
    for polyline in re.findall(r'points="([^"]+)"', chart):
        for point in polyline.split():
            x, y = (float(v) for v in point.split(","))
            assert 0 <= x <= width and 0 <= y <= height, point
    # the hard metrics and the device reach the tooltips
    assert "17.45 tok/s" in chart
    assert "pre-warm wait 1200 ms" in chart
    assert "GPU CUDA0 (28 layers)" in chart
    for op in ("gap", "gen", "vlm", "crag"):
        assert ">%s</text>" % op in chart   # legend chips
    assert "low" in chart and "mid" in chart  # lane labels


def test_timeline_chart_empty_is_a_message():
    assert bench_ops.timeline_chart([]) == '<p class="empty">no timeline samples</p>'
    assert "no timeline samples" in bench_ops.timeline_chart(
        [{"name": "low", "events": [], "ram_trace": []}])


def test_timeline_short_ops_stay_visible():
    # the regression this chart must never repeat: a 126 ms CRAG op on a
    # 12 s lane was a sub-pixel segment - invisible, as if it never ran.
    lanes = [{"name": "mid", "events": [
        {"op": "crag", "label": "crag", "t0": 0.0, "t1": 0.001,
         "device": "", "detail": "6 forwards"},
        {"op": "gen", "label": "gen#1", "t0": 0.001, "t1": 12.0,
         "device": "", "detail": "96 tok"}],
        "ram_trace": []}]
    chart = bench_ops.timeline_chart(lanes)
    widths = [float(w) for w in re.findall(
        r'<rect x="[\d.]+" y="\d+" width="([\d.]+)" height="24"', chart)]
    assert len(widths) == 2
    assert min(widths) >= 4.0


def test_timeline_prewarm_segments_are_translucent():
    lanes = [{"name": "high", "events": [
        {"op": "prewarm", "label": "pw:text", "t0": 0.0, "t1": 8.0,
         "device": "", "detail": "text pre-warm ok in 8000 ms"},
        {"op": "gen", "label": "gen#1", "t0": 6.0, "t1": 7.0,
         "device": "", "detail": "13 tok"}],
        "ram_trace": []}]
    chart = bench_ops.timeline_chart(lanes)
    assert 'opacity="0.55"' in chart
    assert "text pre-warm ok in 8000 ms" in chart


def test_module_level_imports_do_not_need_the_engines():
    source = open(os.path.join(BENCH, "bench_ops.py"), encoding="utf-8").read()
    assert "import AI." not in source.split("def nvidia_vram_rows")[0]
    # every AI.* import lives inside a function body
    for line in source.splitlines():
        stripped = line.strip()
        if stripped.startswith(("import AI", "from AI")):
            assert line.startswith("    "), line