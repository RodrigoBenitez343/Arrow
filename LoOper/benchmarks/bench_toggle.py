"""Consumption-profile matrix: speed AND resource cost of every combination.

    .venv\\Scripts\\python.exe LoOper\\benchmarks\\bench_toggle.py
    .venv\\Scripts\\python.exe LoOper\\benchmarks\\bench_toggle.py --fields 12 --repeats 2 --open
    .venv\\Scripts\\python.exe LoOper\\benchmarks\\bench_toggle.py --profiles low,free --shapes mixed

The AI Settings ``keep_engines_loaded`` toggle had two poles; the consumption
profiles (AI/engine_residency.py) sit between them.  This script measures the
WHOLE matrix: profile x chain shape, through the real mechanism, and writes
``LoOper/benchmarks/toggle_report.html``:

  profiles  low   pure burst (== the old toggle OFF: cold load per field)
            mid   lookahead 1 node (prefetch while a non-AI node runs)
            high  lookahead 3 nodes
            free  preload/hold everything for the whole chain
                    (== the old toggle ON)
  shapes    mixed    AI field, non-AI gap, AI field, ...: the ladder where
                     mid/high lookahead actually has a window to work in;
                     the lookahead also kicks the HEAD of the ladder at
                     chain start, so mid/high warm the first field too
                     (the gradient low < mid/high <= free is measurable)
            ai-heavy every node is an AI field; lookahead has no window;
                     measures its overhead and shows it converges to free

PAGE: graphs, not walls of text - every metric is a chart (mean/loads/
cold-load bars, per-field curves, op-duration bars, the combined timeline),
the four levels get an explainer card with their measured verdict, and the
raw per-field / per-op tables are collapsed behind <details>.  Charts are
fluid (viewBox + width:100%): they scale with the window at any resolution
without overlapping text.  ALL FOUR levels run by default (matrix + op
sequences + timeline); --profiles picks a subset.

Each pass drives the REAL ``AI/chain_prefetch.py`` (start_chain / before_node /
end_chain) against a synthetic workflow graph, so the holds, the residency
gate and the lease bookkeeping under test are the shipped code paths, not a
re-implementation.  AI fields run the same embed + Laya cycle as
``bench_residency.py`` (the two engines the profiles control); gap nodes sleep
``--gap-seconds`` so the prefetch thread has a real window to work in.

BEYOND THE MATRIX (``bench_ops.py``, same page): every profile also runs a
MULTI-MODEL OP SEQUENCE - the situation the resident engines exist for: a
text LLM (llama*3b*, ``--gen-model``), the vision model (LFM2.5-VL,
``--vlm-model``) and the embedding server, each generation model in its own
llama-server so "resident" means several models loaded at once.  Consecutive
AI nodes on DIFFERENT models are where the profiles diverge: low cold-loads
every switch, mid pre-warms the next model one node late, high three nodes
ahead, free starts everything at t=0.  Hard metrics per op: cold-load ms,
server-reported tokens and tok/s, the device ``AI.gpu_probe`` chose,
per-pid nvidia-smi VRAM, process CPU seconds (absolute, never percentages),
plus a real CRAG cycle, a hookless ComoRAG consolidation and a long-document
embedding.  Each op is an event on the COMBINED TIMELINE: one lane per
profile, segment width = duration, colour = op, the engine-RAM trace beneath
on a shared scale.  ``--skip-matrix`` runs only the sequences; ``--ops``
picks their members; unavailable prerequisites are reported as skips, never
failures.

MEASURED PER PASS (everything the page shows):
  speed     per-field embed ms, Laya ms, total ms; engine loads paid;
            cold-load time; wall time
  compute   engine CPU seconds (per-pid deltas), system CPU % mean
  memory    engine RSS peak / time-weighted mean (laya + llama-server),
            system free-RAM floor, per-field engine MB point samples

Fairness: profile order rotates across repeats, every pass is separated by a
force-release + cooldown, and ``set_resident_mode(None)`` per pass so only the
profile decides.  mid/high holds are still gated by the RAM budget
(``LOOPER_RESIDENT_BUDGET_MB``): below it they degrade to low and the pass
reports "(refused: budget)"; that degradation IS a measurement, not an error.

LIMITS: the matrix covers the embedding + Laya engines, the same pair
bench_residency.py uses; the generation engine is exercised by the op
sequences (bench_ops: one llama-server per model, own ports).  The
single-engine generation limit means one pre-warmed model at a time.
psutil is optional: without it every resource number is 0.0 and the resource
sections say so, never a crash.

Prerequisites: same as ``bench_residency.py`` (Laya GGUF, embedding GGUF).
"""

import argparse
import html
import os
import sys
import threading
import time
import webbrowser
from collections import OrderedDict

import bench_common as bc

bc.bootstrap()

import bench_ops  # noqa: E402  (op sequences: gen/device, crag, comorag, longdoc)
import report as rep  # noqa: E402  (SVG chart helpers + page CSS)

DEFAULT_OUT = bc.LOOPER / "benchmarks" / "toggle_report.html"

SAMPLES = [
    "Rodrigo Benitez, DevOps engineer, Buenos Aires Argentina",
    "benitezrodrigo169@gmail.com",
    "Professional Experience: Synopsys Inc. February 2025 to today",
]

PROFILES = ("low", "mid", "high", "free")
SHAPES = ("mixed", "ai-heavy")
PROFILE_NOTES = {
    "low": "pure burst — cold load per field",
    "mid": "lookahead 1 node",
    "high": "lookahead 3 nodes",
    "free": "preload + hold for the whole chain",
}

#: What each level does, in plain words - the page tests AND explains every
#: level, so a reader never has to guess what "mid" is supposed to do.
LEVEL_EXPLAIN = {
    "low": ("Pure burst: every field cold-loads its engines and the idle "
            "unloader stops them right after (the old toggle OFF). Lowest "
            "RAM, one cold load per field."),
    "mid": ("Lookahead 1: while a non-AI node runs, a background worker "
            "pre-starts the engines the NEXT ladder node needs - including "
            "the head of the ladder at chain start. RAM-budget gated; below "
            "the budget it degrades to low."),
    "high": ("Lookahead 3: the same mechanism with a window of 3 nodes, so "
            "complex chains (LLM + vision + form filling) get more warm-up "
            "time before a model switch lands."),
    "free": ("No consumption limit: everything the chain needs is held and "
             "pre-warmed at chain start and kept loaded until the chain "
             "ends (the old toggle ON). Pure speed, highest RAM."),
}

