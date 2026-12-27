"""Speed of the resident-engine toggle: keep loaded vs burst, as one HTML page.

    .venv\\Scripts\\python.exe LoOper\\benchmarks\\bench_toggle.py --fields 8
    .venv\\Scripts\\python.exe LoOper\\benchmarks\\bench_toggle.py --fields 8 --repeats 2 --open

The AI Settings ``keep_engines_loaded`` toggle decides between two policies for
the burst engines (Laya + the llama.cpp embedding server):

  toggle ON   hold both engines for the whole pass (what the form node does
              when the machine can afford it - one cold load per pass)
  toggle OFF  force-stop both engines before every field (the burst policy:
              every field pays a cold load)

This script runs the same field cycle (embed + Laya score, exactly the two
engines the toggle controls) under both policies and writes
``LoOper/benchmarks/toggle_report.html``: per-field latency curves for both
policies on one axis, mean-cost bars, engine-load counts and the speedup ratio.
Charts are inline SVG built by ``report.py`` helpers - no network, no scripts.

Fairness: passes alternate order across repeats (ON-first, then OFF-first) so
machine warm-up never always favours the same policy; ``--repeats`` aggregates
the samples.  The first field of each pass still pays its cold load - that IS
the measurement, and the curve shows it.

Prerequisites: same as ``bench_residency.py`` (Laya GGUF, embedding GGUF).
"""

import argparse
import html
import os
import sys
import time
import webbrowser

import bench_common as bc

bc.bootstrap()

import report as rep  # noqa: E402  (SVG chart helpers + page CSS)

DEFAULT_OUT = bc.LOOPER / "benchmarks" / "toggle_report.html"

SAMPLES = [
    "Rodrigo Benitez, DevOps engineer, Buenos Aires Argentina",
    "benitezrodrigo169@gmail.com",
    "Professional Experience: Synopsys Inc. February 2025 to today",
]


def _embed_once() -> float:
    from player.multi_sequence.worflow_interpreter_modules.executor_modules \
        .form_filler_modules.common import _FFEmbedClient
    client = _FFEmbedClient("llamacpp", "")
    started = time.perf_counter()
    vectors = client.embeddings("", list(SAMPLES))
    elapsed = (time.perf_counter() - started) * 1000.0
    if not vectors:
        bc.require(False, "the local embedding server returned no vectors - "
                          "check LLAMA_CPP.embedding_model_path")
    return elapsed


def _score_once() -> float:
    import AI.laya_client as laya_client
    if laya_client.status() != "ready" and not laya_client.ensure_running():
        return 0.0
    started = time.perf_counter()
    laya_client.noul(SAMPLES[0], "This passage contains the answer to: full name")
    return (time.perf_counter() - started) * 1000.0


def run_pass(mode: bool, fields: int):
    """One pass of ``fields`` cycles under the toggle state *mode*.

    Returns ``(rows, loads, load_ms, held)`` where each row is
    ``{field, embed_ms, laya_ms, total_ms, loads, cum_load_ms}``.
    """
    import AI.embedding_server as embedding_server
    import AI.engine_residency as residency
    import AI.laya_client as laya_client
    from AI import engine_metrics as metrics

    # The toggle itself: True forces the resident set, False forces burst.
    residency.set_resident_mode(mode)

    held = []
    if mode:
        if laya_client.hold():
            held.append("laya")
        if embedding_server.hold():
            held.append("embed")

    def force_burst():
        laya_client.release(wait=1.0, force=True)
        embedding_server.release(wait=1.0, force=True)

    metrics.reset()
    rows = []
    for index in range(1, max(1, fields) + 1):
        if not mode:
            force_burst()          # the burst policy: cold before every field
        embed_ms = round(_embed_once(), 1)
        laya_ms = round(_score_once(), 1)
        rows.append({
            "field": index,
            "embed_ms": embed_ms,
            "laya_ms": laya_ms,
            "total_ms": round(embed_ms + laya_ms, 1),
            "loads": metrics.count("engine_load"),
            "cum_load_ms": round(sum(metrics.series("engine_load")), 1),
        })
        print("  field %2d: embed %7.1f ms | laya %7.1f ms | loads so far %d"
              % (index, embed_ms, laya_ms, metrics.count("engine_load")))

    for name in held:
        (laya_client if name == "laya" else embedding_server).unhold()

    return (rows,
            metrics.count("engine_load"),
            round(sum(metrics.series("engine_load")), 1),
            held)


