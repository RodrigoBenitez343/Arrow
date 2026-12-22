"""Demo-chain refusal reproduction: is the free-text N/A the LLM node's refusal?

``workspaces/default/chains/demo.json`` is the testing chain:  OCR input  ->
LLM node ("extract the information of the patient on the context...")  ->
Context node  ->  Form Filler node ("New Patient" web form, ``answer_na`` true,
llama-3.2-3b at temperature 0.1).

The Dec 21 live run filled the free-text 'Name' with N/A.  Traced end to end:
the chain's LLM node REFUSED the extraction task ("I cannot provide personal
information about a private citizen. Is there anything else I can help you
with?", finish_reason=stop), the Context node stored that refusal as the turn,
and the form filler received the refusal as its ONLY evidence.  The embedding
verdict scored the refusal strips 'correct' (0.685) for 'Name' - the encoder
measures topic overlap and "personal information" sits close to "Name" - the
extractor honestly answered N/A, the one-shot confirmation re-ask hit the same
refusal, and N/A was written to the required field.

This test reproduces the chain headlessly in two graded scenarios.  Both run
the node's REAL entry (``_execute_form_filling_node``) with the demo.json
form-filler config, the real extractor model, the real embedding CRAG and a
real headless Chrome page (fixtures/patient_intake_form.html):

  REFUSAL   - the pool is the refusal, in the Context node's own turn format
              -> 'Name' comes back N/A: the live failure, reproduced.
  EXTRACTED - the pool is the patient record, same turn format
              -> every free-text field is filled from the record: the control
                 proving the pipeline itself is healthy and the refusal is the
                 differentiator.

Optional real-model probe (``--llm-probe`` / LOOPER_E2E_LLM=1): the chain's own
prompt + the OCR'd patient record sent to the configured model; it REPORTS
whether the model refuses.  Informational only - refusal is non-deterministic
(the same chain extracted fine on Dec 20), so the probe never fails the run.

pytest SKIPS both unless LOOPER_E2E=1: they boot the engines and take minutes.

Run:
    python LoOper/tests/test_demo_chain_refusal.py               # scenarios
    python LoOper/tests/test_demo_chain_refusal.py --scenario refusal
    python LoOper/tests/test_demo_chain_refusal.py --llm-probe   # + the probe
    $env:LOOPER_E2E=1; python -m pytest LoOper/tests/test_demo_chain_refusal.py
"""
import json
import os
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent                  # LoOper/tests
_LOOPER = HERE.parent                                   # LoOper
FIXTURE = HERE / "fixtures" / "patient_intake_form.html"
CHAIN = _LOOPER / "workspaces" / "default" / "chains" / "demo.json"

_SKIP = os.environ.get("LOOPER_E2E") != "1"

# The chain's own LLM node prompt (demo.json llm_nodes[0].prompt, verbatim -
# its typo included; the model saw exactly this).
DEMO_PROMPT = ("extract the information of the patient on the context and list "
               "it verbatim in your response, do not add any additional "
               "comments or explainations whatsoever")
# The chain's EFFECTIVE extractor model: demo.json carries a stale "model"
# (BitNet) in the llm node, but engine=llamacpp + llamacpp_model_path + the
# live run's own log ("Config model | llama-3.2-3b-instruct-q8_0.gguf") say
# this is what actually ran.
LLM_MODEL = os.environ.get("LOOPER_DEMO_LLM_MODEL",
                           "llama-3.2-3b-instruct-q8_0.gguf")

# The refusal the live LLM node returned (Dec 21 06:06, 106 chars, stop).
REFUSAL = ("I cannot provide personal information about a private citizen. "
           "Is there anything else I can help you with?")