#: Engine process base names to watch (lowercase, ``.exe`` stripped, exactly
#: like ``AI.engine_metrics.rss_mb``).
WATCHED = ("laya", "llama-server")

#: Line-chart palette, one colour per profile (stable order).
PALETTE = ("#2563eb", "#c2410c", "#15803d", "#7c3aed", "#be185d", "#0f766e")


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


# ------------------------------------------------------- resource sampling ---

class ResourceSampler:
    """Background 0.5 s sampler: engine RAM, engine CPU seconds, system load.

    CPU seconds are accumulated as per-pid deltas of ``cpu_times()``, so a
    process that dies mid-pass still counts everything up to its last tick and
    a cold start is baselined at 0 (never a bogus jump).  Without psutil every
    number stays 0.0 - the benchmark degrades, it does not crash.
    """

    def __init__(self, interval: float = 0.5):
        self.interval = interval
        self.samples = []          # [{t, laya_mb, llama_mb, total_mb, free_mb, sys_cpu}]
        self.cpu_s = 0.0           # cumulative engine CPU seconds this pass
        self._last_cpu = {}        # pid -> cumulative cpu seconds
        self._thread = None
        self._stop = threading.Event()

    def start(self):
        self._stop.clear()
        try:
            import psutil
            psutil.cpu_percent(interval=None)   # prime the system-CPU reader
        except Exception:  # noqa: BLE001 - no psutil: sampler is a no-op
            return
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()

    def stop(self) -> dict:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=self.interval * 4)
            self._thread = None
        totals = [s["total_mb"] for s in self.samples]
        cpus = [s["sys_cpu"] for s in self.samples]
        return {
            "cpu_s": round(self.cpu_s, 2),
            "sys_cpu_mean": round(sum(cpus) / len(cpus), 1) if cpus else 0.0,
            "peak_mb": round(max(totals), 1) if totals else 0.0,
            "mean_mb": round(sum(totals) / len(totals), 1) if totals else 0.0,
            "free_min_mb": round(min(s["free_mb"] for s in self.samples), 1)
            if self.samples else 0.0,
            "samples": list(self.samples),
            "measured": bool(self.samples),
        }

    def _loop(self):
        while not self._stop.wait(self.interval):
            self._tick()

    def _tick(self):
        try:
            import psutil
        except Exception:  # noqa: BLE001
            return
        groups = {name: 0.0 for name in WATCHED}
        seen = set()
        cpu_delta = 0.0
        try:
            for proc in psutil.process_iter(["pid", "name", "memory_info"]):
                try:
                    name = str(proc.info.get("name") or "").lower()
                    if name.endswith(".exe"):
                        name = name[:-4]
                    if name not in WATCHED:
                        continue
                    pid = proc.info["pid"]
                    seen.add(pid)
                    groups[name] += int(
                        getattr(proc.info.get("memory_info"), "rss", 0) or 0)
                    cpu = proc.cpu_times()
                    cpu = float(cpu.user + cpu.system)
                    last = self._last_cpu.get(pid)
                    if last is not None and cpu > last:
                        cpu_delta += cpu - last
                    self._last_cpu[pid] = cpu
                except Exception:  # noqa: BLE001 - a dying process is fine
                    continue
        except Exception:  # noqa: BLE001
            return
        # forget pids that exited so a recycled pid never inherits a baseline
        self._last_cpu = {p: v for p, v in self._last_cpu.items() if p in seen}
        self.cpu_s += cpu_delta
        import AI.engine_residency as residency
        total = round((groups["laya"] + groups["llama-server"])
                      / (1024 * 1024), 1)
        self.samples.append({
            "t": round(time.time(), 2),
            "laya_mb": round(groups["laya"] / (1024 * 1024), 1),
            "llama_mb": round(groups["llama-server"] / (1024 * 1024), 1),
            "total_mb": total,
            "free_mb": residency.available_mb(),
            "sys_cpu": round(psutil.cpu_percent(interval=None), 1),
        })


def _field_ram() -> dict:
    """Point-in-time engine RAM + system free MB right after a field."""
    from AI import engine_metrics as metrics
    import AI.engine_residency as residency
    laya_mb = metrics.rss_mb("laya")
    llama_mb = metrics.rss_mb("llama-server")
    return {
        "laya_mb": laya_mb,
        "llama_mb": llama_mb,
        "engine_mb": round(laya_mb + llama_mb, 1),
        "free_mb": residency.available_mb(),
    }


# ------------------------------------------------------ synthetic ladders ---

def synthetic_graph(shape: str, n_fields: int) -> dict:
    """A workflow graph with *n_fields* AI fields in the given shape.

    mixed:    ai1 -> gap1 -> ai2 -> gap2 -> ... (the lookahead window shape)
    ai-heavy: ai1 -> ai2 -> ... (no window; lookahead converges to free)
    AI fields are form_filler nodes (embedding + Laya); gaps are sequence
    nodes (no engines) whose execution sleeps ``--gap-seconds``.
    """
    graph = {}
    prev = None
    for i in range(1, max(1, n_fields) + 1):
        nid = "ai%d" % i
        graph[nid] = {"type": "form_filler",
                      "inputs": ([{"from_node": prev}] if prev else [])}
        prev = nid
        if shape == "mixed" and i < n_fields:
            gid = "gap%d" % i
            graph[gid] = {"type": "sequence",
                          "inputs": [{"from_node": nid}]}
            prev = gid
    return graph


# ------------------------------------------------------------ pass runner ---

def _force_burst() -> None:
    """Hand the engines back NOW (the low policy / the inter-pass cooldown)."""
    import AI.embedding_server as embedding_server
    import AI.laya_client as laya_client
    laya_client.release(wait=0.5, force=True)
    embedding_server.release(wait=0.5, force=True)


