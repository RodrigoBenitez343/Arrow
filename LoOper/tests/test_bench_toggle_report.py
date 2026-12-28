"""The consumption-profile matrix page must render from synthetic passes,
and survive an empty matrix.

``LoOper/benchmarks/bench_toggle.py`` turns the profile x shape measurement
into something a human can look at, so its HTML builder is tested like the
metrics report: balanced SVG, every profile and shape labelled, the speedup
vs low, the load counts AND the resource-cost numbers reaching the page, and
no engine imports at module level (the AI/psutil modules are only touched
inside the pass runner).
"""

import os
import sys
from collections import OrderedDict

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BENCH = os.path.join(ROOT, "benchmarks")
if BENCH not in sys.path:
    sys.path.insert(0, BENCH)

import bench_toggle  # noqa: E402


def _resources(cpu_s=0.0, peak=0.0, mean=0.0, free_min=0.0, sys_cpu=0.0,
               n=4, measured=True):
    return {"cpu_s": cpu_s, "sys_cpu_mean": sys_cpu, "peak_mb": peak,
            "mean_mb": mean, "free_min_mb": free_min,
            "samples": [{"t": i * 0.5, "laya_mb": peak * 0.4,
                         "llama_mb": peak * 0.6, "total_mb": peak,
                         "free_mb": free_min, "sys_cpu": sys_cpu}
                        for i in range(n)],
            "measured": measured}


def _pass(profile, shape, n=4, total=100.0, loads=1, load_ms=0.0,
          held=(), wall=10.0, **res_kw):
    res = res_kw.pop("resources", None) or _resources(**res_kw)
    rows = [{"field": i,
             "embed_ms": round(total * 0.4, 1),
             "laya_ms": round(total * 0.6, 1),
             "total_ms": total,
             "loads": min(i, loads),
             "cum_load_ms": load_ms if i == 1 else 0.0,
             "laya_mb": res["peak_mb"] * 0.4,
             "llama_mb": res["peak_mb"] * 0.6,
             "engine_mb": res["peak_mb"],
             "free_mb": res["free_min_mb"]}
            for i in range(1, n + 1)]
    return {"shape": shape, "profile": profile, "repeat": 1,
            "rows": rows, "loads": loads, "load_ms": load_ms,
            "held": list(held), "wall": wall, "resources": res}


def _matrix():
    """low = 400 ms/field (8 cold loads), mid = 100 ms (1 cold load)."""
    return OrderedDict([
        ("mixed", OrderedDict([
            ("low", [_pass("low", "mixed", total=400.0, loads=8,
                           load_ms=800.0, peak=50.0, mean=10.0, cpu_s=1.0,
                           free_min=9000.0)]),
            ("mid", [_pass("mid", "mixed", total=100.0, loads=1,
                           load_ms=100.0, peak=900.0, mean=880.0, cpu_s=2.5,
                           sys_cpu=1.2, free_min=8000.0,
                           held=("embed", "laya"))]),
            ("high", [_pass("high", "mixed", total=100.0, loads=1,
                            load_ms=100.0, peak=900.0, mean=880.0,
                            held=("embed", "laya"))]),
            ("free", [_pass("free", "mixed", total=90.0, loads=1,
                            load_ms=100.0, peak=950.0, mean=940.0,
                            held=("laya", "embed"))]),
        ])),
        ("ai-heavy", OrderedDict([
            ("low", [_pass("low", "ai-heavy", total=400.0, loads=8,
                           load_ms=800.0)]),
            ("mid", [_pass("mid", "ai-heavy", total=110.0, loads=1)]),
        ])),
    ])


META = {"combinations": "2 shape(s) x 4 profile(s) x 1 repeat(s)",
        "fields": 4, "repeats": 1, "gap": 0.5, "budget": 5120,
        "available": 9000.0, "timestamp": "2026-12-25 12:00:00",
        "shapes": ["mixed", "ai-heavy"],
        "profiles": ["low", "mid", "high", "free"]}


def test_page_renders_with_synthetic_matrix():
    page = bench_toggle.build_matrix_html(_matrix(), META)
    assert page.startswith("<!DOCTYPE html>")
    assert page.count("<svg") == page.count("</svg>")
    for token in ("low", "mid", "high", "free", "mixed", "ai-heavy"):
        assert token in page
    # the headline numbers: 400/100 mean ratio for mid vs the low baseline
    assert "4.0x faster than low" in page
    assert "nan" not in page.lower()


def test_resource_drawbacks_reach_the_page():
    page = bench_toggle.build_matrix_html(_matrix(), META)
    assert "resource cost (the drawback)" in page
    assert "peak engine MB" in page
    assert "engine CPU s" in page
    # mid held 900 MB peak vs low 50, and its CPU seconds show up
    assert "900.0" in page
    assert "2.5" in page