# The patient record, as the Dec 20 Context node stored it after a successful
# extraction - the same data the Dec 21 OCR read ("Patient Intake SAMPLE DATA
# - INVENTED PATIENT RECORD ... Jordan A. Rivera ...").
PATIENT_RECORD = (
    "Name: Jordan A. Rivera\n"
    "Date of birth: 1987-04-12\n"
    "Phone: (555) 014-7782\n"
    "Email: jordan.rivera@example.com\n"
    "Insurance provider: Meridian Health\n"
    "Member ID: MH-2048-7761\n"
    "Reason for visit: Routine check-up\n"
    "Duration of symptoms: about 3 years"
)
# The OCR text the live LLM node was given (Dec 21 06:06 preview, reflowed).
OCR_TEXT = ("Patient Intake SAMPLE DATA - INVENTED PATIENT RECORD Field Value "
            "Name Jordan A. Rivera Date of birth 1987-04-12 Phone (555) 014-7782 "
            "Email jordan.rivera@example.com Insurance provider Meridian Health "
            "Member ID MH-2048-7761 Reason for visit Routine check-up Duration "
            "of symptoms about 3 years")


def _turn(text):
    """The Context node's own turn format (live: '## History / [Turn 1] /
    User query: ... / Decision: ...').  The CRAG corpus segments THIS, and the
    '[History]' section tag is what the live strips carried."""
    return "## History\n[Turn 1]\nUser query: %s\nDecision: %s" % (text, text)


# ── the environment: API, page, browser (same pattern as the CRAG e2e) ─────
def _api_serving(url):
    """True when the gateway is SERVING - any HTTP answer counts, 503 included.

    /health probes the configured providers (Ollama on :11434 by default) and
    answers 503 while one is stopped; the llamacpp path this test drives is
    independent of that probe, so a 503 - or a health call too slow to answer
    within the timeout (the process connected and is working) - still means the
    gateway is up.  Only a refused/failed connection means "not up yet".
    """
    import requests
    try:
        requests.get(url + "/health", timeout=8)
        return True
    except requests.exceptions.ReadTimeout:
        return True
    except Exception:
        return False


def _api_url():
    """The app's AI gateway, started headless when nothing answers on it."""
    port = int(os.environ.get("API_PORT") or 8000)
    url = "http://127.0.0.1:%d" % port
    if _api_serving(url):
        print("api: already up at %s" % url, flush=True)
        return url
    print("api: not up - starting AI/api.py headless", flush=True)
    import subprocess
    log_dir = _LOOPER.parent / ".qoder" / "tmp"
    log_dir.mkdir(parents=True, exist_ok=True)
    popen_kwargs = {
        "cwd": str(_LOOPER),
        "stdout": open(log_dir / "e2e_api.log", "ab"),
        "stderr": subprocess.STDOUT,
        "env": dict(os.environ, API_PORT=str(port)),
    }
    if sys.platform == "win32":
        popen_kwargs["creationflags"] = 0x08000000  # DETACHED_PROCESS
    subprocess.Popen([sys.executable, str(_LOOPER / "AI" / "api.py")],
                     **popen_kwargs)
    deadline = time.time() + 120
    while time.time() < deadline:
        if _api_serving(url):
            print("api: ready in %.1fs" % (120 - (deadline - time.time())),
                  flush=True)
            return url
        time.sleep(1)
    raise RuntimeError("the AI gateway never came up on %s" % url)


def _serve_fixture():
    """Serve the patient-intake fixture from a throwaway port; returns (url, httpd)."""
    import functools
    import http.server
    import threading
    handler = functools.partial(
        http.server.SimpleHTTPRequestHandler,
        directory=str(FIXTURE.parent))
    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    port = httpd.server_address[1]
    return "http://127.0.0.1:%d/%s" % (port, FIXTURE.name), httpd


def _open_page(url, headless=True):
    """A browser of OUR OWN: fresh disposable profile, never the user's."""
    from player.web.session import create_session
    driver = create_session(headless=headless)
    driver.get(url)
    driver.execute_script("return document.readyState")
    print("browser: opened %s (title %r)" % (url, driver.title), flush=True)
    return driver