def _cooldown(seconds: float) -> None:
    _force_burst()
    if seconds > 0:
        time.sleep(seconds)


def run_pass(profile: str, shape: str, fields: int, gap_seconds: float,
             cooldown: float):
    """One pass of one (profile, shape) combination through the REAL prefetch.

    Returns a pass dict: ``{shape, profile, repeat, rows, loads, load_ms,
    held, wall, resources}`` where each row is one measured AI field.
    """
    import AI.embedding_server as embedding_server
    import AI.engine_residency as residency
    import AI.laya_client as laya_client
    from AI import engine_metrics as metrics

    _cooldown(cooldown)
    # Only the profile decides: no leftover forced toggle from a previous pass.
    residency.set_resident_mode(None)
    residency.set_profile(profile)

    depth = residency.lookahead_steps()
    graph = synthetic_graph(shape, fields)
    state = None
    held = []
    if profile == "free":
        # No ladder: hold both engines for the whole chain (the old toggle
        # ON) AND pre-warm them now - the app's chain-start preload does the
        # same, so the first field never pays a cold load.
        if laya_client.hold():
            held.append("laya")
        if embedding_server.hold():
            held.append("embed")
        try:
            if "laya" in held:
                laya_client.ensure_running()
        except Exception:  # noqa: BLE001
            pass
        try:
            if "embed" in held:
                embedding_server.get_embed_client()
        except Exception:  # noqa: BLE001
            pass
    elif profile in ("mid", "high") and depth > 0:
        try:
            from AI import chain_prefetch
            state = chain_prefetch.start_chain(
                graph, log_fn=lambda _m: logger_info(_m))
        except Exception as exc:  # noqa: BLE001
            print("  [prefetch unavailable: %s]" % exc)

    metrics.reset()
    sampler = ResourceSampler()
    rows = []
    sampler.start()
    try:
        for node_id in (state["ladder"] if state else
                        [n for n, nd in graph.items() if nd["type"] == "form_filler"]):
            node = graph.get(node_id) or {}
            if state is not None:
                try:
                    from AI import chain_prefetch
                    chain_prefetch.before_node(state, node_id, graph)
                except Exception:  # noqa: BLE001 - prefetch never breaks a run
                    pass
            if node.get("type") != "form_filler":
                # The non-AI gap: this is the window mid/high prefetch into.
                time.sleep(max(0.0, gap_seconds))
                continue
            if profile == "low":
                _force_burst()      # pure burst: cold before every field
            embed_ms = round(_embed_once(), 1)
            laya_ms = round(_score_once(), 1)
            ram = _field_ram()
            rows.append({
                "field": len(rows) + 1,
                "embed_ms": embed_ms,
                "laya_ms": laya_ms,
                "total_ms": round(embed_ms + laya_ms, 1),
                "loads": metrics.count("engine_load"),
                "cum_load_ms": round(sum(metrics.series("engine_load")), 1),
                **ram,
            })
            print("  field %2d: embed %7.1f ms | laya %7.1f ms | loads %d"
                  " | engine RAM %6.1f MB | free %6.1f MB"
                  % (rows[-1]["field"], embed_ms, laya_ms,
                     metrics.count("engine_load"), ram["engine_mb"],
                     ram["free_mb"]))
    finally:
        resources = sampler.stop()
        if state is not None:
            try:
                from AI import chain_prefetch
                # What the lookahead actually managed to hold this pass
                # (reporting only: end_chain releases every lease itself -
                # unholding again here would drive the refcount under the
                # floor and could release someone else's hold).
                held = [name for name, flag in
                        (("embed", "embed_held"), ("laya", "laya_held"),
                         ("gen", "gen_held")) if state.get(flag)]
                chain_prefetch.end_chain(state)
            except Exception:  # noqa: BLE001
                pass
        elif profile == "free":
            for name in held:
                try:
                    (laya_client if name == "laya"
                     else embedding_server).unhold()
                except Exception:  # noqa: BLE001
                    pass

    return {
        "shape": shape,
        "profile": profile,
        "rows": rows,
        "loads": metrics.count("engine_load"),
        "load_ms": round(sum(metrics.series("engine_load")), 1),
        "held": held,
        "resources": resources,
    }


def logger_info(message: str) -> None:
    print("  %s" % message)


# ------------------------------------------------------------- aggregation ---

def _rows_of(passes):
    return [row for p in passes for row in p["rows"]]


def _series(passes, field):
    return [row[field] for row in _rows_of(passes)]


def _mean_total(passes):
    return bc.mean([row["total_ms"] for row in _rows_of(passes)])


def _agg(passes, key, reducer):
    values = [p["resources"][key] for p in passes
              if p["resources"].get("measured", True)]
    return reducer(values) if values else 0.0


def _speedup_vs_low(profile_passes, low_passes):
    """``(label, text)`` - how much faster *profile_passes* is than low."""
    mine, base = _mean_total(profile_passes), _mean_total(low_passes)
    if profile_passes[0]["profile"] == "low":
        return ("baseline", "low is the baseline (pure burst)")
    if mine <= 0 or base <= 0:
        return ("inconclusive", "a pass measured 0 ms - nothing to compare")
    if base >= mine:
        return ("faster", "%s is %.1fx faster than low"
                % (profile_passes[0]["profile"], base / mine))
    return ("slower", "%s is %.1fx SLOWER than low"
            % (profile_passes[0]["profile"], mine / base))


# --------------------------------------------------------------- charts ----