# ------------------------------------------------------------- aggregation ---

def _totals(passes):
    """All per-field totals of a policy's repeats, in run order."""
    return [row["total_ms"] for rep_rows, _l, _m, _h in passes
            for row in rep_rows]


def _means(passes):
    values = [row["total_ms"] for rep_rows, _l, _m, _h in passes
              for row in rep_rows]
    return bc.mean(values)


def _loads(passes):
    return sum(load for _r, load, _m, _h in passes)


def _load_ms(passes):
    return round(sum(ms for _r, _l, ms, _h in passes), 1)


def _speedup(on_mean, off_mean):
    """``(label, text)`` - who is faster and by how much."""
    if on_mean <= 0 or off_mean <= 0:
        return ("inconclusive", "a pass measured 0 ms - nothing to compare")
    if off_mean >= on_mean:
        return ("toggle ON faster", "toggle ON is %.1fx faster than toggle OFF"
                % (off_mean / on_mean))
    return ("toggle OFF faster", "toggle OFF is %.1fx faster than toggle ON"
            % (on_mean / off_mean))


# --------------------------------------------------------------- page ----

def _table(rows_on, rows_off):
    headers = ("pass", "repeat", "field", "embed ms", "laya ms",
               "total ms", "loads so far", "cum load ms")
    body = []
    for label, passes in (("ON", rows_on), ("OFF", rows_off)):
        for repeat, (rep_rows, _load, _ms, _held) in enumerate(passes, 1):
            for row in rep_rows:
                body.append([label, repeat, row["field"], row["embed_ms"],
                             row["laya_ms"], row["total_ms"], row["loads"],
                             row["cum_load_ms"]])
    return ("<h2>Per-field samples</h2><div class=\"card\"><table><tr>%s</tr>%s"
            "</table></div>"
            % ("".join("<th>%s</th>" % h for h in headers),
               "".join("<tr>%s</tr>"
                       % "".join("<td>%s</td>" % c for c in row)
                       for row in body)))


def build_html(passes_on, passes_off, meta):
    """The whole toggle-comparison page as a string (testable without engines).

    *passes_on* / *passes_off* are lists of ``(rows, loads, load_ms, held)``
    tuples, one per repeat, exactly what :func:`run_pass` returns.
    """
    on_mean, off_mean = _means(passes_on), _means(passes_off)
    who, speedup_text = _speedup(on_mean, off_mean)

    summary = [
        '<h2>Summary</h2>',
        '<div class="card">',
        rep.h_bars([("toggle ON  mean field ms", on_mean),
                    ("toggle OFF mean field ms", off_mean)], unit="ms"),
        '<p><strong>%s</strong> - %s.</p>' % (html.escape(who),
                                              html.escape(speedup_text)),
        '<table><tr><th></th><th>toggle ON</th><th>toggle OFF</th></tr>'
        '<tr><td>engine loads paid</td><td>%d</td><td>%d</td></tr>'
        '<tr><td>cold-load time paid</td><td>%s ms</td><td>%s ms</td></tr>'
        '<tr><td>passes</td><td>%d</td><td>%d</td></tr></table>'
        % (_loads(passes_on), _loads(passes_off),
           _fmt_ms(_load_ms(passes_on)), _fmt_ms(_load_ms(passes_off)),
           len(passes_on), len(passes_off)),
        '</div>',
    ]

    def curve(title, on_series, off_series, unit):
        return ('<h2>%s</h2><div class="card">%s</div>'
                % (html.escape(title),
                   rep.line_chart(on_series, names=off_series, unit=unit,
                                  legend=("toggle ON", "toggle OFF"))))

    charts = [
        curve("Field cost — toggle ON vs OFF",
              _totals(passes_on), _totals(passes_off), "ms per field"),
        curve("Embed cost per field",
              [r["embed_ms"] for p, _l, _m, _h in passes_on for r in p],
              [r["embed_ms"] for p, _l, _m, _h in passes_off for r in p],
              "ms"),
        curve("Laya cost per field",
              [r["laya_ms"] for p, _l, _m, _h in passes_on for r in p],
              [r["laya_ms"] for p, _l, _m, _h in passes_off for r in p],
              "ms"),
    ]

    return """<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Resident-engine toggle speed test</title>
<style>%s</style></head><body>
<h1>Resident-engine toggle speed test</h1>
<p class="meta">%s fields per pass | %d repeat(s) | budget %s MB |
available %s MB | %s</p>
%s
%s
%s
<footer>Rebuild with
<code>.venv\\Scripts\\python.exe LoOper\\benchmarks\\bench_toggle.py</code>.
Charts are inline SVG: no network, no scripts.</footer>
</body></html>
""" % (rep.CSS, meta.get("fields", "?"), meta.get("repeats", "?"),
       html.escape(str(meta.get("budget", "?"))),
       html.escape(str(meta.get("available", "?"))),
       html.escape(str(meta.get("timestamp", ""))),
       "".join(summary), "".join(charts),
       _table(passes_on, passes_off))