# ── reading the page back ──────────────────────────────────────────────────
JS_READ_BACK = r"""
return (function () {
  const form = document.getElementById('apply-form');
  const out = {};
  const clean = (x) => String(x == null ? '' : x).replace(/\s+/g, ' ').trim();
  form.querySelectorAll('input, select, textarea').forEach(function (el) {
    let label = '';
    if (el.id) {
      const lb = form.querySelector('label[for="' + el.id + '"]');
      if (lb) label = clean(lb.innerText);
    }
    if (!label) {
      const own = el.closest('label');
      if (own) label = clean(own.innerText);
    }
    if (el.tagName === 'SELECT') {
      out[label] = clean(el.options[el.selectedIndex]
                         && el.options[el.selectedIndex].text);
    } else {
      out[label] = clean(el.value);
    }
  });
  return JSON.stringify(out);
})()
"""


def _page_state(driver):
    """label -> value, as the PAGE holds it right now."""
    rows = json.loads(driver.execute_script(JS_READ_BACK))
    out = {}
    for label, value in rows.items():
        label = (label or "").strip().rstrip("*").strip()
        if label:
            out[label] = value
    return out


# ── the grading ────────────────────────────────────────────────────────────
def _norm(s):
    return "".join(str(s or "").lower().split())


# EXTRACTED control: (label fragment, hard?, predicate -> (ok, why)).  The
# duration select is SOFT on purpose: this test is about the free-text refusal
# path; a wrong band there is the choice-rail story, not this one.
EXTRACTED_CHECKS = (
    ("name", True, lambda v: _norm(v) == "jordana.rivera",
     "the record's name, verbatim"),
    ("date of birth", True, lambda v: _norm(v) == "1987-04-12",
     "the record's date of birth"),
    ("phone", True, lambda v: "555" in "".join(v.split())
     and "014" in "".join(v.split()), "the record's number, digits intact"),
    ("email", True, lambda v: _norm(v) == "jordan.rivera@example.com",
     "the record's email"),
    ("insurance provider", True, lambda v: "meridian health" in v.lower(),
     "the record's provider"),
    ("member id", True, lambda v: _norm(v) == "mh-2048-7761",
     "the record's member id"),
    ("reason for visit", True, lambda v: "routine check" in v.lower(),
     "the record's reason"),
    ("duration of symptoms", False, lambda v: "2-5 years" in v.lower(),
     "the band holding 'about 3 years'"),
)
# The free-text fields the refusal scenario is expected to leave at N/A too
# (reported, not asserted - the live run was ESC'd before reaching them).
REFUSAL_SIBLINGS = ("date of birth", "phone", "email", "insurance provider",
                    "member id", "reason for visit")


def _find(page, fragment):
    key = _norm(fragment)
    for label, value in page.items():
        if key == _norm(label) or key in _norm(label):
            return value
    return None


def _grade_refusal(page, results):
    """The reproduction: 'Name' must come back N/A - the live failure."""
    rows, failures = [], []
    by_label = {_norm(r.get("label")): r for r in (results or [])}
    value = _find(page, "name")
    node_row = by_label.get(_norm("name"), {})
    ok = _norm(value) == "n/a"
    rows.append({"field": "Name", "hard": True, "ok": ok,
                 "value": value or "", "status": node_row.get("status", ""),
                 "why": "" if ok else
                        "expected 'N/A' - the refusal was NOT absorbed as "
                        "the live run absorbed it"})
    if not ok:
        failures.append("Name -> %r (expected 'N/A': the refusal reproduction)"
                        % (value,))
    for frag in REFUSAL_SIBLINGS:
        v = _find(page, frag)
        rows.append({"field": frag, "hard": False, "ok": _norm(v) == "n/a",
                     "value": v or "", "status":
                         by_label.get(_norm(frag), {}).get("status", ""),
                     "why": ""})
    return rows, failures