def multi_line_chart(series_by_label, width=680, height=200, unit="",
                     x_note="field"):
    """N polylines over sample index + a WRAPPING legend (fluid width).

    The legend chips wrap onto extra rows when they do not fit one line and
    the plot top grows to make room, so legend text can never overlap the
    series or run off the chart at any resolution.
    """
    sets = [(str(label), values) for label, values in series_by_label if values]
    if not sets:
        return '<p class="empty">no samples</p>'
    top = rep._nice_max(max(max(v) for _, v in sets) or 1.0)
    pad_l, pad_r, pad_b = 62, 12, 22
    # legend layout FIRST: how many rows do the chips need?
    chips = [24 + 7 * len(label) for label, _ in sets]
    rows, x = 1, pad_l
    for chip_w in chips:
        if x + chip_w > width - pad_r and x > pad_l:
            rows += 1
            x = pad_l
        x += chip_w
    pad_t = 12 + 13 * rows + 6
    height = max(height, pad_t + 60 + pad_b)   # keep a readable plot minimum
    plot_w = width - pad_l - pad_r
    plot_h = height - pad_t - pad_b

    def xy(index, value, count):
        x = pad_l + (plot_w * index / max(1, count - 1)) if count > 1 else pad_l
        y = pad_t + plot_h - plot_h * (float(value) / top)
        return round(x, 1), round(y, 1)

    parts = ['<svg viewBox="0 0 %d %d" width="100%%" style="max-width:%dpx" '
             'role="img">' % (width, height, width)]
    for frac in (0.0, 0.5, 1.0):
        y = round(pad_t + plot_h - plot_h * frac, 1)
        parts.append('<line x1="%d" y1="%s" x2="%d" y2="%s" class="grid"/>'
                     % (pad_l, y, width - pad_r, y))
        parts.append('<text x="%d" y="%s" class="axis" text-anchor="end">%s</text>'
                     % (pad_l - 6, y + 3.5, rep._fmt(top * frac)))
    for index, (label, values) in enumerate(sets):
        color = PALETTE[index % len(PALETTE)]
        count = len(values)
        points = [xy(i, v, count) for i, v in enumerate(values)]
        if count == 1:
            x, y = points[0]
            parts.append('<circle cx="%s" cy="%s" r="3" fill="%s"/>' % (x, y, color))
        else:
            path = " ".join("%s,%s" % p for p in points)
            parts.append('<polyline fill="none" stroke="%s" stroke-width="1.6" '
                         'points="%s"/>' % (color, path))
    # legend chips, wrapping onto extra rows
    x, row = pad_l, 0
    for index, (label, _values) in enumerate(sets):
        color = PALETTE[index % len(PALETTE)]
        if x + chips[index] > width - pad_r and x > pad_l:
            row += 1
            x = pad_l
        y = 12 + row * 13
        parts.append('<rect x="%d" y="%d" width="10" height="3" fill="%s"/>'
                     % (x, y + 5, color))
        parts.append('<text x="%d" y="%d" class="axis">%s</text>'
                     % (x + 14, y + 9, html.escape(label)))
        x += chips[index]
    parts.append('<text x="%d" y="%d" class="axis">0</text>'
                 % (pad_l, height - 6))
    count = max(len(v) for _, v in sets)
    parts.append('<text x="%d" y="%d" class="axis" text-anchor="end">%d %s</text>'
                 % (width - pad_r, height - 6, count,
                    "sample" if count == 1 else "samples"))
    if unit:
        parts.append('<text x="%d" y="%d" class="axis" text-anchor="end">%s</text>'
                     % (width - pad_r, pad_t + 10, html.escape(unit)))
    parts.append('</svg>')
    return "".join(parts)


# --------------------------------------------------------------- page ----

def _fmt_ms(value):
    return "%.1f" % float(value or 0.0)


def _speed_chip_class(text):
    if "SLOWER" in text:
        return "bad"
    if "faster" in text:
        return "good"
    return ""


def _level_expectation(profile, ps):
    """``(ok, text)`` - what this level SHOULD show, honestly checked
    against what it measured (the comprehensible per-level verdict)."""
    loads = sum(x["loads"] for x in ps)
    fields = sum(len(x["rows"]) for x in ps)
    held = sorted({h for x in ps for h in x["held"]})
    if profile == "low":
        ok = loads >= max(1, fields - 1)
        return (ok, "expect ~1 cold load per field: measured %d load(s) / "
                    "%d field(s)" % (loads, fields))
    if profile == "free":
        ok = loads <= max(1, len(ps)) * 2
        return (ok, "expect everything warm from t=0: measured %d load(s) "
                    "total, holds: %s" % (loads, ", ".join(held) or "-"))
    ok = bool(held)
    return (ok, "expect holds + fewer loads than low: holds %s, %d load(s)"
            % (", ".join(held) or "-", loads))


def _levels_section(shapes, profiles, matrix, sequences=None):
    """One card per level: what it does + the verdict it measured.

    This is the comprehensible all-levels view: every profile that ran gets
    its plain-words explanation, its per-shape measured numbers as chips and
    an expectation check, so low/mid/high/free can be compared at a glance.
    """
    seq_by_profile = {}
    for s in (sequences or []):
        seq_by_profile.setdefault(s.get("profile"), []).append(s)
    cards = []
    for profile in profiles:
        present = [s for s in shapes if matrix.get(s, {}).get(profile)]
        seq_runs = seq_by_profile.get(profile) or []
        if not present and not seq_runs:
            continue
        card = ['<div class="card level-card"><h3>%s — %s</h3><p>%s</p>'
                '<div class="chips">'
                % (html.escape(profile),
                   html.escape(PROFILE_NOTES.get(profile, "")),
                   html.escape(LEVEL_EXPLAIN.get(profile, "")))]
        for shape in present:
            ps = matrix[shape][profile]
            _who, text = _speedup_vs_low(
                ps, matrix[shape].get("low") or ps)
            # strip the profile name the speedup text carries: this card is
            # already about that profile
            prefix = profile + " is "
            if text.startswith(prefix):
                text = text[len(prefix):]
            loads = sum(x["loads"] for x in ps)
            cold = sum(x["load_ms"] for x in ps)
            held = sorted({h for x in ps for h in x["held"]})
            card.append('<span class="chip %s">%s: %s ms/field · %s</span>'
                        % (_speed_chip_class(text), html.escape(shape),
                           _fmt_ms(_mean_total(ps)), html.escape(text)))
            card.append('<span class="chip">%s: %d load(s), %.0f ms cold%s'
                        '</span>'
                        % (html.escape(shape), loads, cold,
                           (" · holds: " + ", ".join(held)) if held else ""))
            peak = _agg(ps, "peak_mb", max)
            if peak:
                card.append('<span class="chip">%s peak engine %.0f MB · '
                            'CPU %.2f s</span>'
                            % (html.escape(shape), peak,
                               _agg(ps, "cpu_s", sum)))
            ok, expect = _level_expectation(profile, ps)
            card.append('<span class="chip %s">%s</span>'
                        % ("good" if ok else "warn", html.escape(expect)))
        if seq_runs:
            # The chip reports the STEADY-STATE run (the last repeat); with
            # a single run that run IS the cold start and is labelled so.
            steady = seq_runs[-1]
            n = len(seq_runs)
            tag = ("cold start" if n == 1 else
                   "steady, repeat %s/%d" % (steady.get("repeat", n), n))
            skips = steady.get("skips") or []
            card.append('<span class="chip">sequences: wall %.1f s (%s) · '
                        'device %s · %s</span>'
                        % (float(steady.get("wall") or 0.0), tag,
                           html.escape(str(steady.get("device") or "-")),
                           html.escape("skips: " + "; ".join(skips)
                                       if skips else "no skips")))
        card.append('</div></div>')
        cards.append("".join(card))
    if not cards:
        return ""
    return ('<h2>The four levels — what each one does and what it measured</h2>'
            '<p class="meta">Every level runs through the matrix AND the op '
            'sequences; the chips are the measured verdict.</p>'
            + "".join(cards))


