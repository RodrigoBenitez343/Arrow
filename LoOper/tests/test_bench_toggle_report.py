"""The toggle-comparison page must render from synthetic passes, and survive
empty ones.

``LoOper/benchmarks/bench_toggle.py`` is what turns the ON/OFF measurement
into something a human can look at, so its HTML builder is tested like the
metrics report: balanced SVG, both policies labelled, the speedup ratio and
the load counts reaching the page, and no engine imports at module level
(the AI modules are only touched inside ``run_pass``).
"""

import os
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BENCH = os.path.join(ROOT, "benchmarks")
if BENCH not in sys.path:
    sys.path.insert(0, BENCH)

import bench_toggle  # noqa: E402


def _pass(n, total, loads=1, load_ms=0.0, held=("laya", "embed")):
    rows = [{"field": i,
             "embed_ms": round(total * 0.4, 1),
             "laya_ms": round(total * 0.6, 1),
             "total_ms": total,
             "loads": min(i, loads),
             "cum_load_ms": load_ms if i == 1 else 0.0}
            for i in range(1, n + 1)]
    return (rows, loads, load_ms, list(held))


META = {"fields": 4, "repeats": 1, "budget": 5120, "available": 9000.0,
        "timestamp": "2026-12-25 12:00:00"}


def test_page_renders_with_synthetic_passes():
    page = bench_toggle.build_html([_pass(4, 100.0)], [_pass(4, 400.0, 4, 1200.0)], META)
    assert page.startswith("<!DOCTYPE html>")
    assert page.count("<svg") == page.count("</svg>")
    assert "toggle ON" in page and "toggle OFF" in page
    # the headline numbers: 400/100 mean ratio, loads paid, cold-load time
    assert "4.0x" in page
    assert "toggle ON faster" in page
    assert "1,200.0 ms" in page or "1200.0" in page
    assert "nan" not in page.lower()


def test_off_winning_is_labelled_honestly():
    page = bench_toggle.build_html([_pass(4, 500.0)], [_pass(4, 100.0)], META)
    assert "toggle OFF faster" in page
    assert "5.0x" in page


def test_empty_passes_still_make_a_page():
    page = bench_toggle.build_html([], [], META)
    assert page.startswith("<!DOCTYPE html>")
    assert page.count("<svg") == page.count("</svg>")
    assert "inconclusive" in page


def test_module_level_imports_do_not_need_the_engines():
    # bench_toggle is imported above without AI.* being importable in a bare
    # test env; the engine imports live inside run_pass/_embed_once only.
    source = open(os.path.join(BENCH, "bench_toggle.py"), encoding="utf-8").read()
    head = source.split("def _embed_once")[0]
    assert "import AI." not in head
    assert "from AI" not in head