def test_speedup_against_low_is_honest_when_slower():
    matrix = _matrix()
    # make "mid" slower than low in the mixed shape
    matrix["mixed"]["mid"] = [_pass("mid", "mixed", total=500.0)]
    page = bench_toggle.build_matrix_html(matrix, META)
    assert "SLOWER than low" in page


def test_empty_matrix_is_still_a_page():
    page = bench_toggle.build_matrix_html({}, META)
    assert page.startswith("<!DOCTYPE html>")
    assert page.count("<svg") == page.count("</svg>")
    assert "nothing was run" in page


def test_unmeasured_resources_say_so_instead_of_zero_guesses():
    matrix = OrderedDict([("mixed", OrderedDict([
        ("low", [_pass("low", "mixed",
                       resources=_resources(measured=False))]),
        ("mid", [_pass("mid", "mixed",
                       resources=_resources(measured=False))]),
    ]))])
    page = bench_toggle.build_matrix_html(matrix, META)
    assert "psutil is unavailable" in page


def _sequence(profile="mid"):
    return {"profile": profile, "wall": 42.0,
            "events": [
                {"op": "gap", "label": "gap", "t0": 0.0, "t1": 2.0,
                 "device": "", "detail": "non-AI window 2.0 s"},
                {"op": "gen", "label": "gen#1", "t0": 2.0, "t1": 9.5,
                 "device": "GPU CUDA0 (28 layers)",
                 "detail": "load 3000 ms | 96 tok in 7500 ms = 12.80 tok/s"
                           " | VRAM 3800 MB | CPU 12.50 s"},
                {"op": "skip", "label": "crag", "t0": 9.5, "t1": 9.5,
                 "device": "",
                 "detail": "embedding server/GGUF unavailable",
                 "skipped": True}],
            "ram_trace": [(i * 0.5, 600.0) for i in range(20)],
            "warm_end": ["embed"],
            "device": "GPU CUDA0 (28 layers)",
            "skips": ["embedding server/GGUF unavailable"]}


def test_sequences_and_timeline_reach_the_page():
    page = bench_toggle.build_matrix_html(_matrix(), META,
                                          sequences=[_sequence()])
    assert "Operation sequences" in page
    assert "Combined timeline" in page
    # the hard generation metrics and the device label survive to the page
    assert "12.80 tok/s" in page
    assert "GPU CUDA0 (28 layers)" in page
    # the per-profile wall time is on the card header
    assert "wall 42.0 s" in page
    assert page.count("<svg") == page.count("</svg>")
    assert "nan" not in page.lower()


def test_sequences_only_page_is_still_valid():
    page = bench_toggle.build_matrix_html({}, META, sequences=[_sequence()])
    assert page.startswith("<!DOCTYPE html>")
    assert "Operation sequences" in page
    assert "nothing was run" not in page


def test_module_level_imports_do_not_need_the_engines():
    # bench_toggle is imported above without AI.* being importable in a bare
    # test env; the engine imports live inside the pass runner / samplers.
    source = open(os.path.join(BENCH, "bench_toggle.py"),
                  encoding="utf-8").read()
    head = source.split("def _embed_once")[0]
    assert "import AI." not in head
    assert "from AI" not in head
    assert "import psutil" not in head


def test_levels_section_explains_and_verdicts_every_level():
    page = bench_toggle.build_matrix_html(_matrix(), META)
    assert "The four levels" in page
    # plain-words explanation per level (all four are tested by default)
    assert "Pure burst" in page             # low
    assert "Lookahead 1" in page            # mid
    assert "Lookahead 3" in page            # high
    assert "No consumption limit" in page   # free
    # honest per-level verdicts built from the measured numbers
    assert "expect ~1 cold load per field" in page    # low
    assert "expect everything warm from t=0" in page  # free


def test_raw_data_is_collapsed_not_a_wall_of_text():
    page = bench_toggle.build_matrix_html(_matrix(), META)
    assert "<details>" in page
    assert "raw table" in page
    # the old wide summary table is gone: holds now live in chips
    assert "<th>holds taken</th>" not in page


def test_charts_are_fluid_for_any_resolution():
    page = bench_toggle.build_matrix_html(_matrix(), META,
                                          sequences=[_sequence()])
    # every chart scales with the window (viewBox + width:100%) instead of
    # sitting at fixed px and colliding at other resolutions
    assert 'width="100%"' in page
    assert 'style="max-width:' in page
    assert page.count("<svg") == page.count("</svg>")


def test_sequences_show_op_bars_and_collapsed_metrics():
    page = bench_toggle.build_matrix_html(_matrix(), META,
                                          sequences=[_sequence()])
    assert "Operation sequences" in page
    assert "hard metrics per op" in page
    # the op-duration bar chart is an SVG inside the sequence card
    assert page.count("<svg") >= 2