def _summary_section(shape, profiles, matrix):
    """Mean-cost / loads / cold-load bars + speed-vs-low chips (no table)."""
    passes = [matrix[shape][p] for p in profiles if p in matrix.get(shape, {})]
    if not passes:
        return ""
    present = [p for p in profiles if p in matrix[shape]]
    mean_bars = rep.h_bars(
        [(("%s - %s" % (p, PROFILE_NOTES.get(p, "")))[:40],
          _mean_total(matrix[shape][p])) for p in present], unit="ms")
    load_bars = rep.h_bars(
        [(p, sum(x["loads"] for x in matrix[shape][p])) for p in present],
        unit=" loads")
    cold_bars = rep.h_bars(
        [(p, sum(x["load_ms"] for x in matrix[shape][p])) for p in present],
        unit="ms")
    chips = []
    for p in present:
        ps = matrix[shape][p]
        _who, text = _speedup_vs_low(ps, matrix[shape].get("low") or ps)
        # the speedup text already names the profile ("mid is 4.0x faster")
        chips.append('<span class="chip %s">%s</span>'
                     % (_speed_chip_class(text), html.escape(text)))
        held = sorted({h for x in ps for h in x["held"]})
        if held:
            chips.append('<span class="chip">%s holds: %s</span>'
                         % (html.escape(p), html.escape(", ".join(held))))
    return ('<h2>%s — speed</h2><div class="grid2">'
            '<div class="card"><p class="chart-title">mean field ms per '
            'profile</p>%s</div>'
            '<div class="card"><p class="chart-title">engine loads paid per '
            'profile</p>%s</div>'
            '<div class="card"><p class="chart-title">cold-load time per '
            'profile</p>%s</div>'
            '<div class="card"><p class="chart-title">speed vs low · holds '
            '</p><div class="chips">%s</div></div>'
            '</div>'
            % (html.escape(shape), mean_bars, load_bars, cold_bars,
               "".join(chips)))


def _resource_section(shape, profiles, matrix):
    """The drawback numbers per profile: small bar charts + a stat strip."""
    if shape not in matrix:
        return ""
    present = [p for p in profiles if p in matrix[shape]]
    if not present:
        return ""

    def _wall(p):
        return sum(float(x.get("wall") or 0.0) for x in matrix[shape][p])

    charts = (
        ("peak engine MB", lambda p: _agg(matrix[shape][p], "peak_mb", max)),
        ("mean engine MB",
         lambda p: _agg(matrix[shape][p], "mean_mb", lambda v: bc.mean(v))),
        ("engine CPU s", lambda p: _agg(matrix[shape][p], "cpu_s", sum)),
        ("sys CPU %",
         lambda p: _agg(matrix[shape][p], "sys_cpu_mean",
                        lambda v: bc.mean(v))),
        ("free-RAM floor MB",
         lambda p: _agg(matrix[shape][p], "free_min_mb", min)),
        ("wall s", _wall),
    )
    cards = [('<div class="card"><p class="chart-title">%s</p>%s</div>'
              % (title, rep.h_bars([(p, getter(p)) for p in present],
                                   width=460, bar=16)))
             for title, getter in charts]
    measured = any(x["resources"].get("measured")
                   for ps in matrix[shape].values() for x in ps)
    note = ("" if measured else
            '<p class="empty">psutil is unavailable or no engine process was '
            'seen - every resource number below is 0.0 by construction.</p>')
    strip = []
    for p in present:
        ps = matrix[shape][p]
        strip.append("%s | peak %s MB | mean %s MB | CPU %s s | floor %s MB "
                     "| wall %s s"
                     % (p, _fmt_ms(_agg(ps, "peak_mb", max)),
                        _fmt_ms(_agg(ps, "mean_mb", lambda v: bc.mean(v))),
                        _fmt_ms(_agg(ps, "cpu_s", sum)),
                        _fmt_ms(_agg(ps, "free_min_mb", min)),
                        _fmt_ms(_wall(p))))
    return ('<h2>%s — resource cost (the drawback)</h2>%s'
            '<div class="grid2">%s</div>'
            '<div class="card"><p class="stats-line">%s</p></div>'
            % (html.escape(shape), note, "".join(cards),
               html.escape("      ".join(strip))))


def _curves_section(shape, profiles, matrix):
    def series_for(field):
        return [(p, _series(matrix[shape][p], field))
                for p in profiles if p in matrix[shape]]
    return (
        '<h2>%s — field cost per profile</h2><div class="card">%s</div>'
        '<h2>%s — engine RAM held per profile</h2><div class="card">%s</div>'
        % (html.escape(shape),
           multi_line_chart(series_for("total_ms"), unit="ms per field"),
           html.escape(shape),
           multi_line_chart(series_for("engine_mb"), unit="MB resident")))