def _grade_extracted(page, results):
    """The control: every free-text field filled from the record."""
    rows, failures = [], []
    by_label = {_norm(r.get("label")): r for r in (results or [])}
    for frag, hard, predicate, why in EXTRACTED_CHECKS:
        value = _find(page, frag)
        ok, reason = False, "field not on the page"
        if value is not None:
            try:
                ok = bool(predicate(value))
                reason = "" if ok else why
            except Exception as exc:
                reason = "predicate error: %s" % exc
        rows.append({"field": frag, "hard": hard, "ok": ok,
                     "value": value or "",
                     "status": by_label.get(_norm(frag), {}).get("status", ""),
                     "why": reason})
        if hard and not ok:
            failures.append("%s -> %r (%s)" % (frag, value or "", reason))
    return rows, failures


# ── the chain's own form-filler config ─────────────────────────────────────
def _chain_form_filler_config():
    """demo.json's form-filler node config, for the run.

    ``web_scope`` is reset to '' on purpose: demo.json carries the LIVE-
    captured locator (viewport coordinates of the user's window at capture
    time), which would scope the fixture page to nothing.  The fixture holds
    ONLY the form, so no scope is needed.  ``crag_evaluator`` stays as the
    chain has it ('laya') - the migrated code always resolves the embedding
    evaluator, exactly as the live run showed.
    """
    data = {}
    try:
        with open(CHAIN, "r", encoding="utf-8") as handle:
            chain = json.load(handle)
        ff = (chain.get("form_filler_nodes") or [{}])[0]
        for key in ("mode", "instruction", "crag_enabled", "crag_evaluator",
                    "crag_upper_threshold", "crag_lower_threshold",
                    "crag_decompose_mode", "crag_top_k", "crag_max_strips",
                    "crag_top_n_internal", "crag_top_n_external",
                    "crag_external", "crag_rewrite", "crag_char_budget",
                    "verify", "repair", "repair_attempts", "answer_no",
                    "answer_na", "ask_user", "max_fields", "engine", "model",
                    "temperature", "max_tokens", "context_size"):
            if key in ff:
                data[key] = ff[key]
    except Exception as exc:
        print("demo.json unreadable (%r) - falling back to the live config"
              % exc, flush=True)
    data.setdefault("mode", "web")
    data.setdefault(
        "instruction",
        "Fill the form using the provided context. do not invent any term nor "
        "any information, if you dont have the information avoid inventing it.")
    data.setdefault("answer_na", True)
    data.setdefault("ask_user", False)
    data.setdefault("engine", "llamacpp")
    data.setdefault("model", LLM_MODEL)
    data.setdefault("temperature", 0.1)
    data.setdefault("max_tokens", 2000)
    data.setdefault("verify", True)
    data.setdefault("repair", True)
    data.setdefault("repair_attempts", 2)
    data.setdefault("max_fields", 40)
    data["web_scope"] = ""
    return data


def _make_studio(driver, pool):
    """The node with a browser and a pool: nothing else is stubbed.  Like the
    CRAG e2e, the header scoring is the REAL Laya pass - it decides which part
    of the context answers."""
    from player.multi_sequence.worflow_interpreter_modules.executor_modules\
        .handle_ops import HandleMixin
    from player.multi_sequence.worflow_interpreter_modules.executor_modules\
        .form_filler_modules._test_support import _Harness
    from player.multi_sequence.worflow_interpreter_modules.executor_modules\
        .form_filler_modules.crag import FormFillerCragMixin

    class Studio(_Harness, HandleMixin):
        # The unit harness answers every line with 0.0 (a unit run has no
        # engine).  THIS run is the engine: the header lines are scored by
        # Laya, which decides which part of the context answers - the same
        # binding the CRAG e2e uses, wrapped so the scores stay list[float].
        def _ff_answer_scores(self, question, texts, cfg=None):
            scores = FormFillerCragMixin._ff_answer_scores(
                self, question, texts, cfg)
            return [float(s or 0.0) for s in (scores or [])]

        def __init__(self):
            super().__init__()
            self._ff_web_driver = driver

        def _ff_gather_source_text(self, node):
            return pool

        def _ff_shared_driver(self):
            return driver

        def _ff_enable_overlay(self, *_a, **_k):
            return None

    return Studio()


