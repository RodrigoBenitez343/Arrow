"""Regression test: CRAG on a Context-node pool with no `## Documents` header.
"""
import sys
from pathlib import Path

import pytest

_LOOPER = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_LOOPER))

from player.multi_sequence.worflow_interpreter_modules.executor_modules.form_filler_modules._test_support import _Harness
from player.multi_sequence.worflow_interpreter_modules.executor_modules.form_filler_modules.crag import _ff_crag_probes, _ff_question_head, _ff_identity_rows

POOL = (
    "[llm/0x19748cee060] Name: Jordan A. Rivera\n"
    "Date of birth: 1987-04-12\n"
    "Phone: (555) 014-7782\n"
    "Email: jordan.rivera@example.com\n"
    "Insurance provider: Meridian Health (sample)\n"
    "Member ID: MH-2048-7761\n"
    "Reason for visit: Routine check-up\n"
    "Duration of symptoms: about 3 years\n"
    "\n"
    "[llm/0x19748cee060] Name: Jordan A. Rivera\n"
    "Date of birth: 1987-04-12\n"
    "Phone: (555) 014-7782\n"
    "Email: jordan.rivera@example.com\n"
    "Insurance provider: Meridian Health (sample)\n"
    "Member ID: MH-2048-7761\n"
    "Reason for visit: Routine check-up\n"
    "Duration of symptoms: about 3 years"
)

CFG = {
    "crag_enabled": True,
    "crag_top_k": 6,
    "crag_evaluator": "embed",
    "engine": "llamacpp",
    "model": "llama-3.2-3b-instruct-q8_0.gguf",
}


def _corpus(h, pool):
    return h._ff_crag_corpus(CFG, pool, None)


def test_unmarked_pool_yields_nonempty_candidates():
    h = _Harness()
    entries = _corpus(h, POOL)
    assert len(entries) > 0
    probes = _ff_crag_probes(_ff_question_head("Name"), {"label": "Name"})
    candidates = h._ff_crag_candidates(probes, entries, CFG, field={"label": "Name"})
    assert len(candidates) > 0, "expected candidates for 'Name', got 0"
    texts = [c["text"] for c in candidates]
    assert any("Jordan A. Rivera" in t for t in texts), texts


def test_unmarked_pool_head_is_set():
    h = _Harness()
    entries = _corpus(h, POOL)
    heads = [e for e in entries if e.get("head")]
    assert heads, "no identity rows for a pool with no section headings"


def test_identity_rows_present_when_headless():
    h = _Harness()
    entries = _corpus(h, POOL)
    rows = _ff_identity_rows(entries)
    assert len(rows) > 0


def test_single_section_fallback_keeps_head_rows():
    h = _Harness()
    entries = _corpus(h, POOL)
    probes = _ff_crag_probes(_ff_question_head("Phone"), {"label": "Phone"})
    candidates = h._ff_crag_candidates(probes, entries, CFG, field={"label": "Phone"})
    assert len(candidates) > 0
    texts = [c["text"] for c in candidates]
    assert any("Phone:" in t for t in texts), texts