def _samples_section(matrix):
    """The raw per-field numbers, collapsed behind <details> (the curves in
    the shape sections carry the trends; the table is reference data)."""
    headers = ("shape", "profile", "field", "embed ms", "laya ms",
               "total ms", "engine MB", "free MB", "loads so far",
               "cum load ms")
    body = []
    for shape, by_profile in matrix.items():
        for profile, passes in by_profile.items():
            for row in _rows_of(passes):
                body.append([shape, profile, row["field"], row["embed_ms"],
                             row["laya_ms"], row["total_ms"],
                             row.get("engine_mb", 0.0), row.get("free_mb", 0.0),
                             row["loads"], row["cum_load_ms"]])
    if not body:
        return ""
    return ('<h2>Per-field samples</h2>'
            '<details><summary>raw table (%d rows) - open for the per-field '
            'numbers</summary>'
            '<div class="card"><table><tr>%s</tr>%s</table></div></details>'
            % (len(body),
               "".join("<th>%s</th>" % h for h in headers),
               "".join("<tr>%s</tr>"
                       % "".join("<td>%s</td>" % c for c in row)
                       for row in body)))


def op_bars(events, width=680, bar=18):
    """One horizontal duration bar per op, coloured by op type (the same
    palette as the timeline legend).  Fluid width; the label column is sized
    to the longest label; the ms value is clamped inside the chart."""
    items = []
    for e in (events or []):
        ms = (float(e.get("t1") or 0.0) - float(e.get("t0") or 0.0)) * 1000.0
        items.append((e, max(0.0, ms)))
    if not items:
        return '<p class="empty">no ops</p>'
    top = max(ms for _, ms in items) or 1.0
    label_w = min(max(90, int(max(len(str(e.get("label", "")))
                                  for e, _ in items) * 6.4) + 12),
                  int(width * 0.32))
    max_chars = max(6, int((label_w - 8) / 6.4))
    plot_w = width - label_w - 92
    height = 6 + len(items) * (bar + 6)
    parts = ['<svg viewBox="0 0 %d %d" width="100%%" style="max-width:%dpx" '
             'role="img">' % (width, height, width)]
    for index, (e, ms) in enumerate(items):
        y = 4 + index * (bar + 6)
        w = max(3.0, plot_w * (ms / top))
        op_name = str(e.get("op"))
        color = bench_ops.OP_COLORS.get(op_name, "#6b7280")
        opacity = "0.55" if op_name == "prewarm" else "0.92"
        label = str(e.get("label", ""))
        shown = (label if len(label) <= max_chars
                 else label[:max_chars - 1] + "\u2026")
        title = "%s | %s | %.0f ms" % (op_name, e.get("label", ""), ms)
        parts.append('<text x="0" y="%d" class="bar-label">%s</text>'
                     % (y + bar - 5, html.escape(shown)))
        parts.append('<rect x="%d" y="%d" width="%s" height="%d" rx="2" '
                     'fill="%s" opacity="%s"><title>%s</title></rect>'
                     % (label_w, y, round(w, 1), bar, color, opacity,
                        html.escape(title)))
        value = "%.0f ms" % ms
        text_w = 7.0 * len(value) + 10
        if label_w + w + 6 + text_w <= width:
            parts.append('<text x="%s" y="%d" class="bar-value">%s</text>'
                         % (round(label_w + w + 6, 1), y + bar - 5, value))
        elif w > text_w + 12:
            parts.append('<text x="%s" y="%d" class="bar-value" '
                         'style="fill:#fff" text-anchor="end">%s</text>'
                         % (round(label_w + w - 6, 1), y + bar - 5, value))
        else:
            parts.append('<text x="%d" y="%d" class="bar-value" '
                         'text-anchor="end">%s</text>'
                         % (width - 2, y + bar - 5, value))
    parts.append('</svg>')
    return "".join(parts)


def _sequences_section(sequences):
    """Per-profile op-duration BARS (graph) + the hard metrics collapsed
    behind <details> (no wall of text)."""
    out = ['<h2>Operation sequences — every op, every profile</h2>',
           '<p class="meta">Repeat 1 of each profile is the cold start '
           '(engines not yet loaded); the remaining repeats are steady '
           'state.</p>']
    for seq in sequences:
        events = seq.get("events") or []
        bars = op_bars(events)
        rows = []
        for e in events:
            dur = (float(e.get("t1") or 0.0) - float(e.get("t0") or 0.0)) * 1000.0
            rows.append([e.get("op", ""), e.get("label", ""), "%.0f" % dur,
                         e.get("device", "") or "-", e.get("detail", "")])
        table = ""
        if rows:
            table = ('<details><summary>hard metrics per op (%d rows)</summary>'
                     '<div class="card"><table><tr><th>op</th><th>label</th>'
                     '<th>ms</th><th>device</th>'
                     '<th class="wrap">hard metrics</th></tr>%s</table>'
                     '</div></details>'
                     % (len(rows),
                        "".join("<tr>%s</tr>"
                                % "".join('<td%s>%s</td>'
                                          % (' class="wrap"' if i == 4 else "",
                                             html.escape(str(c)))
                                          for i, c in enumerate(row))
                                for row in rows)))
        repeat = seq.get("repeat")
        repeats = int(seq.get("repeats") or 1)
        rep_tag = ""
        if repeat:
            rep_tag = " — repeat %d/%d (%s)" % (
                repeat, repeats,
                "cold start" if int(repeat) == 1 else "steady state")
        out.append('<div class="card"><h3>%s%s%s%s</h3>%s%s</div>'
                   % (html.escape(str(seq.get("profile", "?"))),
                      (" — gen device: %s" % html.escape(str(seq["device"])))
                      if seq.get("device") else "",
                      " | wall %.1f s" % float(seq.get("wall") or 0.0),
                      html.escape(rep_tag),
                      bars, table))
    return "".join(out)