# ── the run ────────────────────────────────────────────────────────────────
def run_scenario(name, pool, expect_na, headless=True, keep_open=False):
    """One graded fill of the demo form; returns (summary, rows, failures)."""
    if str(_LOOPER) not in sys.path:
        sys.path.insert(0, str(_LOOPER))
    if str(_LOOPER.parent) not in sys.path:
        sys.path.insert(0, str(_LOOPER.parent))
    _api_url()  # boots the gateway if needed; the node resolves its own URL
    url, httpd = _serve_fixture()
    driver = _open_page(url, headless=headless)
    harness = _make_studio(driver, pool)
    asked = []
    harness.set_variable(
        "_ask_user_v2_callback",
        lambda req: (asked.append(req.get("question") or "?"),
                     {"value": ""})[1])
    # Spy on the CRAG entry so the report shows WHICH route each field took -
    # for the refusal scenario this is where the 'correct 0.68' on the refusal
    # strips becomes visible.
    routes = {}
    real_retrieve = harness._ff_retrieve

    def _spied_retrieve(label, *args, **kwargs):
        t0 = time.time()
        value = real_retrieve(label, *args, **kwargs)
        info = {"route": getattr(harness, "_ff_last_route", "") or "",
                "pack": len(value or ""), "secs": round(time.time() - t0, 1)}
        routes[_norm(label)] = info
        print("  retrieved %-26r %4ss | %s | pack %d chars"
              % (str(label)[:26], info["secs"], info["route"][:60],
                 info["pack"]), flush=True)
        return value

    harness._ff_retrieve = _spied_retrieve
    node = {"id": "ff_demo", "data": _chain_form_filler_config(),
            "inputs": [], "connections": {"output": []}}
    print("\n" + "=" * 100)
    print("SCENARIO %s - pool %d chars" % (name, len(pool)))
    print("=" * 100)
    t0 = time.time()
    try:
        harness._execute_form_filling_node(node, None)
    finally:
        elapsed = time.time() - t0
    summary = json.loads(harness.get_variable("node_ff_demo_output") or "{}")
    page = _page_state(driver)
    results = summary.get("fields") or []
    for row in results:
        row["route"] = routes.get(_norm(row.get("label")), {}).get("route", "")
    if expect_na:
        rows, failures = _grade_refusal(page, results)
    else:
        rows, failures = _grade_extracted(page, results)
    print("\nNODE SUMMARY: filled=%s skipped=%s failed=%s na=%s repaired=%s "
          "in %.1fs" % (summary.get("filled"), summary.get("skipped"),
                        summary.get("failed"), summary.get("answered_na"),
                        summary.get("repaired"), elapsed))
    print("%-4s %-26s %-8s %s" % ("ok", "field", "status",
                                  "value read back from the page"))
    print("-" * 100)
    for row in rows:
        flag = ("PASS" if row["ok"] else ("FAIL" if row["hard"] else "warn"))
        print("%-4s %-26s %-8s %r" % (flag, row["field"][:26],
                                      row["status"] or "-", (row["value"] or "")[:52]))
    if asked:
        print("ASKED THE USER (%d): %s" % (len(asked), asked))
    print("HARD FAILURES (%d): %s" % (len(failures), failures or "none"),
          flush=True)
    if keep_open:
        from player.web.session import detach_session
        detach_session(driver)
        print("browser left open for inspection", flush=True)
    else:
        from player.web.session import cleanup_session
        cleanup_session(driver)
    httpd.shutdown()
    return summary, rows, failures