def _fmt_ms(value):
    return "%.1f" % float(value or 0.0)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--fields", type=int, default=8,
                        help="field cycles per pass (default 8)")
    parser.add_argument("--repeats", type=int, default=1,
                        help="how many ON/OFF pass pairs to run (default 1; "
                             "the order alternates per repeat)")
    parser.add_argument("--out", default=str(DEFAULT_OUT),
                        help="output HTML (default: LoOper/benchmarks/"
                             "toggle_report.html)")
    parser.add_argument("--open", action="store_true",
                        help="open the page in the default browser")
    args = parser.parse_args()

    import AI.engine_residency as residency
    print("residency budget: %s MB free required, available %.0f MB"
          % (residency.budget_mb(), residency.available_mb()))

    passes_on, passes_off = [], []
    for repeat in range(1, max(1, args.repeats) + 1):
        order = (True, False) if repeat % 2 else (False, True)
        for mode in order:
            label = "toggle ON (resident)" if mode else "toggle OFF (burst)"
            print("\n=== pass %d/%d: %s ===" % (repeat, args.repeats, label))
            started = time.perf_counter()
            result = run_pass(mode, args.fields)
            wall = time.perf_counter() - started
            (passes_on if mode else passes_off).append(result)
            _rows, loads, load_ms, held = result
            print("%s: wall %.1f s | loads %d (%.1f ms) | held: %s"
                  % (label, wall, loads, load_ms,
                     ", ".join(held) or "(none - budget refused)"))

    meta = {
        "fields": args.fields,
        "repeats": args.repeats,
        "budget": residency.budget_mb(),
        "available": residency.available_mb(),
        "timestamp": time.strftime("%Y-%m-%d %H:%M:%S"),
    }
    page = build_html(passes_on, passes_off, meta)

    on_mean, off_mean = _means(passes_on), _means(passes_off)
    who, speedup_text = _speedup(on_mean, off_mean)
    print("\nmean field ms: ON %.1f | OFF %.1f -> %s (%s)"
          % (on_mean, off_mean, who, speedup_text))
    print("engine loads paid: ON %d | OFF %d"
          % (_loads(passes_on), _loads(passes_off)))
    print("cold-load time paid: ON %.1f ms | OFF %.1f ms"
          % (_load_ms(passes_on), _load_ms(passes_off)))

    out = os.path.abspath(args.out)
    os.makedirs(os.path.dirname(out), exist_ok=True)
    with open(out, "w", encoding="utf-8") as fh:
        fh.write(page)
    print("wrote %s (%.1f KB)" % (out, len(page) / 1024.0))
    if args.open:
        webbrowser.open("file:///" + out.replace("\\", "/"))
    return 0


if __name__ == "__main__":
    sys.exit(main())