def build_matrix_html(matrix, meta, sequences=None):
    """The whole profile-matrix page as a string (testable without engines).

    *matrix* is ``{shape: {profile: [pass dicts]}}`` exactly what the runner
    produces (see :func:`run_pass`); *sequences* is the list of
    ``bench_ops.run_profile_sequence`` results feeding the op tables and the
    combined timeline.
    """
    shapes = [s for s in meta.get("shapes", SHAPES) if s in matrix] \
        or list(matrix.keys())
    profiles = [p for p in meta.get("profiles", PROFILES)
                if any(p in matrix.get(s, {}) for s in shapes)]
    sections = []
    levels = _levels_section(shapes, profiles, matrix, sequences)
    if levels:
        sections.append(levels)
    for shape in shapes:
        sections.append(_summary_section(shape, profiles, matrix))
        sections.append(_resource_section(shape, profiles, matrix))
        sections.append(_curves_section(shape, profiles, matrix))
    sections.append(_samples_section(matrix))
    if sequences:
        sections.append(_sequences_section(sequences))
        lanes = []
        for s in sequences:
            name = str(s.get("profile", "?"))
            if s.get("repeat"):
                name += " #%d (%s)" % (
                    s["repeat"],
                    "cold" if int(s["repeat"]) == 1 else "steady")
            lanes.append({"name": name,
                          "events": s.get("events") or [],
                          "ram_trace": s.get("ram_trace") or []})
        sections.append('<h2>Combined timeline — every profile, every op</h2>'
                        '<div class="card">%s</div>'
                        % bench_ops.timeline_chart(lanes))
    if not any(matrix.get(s) for s in shapes) and not sequences:
        sections.insert(0, '<p class="empty">nothing was run - check the '
                           '--profiles / --shapes / --ops arguments</p>')
    return """<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Consumption profile matrix</title>
<style>%s</style></head><body>
<h1>Consumption profile matrix — speed vs resource cost</h1>
<p class="meta">%s | %d field(s) per pass | %d repeat(s) | gap %s s |
seq work %s s | seq repeats %s | budget %s MB | available %s MB | %s</p>
%s
<footer>Rebuild with
<code>.venv\\Scripts\\python.exe LoOper\\benchmarks\\bench_toggle.py</code>.
Charts are inline SVG (fluid: they scale with the window): no network, no
scripts.  All four levels (low/mid/high/free) run by default.  The matrix
covers the embedding + Laya engines; the generation engine is exercised by
the op sequences below.</footer>
</body></html>
""" % (rep.CSS,
       html.escape(str(meta.get("combinations", "?"))),
       meta.get("fields", "?"), meta.get("repeats", "?"),
       html.escape(str(meta.get("gap", "?"))),
       html.escape(str(meta.get("seq_work", "?"))),
       html.escape(str(meta.get("seq_repeats", 1))),
       html.escape(str(meta.get("budget", "?"))),
       html.escape(str(meta.get("available", "?"))),
       html.escape(str(meta.get("timestamp", ""))),
       "".join(s for s in sections if s))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--fields", type=int, default=8,
                        help="AI fields per pass (default 8)")
    parser.add_argument("--profiles", default=",".join(PROFILES),
                        help="comma-separated: low,mid,high,free")
    parser.add_argument("--shapes", default=",".join(SHAPES),
                        help="comma-separated: mixed,ai-heavy")
    parser.add_argument("--repeats", type=int, default=1,
                        help="pass pairs per combination (default 1; the "
                             "profile order rotates per repeat)")
    parser.add_argument("--gap-seconds", type=float, default=0.5,
                        help="sleep per non-AI gap node in the mixed shape "
                             "(the prefetch window, default 0.5)")
    parser.add_argument("--cooldown", type=float, default=1.0,
                        help="force-release + sleep between passes (default 1.0)")
    parser.add_argument("--ops", default="gen,crag,comorag,longdoc",
                        help="comma-separated op-sequence members: "
                         "gen,crag,comorag,longdoc (empty = no sequences)")
    parser.add_argument("--skip-matrix", action="store_true",
                        help="run only the op sequences (no embed/laya matrix)")
    parser.add_argument("--gen-model", default="",
                        help="TEXT-LLM GGUF for the gen ops (default: the "
                             "first llama*3b*.gguf under AI/models, e.g. "
                             "llama-3.2-3b-instruct-q8_0.gguf)")
    parser.add_argument("--vlm-model", default="",
                        help="VISION GGUF for the vlm ops (default: the "
                             "first LFM2.5-VL*Q8_0 under AI/models, with its "
                             "mmproj sibling)")
    parser.add_argument("--gen-tokens", type=int, default=96,
                        help="max_tokens per generation rep (default 96)")
    parser.add_argument("--gen-reps", type=int, default=3,
                        help="text-generation reps per op sequence "
                             "(default 3)")
    parser.add_argument("--vlm-reps", type=int, default=2,
                        help="vision-generation reps per op sequence "
                             "(default 2)")
    parser.add_argument("--doc-chars", type=int, default=24000,
                        help="long-document embedding size in chars (default 24000)")
    parser.add_argument("--seq-gap", type=float, default=2.0,
                        help="non-AI window (seconds) inside the mixed matrix "
                             "shape (default 2.0)")
    parser.add_argument("--seq-work", type=float, default=1.0,
                        help="simulated work seconds per non-AI node in the "
                             "op-sequence ladder - the window mid/high "
                             "prefetch into (default 1.0, steady state; use "
                             "--seq-work 3 when measuring prefetch overlap, "
                             "and keep it BELOW the engine cold-load time or "
                             "mid and high converge)")
    parser.add_argument("--seq-repeats", type=int, default=2,
                        help="times per profile to run the op-sequence "
                             "ladder; repeat 1 is the cold start, the "
                             "remaining repeats are steady state (default 2)")
    parser.add_argument("--gen-port", type=int, default=bench_ops.GEN_PORT,
                        help="llama-server port for the benchmark (default "
                             "%d; never the app's 8081)" % bench_ops.GEN_PORT)
    parser.add_argument("--budget-mb", type=int, default=None,
                        help="LOOPER_RESIDENT_BUDGET_MB for this run")
    parser.add_argument("--out", default=str(DEFAULT_OUT),
                        help="output HTML (default: LoOper/benchmarks/"
                             "toggle_report.html)")
    parser.add_argument("--open", action="store_true",
                        help="open the page in the default browser")
    args = parser.parse_args()

    import AI.engine_residency as residency
    if args.budget_mb is not None:
        os.environ["LOOPER_RESIDENT_BUDGET_MB"] = str(args.budget_mb)

    profiles = [p.strip().lower() for p in args.profiles.split(",")
                if p.strip().lower() in PROFILES]
    shapes = [] if args.skip_matrix else [
        s.strip().lower() for s in args.shapes.split(",")
        if s.strip().lower() in SHAPES]
    bc.require(bool(profiles), "no valid profile in --profiles "
                               "(low,mid,high,free)")
    bc.require(bool(shapes) or args.skip_matrix,
               "no valid shape in --shapes (mixed,ai-heavy)")

    print("residency budget: %s MB free required, available %.0f MB"
          % (residency.budget_mb(), residency.available_mb()))

    matrix = OrderedDict((s, OrderedDict()) for s in shapes)
    total = len(shapes) * len(profiles) * max(1, args.repeats)
    done = 0
    for repeat in range(1, max(1, args.repeats) + 1):
        rotated = profiles[repeat % len(profiles):] + profiles[:repeat % len(profiles)]
        for shape in shapes:
            for profile in rotated:
                done += 1
                print("\n=== %d/%d: shape=%s profile=%s repeat=%d ==="
                      % (done, total, shape, profile, repeat))
                started = time.perf_counter()
                result = run_pass(profile, shape, args.fields,
                                  args.gap_seconds, args.cooldown)
                result["wall"] = round(time.perf_counter() - started, 1)
                result["repeat"] = repeat
                matrix[shape].setdefault(profile, []).append(result)
                res = result["resources"]
                print("%s/%s: wall %.1f s | mean field %s ms | loads %d "
                      "(%.1f ms) | holds: %s"
                      % (shape, profile, result["wall"],
                         _fmt_ms(_mean_total([result])), result["loads"],
                         result["load_ms"],
                         ", ".join(result["held"]) or "(none)"))
                if res.get("measured"):
                    print("  resources: peak engine RAM %.1f MB | mean %.1f MB"
                          " | engine CPU %.2f s | free-RAM floor %.1f MB"
                          % (res["peak_mb"], res["mean_mb"], res["cpu_s"],
                             res["free_min_mb"]))
                else:
                    print("  resources: not measured (psutil missing?)")
    _cooldown(0.0)

    # ── op sequences: gen (with hard device metrics), crag, comorag, longdoc ──
    sequences = []
    if args.ops.strip():
        seq_cfg = {
            "ops": [o.strip().lower() for o in args.ops.split(",") if o.strip()],
            "text_model_name": args.gen_model,
            "vlm_model_name": args.vlm_model,
            "gen_tokens": args.gen_tokens,
            "gen_reps": args.gen_reps,
            "vlm_reps": args.vlm_reps,
            "doc_chars": args.doc_chars,
            "gap": args.seq_gap,
            "seq_work": args.seq_work,
            "gen_port": args.gen_port,
        }
        seq_repeats = max(1, int(args.seq_repeats))
        for profile in profiles:
            for repeat in range(1, seq_repeats + 1):
                # Repeat 1 runs against cold engines; every repeat after it
                # is steady state (holds/pre-warms from the previous run may
                # still be settling, the cooldown separates them).
                phase = ("cold start" if repeat == 1
                         else "steady state")
                print("\n=== op sequence: profile=%s repeat=%d/%d (%s) ==="
                      % (profile, repeat, seq_repeats, phase))
                started = time.perf_counter()
                seq = bench_ops.run_profile_sequence(
                    profile, seq_cfg, log=lambda _m: print("  %s" % _m))
                seq["wall"] = round(time.perf_counter() - started, 1)
                seq["repeat"] = repeat
                seq["repeats"] = seq_repeats
                sequences.append(seq)
                for e in seq["events"]:
                    print("  %-8s %-8s %8.0f ms | %-26s | %s"
                          % (e.get("op", ""), e.get("label", ""),
                             (float(e.get("t1") or 0.0)
                              - float(e.get("t0") or 0.0)) * 1000.0,
                             e.get("device", "") or "-", e.get("detail", "")))
                print("  profile %s repeat %d/%d (%s): wall %.1f s | "
                      "gen device: %s | skipped: %s"
                      % (profile, repeat, seq_repeats, phase, seq["wall"],
                         seq.get("device") or "-",
                         "; ".join(seq.get("skips") or []) or "none"))
                time.sleep(max(0.0, args.cooldown))

    meta = {
        "combinations": "%d shape(s) x %d profile(s) x %d repeat(s)"
                        % (len(shapes), len(profiles), max(1, args.repeats)),
        "fields": args.fields,
        "repeats": args.repeats,
        "gap": args.gap_seconds,
        "seq_work": args.seq_work,
        "seq_repeats": max(1, int(args.seq_repeats)),
        "budget": residency.budget_mb(),
        "available": residency.available_mb(),
        "timestamp": time.strftime("%Y-%m-%d %H:%M:%S"),
        "shapes": shapes,
        "profiles": profiles,
    }
    page = build_matrix_html(matrix, meta, sequences)

    # console matrix: one row per shape/profile
    print()
    rows = []
    for shape in shapes:
        low_mean = _mean_total(matrix[shape].get("low") or [])
        for profile in profiles:
            ps = matrix[shape].get(profile) or []
            if not ps:
                continue
            mean = _mean_total(ps)
            speed = ("baseline" if profile == "low"
                     else ("%.1fx vs low" % (low_mean / mean)
                           if mean > 0 and low_mean > 0 else "-"))
            rows.append([shape, profile, _fmt_ms(mean), speed,
                         sum(x["loads"] for x in ps),
                         _fmt_ms(_agg(ps, "peak_mb", max)),
                         _fmt_ms(_agg(ps, "cpu_s", sum))])
    if rows:
        bc.table(("shape", "profile", "mean field ms", "speed", "loads",
                  "peak engine MB", "engine CPU s"), rows)

    out = os.path.abspath(args.out)
    os.makedirs(os.path.dirname(out), exist_ok=True)
    with open(out, "w", encoding="utf-8") as fh:
        fh.write(page)
    print("\nwrote %s (%.1f KB)" % (out, len(page) / 1024.0))
    if args.open:
        webbrowser.open("file:///" + out.replace("\\", "/"))
    return 0


if __name__ == "__main__":
    sys.exit(main())