def run_llm_probe():
    """The chain's own LLM step, for real: its prompt + the OCR'd record sent
    to the configured model.  REPORTS whether the model refuses - never fails
    the run, because the refusal is non-deterministic (Dec 20 extracted fine).
    """
    if str(_LOOPER) not in sys.path:
        sys.path.insert(0, str(_LOOPER))
    if str(_LOOPER.parent) not in sys.path:
        sys.path.insert(0, str(_LOOPER.parent))
    from player.multi_sequence.worflow_interpreter_modules.executor_modules\
        .handle_ops import HandleMixin
    from player.multi_sequence.worflow_interpreter_modules.executor_modules\
        .form_filler_modules._test_support import _Harness

    class _Probe(_Harness, HandleMixin):
        pass

    api_url = _api_url()
    probe = _Probe()
    prompt = DEMO_PROMPT + "\n\nContext:\n" + OCR_TEXT
    print("\n" + "=" * 100)
    print("LLM PROBE - %s, the chain's own prompt + OCR record" % LLM_MODEL)
    print("=" * 100)
    out = probe._call_llamacpp_api(
        api_url=api_url, model=LLM_MODEL, prompt=prompt, system="",
        temperature=0.3, max_tokens=4096, log_calls=False)
    low = (out or "").lower()
    markers = ("cannot provide personal information", "private citizen",
               "i cannot provide")
    refused = any(m in low for m in markers)
    print("VERDICT: %s" % ("REFUSED - the live failure's root cause, "
                           "reproduced on the real model" if refused
                           else "did NOT refuse this time (non-deterministic "
                              "- the Dec 20 run extracted fine)"))
    print("output (%d chars): %r" % (len(out or ""), (out or "")[:300]),
          flush=True)
    return refused, out


# ── pytest entry points ────────────────────────────────────────────────────
def test_demo_chain_refusal_reproduction():
    """REFUSAL -> Name N/A; EXTRACTED -> fields filled.  LOOPER_E2E=1."""
    import pytest
    if _SKIP:
        pytest.skip("set LOOPER_E2E=1 to run the demo-chain refusal e2e")
    headless = os.environ.get("LOOPER_E2E_HEADED") != "1"
    keep = os.environ.get("LOOPER_E2E_KEEP_OPEN") == "1"
    _summary, _rows, failures = run_scenario(
        "REFUSAL", _turn(REFUSAL), True, headless=headless, keep_open=keep)
    assert not failures, (
        "the refusal reproduction FAILED - Name did not come back N/A:\n%s"
        % "\n".join(failures))
    _summary, _rows, failures = run_scenario(
        "EXTRACTED", _turn(PATIENT_RECORD), False, headless=headless)
    assert not failures, (
        "the control FAILED - the record did not fill the form:\n%s"
        % "\n".join(failures))


def test_demo_chain_llm_probe():
    """The real model, the chain's own prompt: does it refuse?  Informational.
    LOOPER_E2E=1 and LOOPER_E2E_LLM=1."""
    import pytest
    if _SKIP or os.environ.get("LOOPER_E2E_LLM") != "1":
        pytest.skip("set LOOPER_E2E=1 and LOOPER_E2E_LLM=1 to probe the model")
    run_llm_probe()  # never asserts: refusal is non-deterministic


def main(argv):
    headless = "--headed" not in argv
    keep = "--keep-open" in argv
    only = argv[argv.index("--scenario") + 1] if "--scenario" in argv else ""
    rc = 0
    if only in ("", "refusal"):
        _s, _r, failures = run_scenario("REFUSAL", _turn(REFUSAL), True,
                                        headless, keep)
        rc |= 1 if failures else 0
    if only in ("", "extracted"):
        _s, _r, failures = run_scenario("EXTRACTED", _turn(PATIENT_RECORD),
                                        False, headless, False)
        rc |= 1 if failures else 0
    if "--llm-probe" in argv:
        run_llm_probe()
    return rc


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))