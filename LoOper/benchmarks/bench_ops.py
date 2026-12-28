"""Operation-level benchmarks: MULTI-MODEL chains, hard device metrics.

    from bench_toggle import ...   (bench_ops is driven by bench_toggle.py)

The point of the resident engines is having DIFFERENT MODELS preloaded: a
real chain asks a text LLM (llama-3.x instruct), a vision model (LFM2.5-VL)
and the embedding server (embeddinggemma) in the same run, and every model
switch pays a cold load plus a full re-prefill.  This module measures that
situation with ONE ``LlamaCppEngine`` PER MODEL, each on its own port, so
"resident" literally means several models loaded at once:

  gen       text-LLM generation (llama*3b*.gguf): cold-load ms, server-
            reported tokens, tok/s, device (AI/gpu_probe), per-pid VRAM
            (nvidia-smi), engine CPU seconds - absolute, never percentages
  vlm       the vision model (LFM2.5-VL + mmproj) generation: same metrics;
            text-only prompt (image encoding is not exercised), the MODEL
            SWITCH cost is what matters
  crag      the real AI.crag pipeline (EmbeddingEvaluator over the local
            embedding server): wall ms, elapsed/forwards, verdict, top score
  comorag   the hookless ProbeBasedConsolidator (pure embedding retrieval)
  longdoc   long-document embedding: total ms, chunks, ms/chunk, ms/1k chars

The ladder is a realistic CHAIN SHAPE with consecutive AI nodes on
DIFFERENT models (that is where the profiles diverge):

  sequence, sequence, gen#1(A), gen#2(A), vlm#1(B), web_sequence, crag,
  code, gen#3(A), context, comorag, sequence, vlm#2(B), longdoc

  low    force-stop EVERY engine before every op (a cold load per switch)
  mid    1-step lookahead: at gen#1 the window is gen#2 (same engine -
         nothing to warm), at gen#2 it is vlm#1 -> the B pre-warm starts one
         short op late and vlm#1 WAITS (measured inside its segment)
  high   3-step lookahead: at gen#1 the window already covers vlm#1 -> B is
         warming a full op earlier, and the text-model load starts at seq1
         instead of seq2 (3 s earlier)
  free   every needed engine started at t=0 and held for the chain (the
         sibling-release semantics are forced ON: the operator asked for
         everything resident, no consumption upper limit)

Profile -> residency mapping (``residency_policy``): low forces the burst
policy, free forces the resident set, mid/high leave the RAM budget gate to
decide (exactly what ``_release_sibling_bursts`` inspects in the app).

Honesty rules baked into the events:
  - every pre-warm is a TIMELINE EVENT (op "prewarm") spanning its thread;
  - an op's segment starts BEFORE its policy/wait phase: the wait for an
    in-flight pre-warm is measured and reported in the op's detail;
  - a pre-warm marks its engine warm ONLY on success;
  - embedding calls retry once, so a sibling kill costs wall time instead of
    skipping the op;
  - the model file actually used (basename) is reported per op.

Availability is probed, never assumed: a missing GGUF marks the ops that
need it SKIPPED with a reason instead of failing the suite.  All AI imports
are function-local so the module imports cleanly in a bare test environment.
"""

import glob
import os
import subprocess
import sys
import threading
import time

#: Engine keys an op needs.  "text"/"vlm" are separate LlamaCppEngine
#: instances (own port, own process); "embed" is the embedding server.
OP_ENGINES = {
    "gen": ("text",),
    "vlm": ("vlm",),
    "crag": ("embed",),
    "comorag": ("embed",),
    "longdoc": ("embed",),
    "gap": (),
}

OP_COLORS = {
    "gen": "#2563eb",
    "vlm": "#db2777",
    "crag": "#15803d",
    "comorag": "#7c3aed",
    "longdoc": "#0f766e",
    "gap": "#9ca3af",
    "prewarm": "#c2410c",
    "skip": "#d1d5db",
}

#: Base port for the benchmark engines.  8081 belongs to the app's agent web
#: server and 8090-8099 to the embedding server's default range; the vlm
#: engine takes base+1 so text and vision models can be resident at once.
GEN_PORT = 8097

_GEN_PROMPT = ("You are a benchmark harness. Reply with exactly one short "
               "sentence about the capital of France, then stop.\n")
_VLM_PROMPT = ("You are a vision-language benchmark model. Describe the "
               "scene in one short sentence.\n")

_DOC_SENTENCES = [
    "The distribution kernel schedules work across the device queue in submission order.",
    "Embedding models map text into a vector space where cosine similarity ranks relevance.",
    "A cold model load reads every weight from disk before the first token can be sampled.",
    "Offloading layers to the GPU trades host memory for device memory and throughput.",
    "Retrieval augmented generation scores passages against the query before answering.",
    "Chunk overlap preserves sentences that straddle a chunk boundary during indexing.",
    "The burst policy unloads an engine as soon as its last request completes.",
    "Resident engines pay for themselves when the next request follows within seconds.",
    "Token throughput is measured as completion tokens divided by generation wall time.",
    "Time to first token bundles model load, prefill of the prompt, and sampling setup.",
]


def _now_rel(state) -> float:
    return round(time.perf_counter() - state["t_start"], 3)


def _event(state, op, label, t0, t1, device="", detail="", **extra):
    ev = {"op": op, "label": label, "t0": t0, "t1": t1,
          "device": device, "detail": detail}
    ev.update(extra)
    state["events"].append(ev)
    return ev


# ------------------------------------------------------- hard device facts ---

def nvidia_vram_rows():
    """``[{name, used_mb, free_mb}, ...]`` from nvidia-smi, [] when absent.

    Same invocation style as ``LoOper/pool.py`` (CSV, no header, nounits).
    """
    return _nvidia_query(["--query-gpu=name,memory.used,memory.free"],
                         _parse_vram_row)


def vram_by_pid():
    """``{pid: used_mb}`` for every compute process, {} without nvidia-smi.

    Per-pid is the HARD per-model VRAM number: each benchmark engine knows
    its own llama-server pid, so the gen/vlm ops attribute VRAM to the model
    that holds it instead of reporting the whole GPU.
    """
    return _nvidia_query(["--query-compute-apps=pid,used_memory"],
                         _parse_compute_app_row)


def _nvidia_query(args, parse):
    try:
        out = subprocess.run(
            ["nvidia-smi"] + args + ["--format=csv,noheader,nounits"],
            capture_output=True, text=True, timeout=5,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        items = []
        for line in (out.stdout or "").strip().splitlines():
            parsed = parse(line)
            if parsed is not None:
                items.append(parsed)
        return items
    except (OSError, subprocess.SubprocessError):
        return []  # nvidia-smi absent or refused: VRAM is "n/a", not an error
    except Exception as exc:  # noqa: BLE001 - a benchmark bug must be VISIBLE
        print("[bench_ops] nvidia-smi query failed unexpectedly: %r" % (exc,),
              file=sys.stderr)
        return []


def _parse_vram_row(line):
    parts = [p.strip() for p in line.split(",")]
    if len(parts) >= 3:
        try:
            return {"name": parts[0], "used_mb": float(parts[1]),
                    "free_mb": float(parts[2])}
        except ValueError:
            return None
    return None


def _parse_compute_app_row(line):
    parts = [p.strip() for p in line.split(",")]
    if len(parts) >= 2:
        try:
            return {"pid": int(parts[0]), "used_mb": float(parts[1])}
        except ValueError:
            return None
    return None


def device_report(model_path: str, exe: str) -> dict:
    """Which device the engine WOULD use, as hard facts (AI/gpu_probe).

    ``plan`` answers (offloaded layers, device name); (0, "") is CPU.  The
    label is what the timeline and the tables show: "GPU CUDA0 (28 layers)"
    or "CPU (0 layers)".
    """
    try:
        from AI.gpu_probe import pick, plan
        layers, dev = plan(model_path, exe) if (model_path and exe) else (0, "")
        chosen = pick(exe) if exe else None
        backend = str((chosen or {}).get("backend") or "")
        if layers > 0 and (dev or (chosen or {}).get("name")):
            name = dev or (chosen or {}).get("name")
            return {"device": "GPU", "backend": backend, "layers": int(layers),
                    "label": "GPU %s (%d layers)" % (name, int(layers))}
        return {"device": "CPU", "backend": backend, "layers": 0,
                "label": "CPU (0 layers)"}
    except Exception:  # noqa: BLE001
        return {"device": "?", "backend": "", "layers": 0, "label": "unknown"}


def proc_cpu_seconds(names=("llama-server", "laya")) -> float:
    """Cumulative CPU seconds of every process whose base name matches.

    A HARD measure: absolute user+system seconds, sampled around an op so the
    delta is what that op consumed.  0.0 without psutil (never a guess).
    With several llama-servers resident the delta is the WHOLE family's CPU -
    absolute, which is what "how much compute" asks for.
    """
    try:
        import psutil
    except Exception:  # noqa: BLE001
        return 0.0
    wanted = {str(n).lower() for n in names}
    total = 0.0
    try:
        for proc in psutil.process_iter(["name"]):
            try:
                name = str(proc.info.get("name") or "").lower()
                if name.endswith(".exe"):
                    name = name[:-4]
                if name in wanted:
                    cpu = proc.cpu_times()
                    total += float(cpu.user + cpu.system)
            except Exception:  # noqa: BLE001 - a dying process is fine
                continue
    except Exception:  # noqa: BLE001
        return 0.0
    return round(total, 3)


def rss_mb_of(names=("llama-server",)) -> float:
    from AI import engine_metrics as metrics
    return round(sum(metrics.rss_mb(n) for n in names), 1)


# ------------------------------------------------------------ prerequisites ---

def _models_dir() -> str:
    try:
        from AI.config_loader import get_models_dir
        return get_models_dir()
    except Exception:  # noqa: BLE001
        return ""


def _clean_gguf(candidates):
    return [c for c in candidates
            if "mmproj" not in os.path.basename(c).lower()]


def find_text_model(name: str = ""):
    """The text-LLM GGUF: explicit --gen-model, else llama*3b*, else llama*."""
    models_dir = _models_dir()
    if not models_dir:
        return None
    if name:
        path = name if os.path.isabs(name) else os.path.join(models_dir, name)
        return path if os.path.exists(path) else None
    try:
        candidates = (sorted(glob.glob(os.path.join(models_dir, "llama*3b*.gguf")))
                      or sorted(glob.glob(os.path.join(models_dir, "llama*.gguf"))))
        candidates = _clean_gguf(candidates)
        return candidates[0] if candidates else None
    except Exception:  # noqa: BLE001
        return None


def find_vlm_model(name: str = ""):
    """``(gguf, mmproj_or_empty)`` for the vision model: explicit
    --vlm-model, else the first LFM2.5-VL*Q8_0 (then any quant) under the
    models dir, with its mmproj sibling when present."""
    models_dir = _models_dir()
    if not models_dir:
        return None, ""
    if name:
        path = name if os.path.isabs(name) else os.path.join(models_dir, name)
        if not os.path.exists(path):
            return None, ""
    else:
        try:
            candidates = (
                sorted(glob.glob(os.path.join(models_dir, "**",
                                              "LFM2.5-VL*Q8_0.gguf"),
                                    recursive=True))
                or sorted(glob.glob(os.path.join(models_dir, "**",
                                                 "LFM2.5-VL*.gguf"),
                                    recursive=True)))
            candidates = _clean_gguf(candidates)
            path = candidates[0] if candidates else None
        except Exception:  # noqa: BLE001
            path = None
    if not path:
        return None, ""
    mmproj = ""
    model_dir = os.path.dirname(path)
    stem = os.path.basename(path)
    # mmproj siblings carry the model family name, quant-insensitive
    try:
        for fname in sorted(os.listdir(model_dir)):
            low = fname.lower()
            if (low.startswith("mmproj-") and low.endswith(".gguf")
                    and ("lfm" in low or stem.lower().split("-")[0] in low)):
                mmproj = os.path.join(model_dir, fname)
                break
    except OSError:
        pass
    return path, mmproj


def find_embed_model() -> str:
    try:
        from AI import embedding_server
        return embedding_server._resolve_embedding_model_path() or ""
    except Exception:  # noqa: BLE001
        return ""


def embed_available() -> bool:
    """One real embedding round-trip decides: the server starts, answers."""
    try:
        from AI import embedding_server
        return bool(embedding_server.embed_texts(["benchmark availability probe"]))
    except Exception:  # noqa: BLE001
        return False


def _embed_fn(texts):
    from AI import embedding_server
    vecs = embedding_server.embed_texts(list(texts))
    if not vecs:
        # One retry: a generation-server cold start releases sibling burst
        # engines (documented LlamaCppEngine behavior), so the embedding
        # server may have been killed mid-sequence.  embed_texts relaunches
        # it lazily; the restart cost lands in the calling op's wall time.
        vecs = embedding_server.embed_texts(list(texts))
    return vecs or []


# ------------------------------------------------------------- op sequence ---

#: The realistic multi-model ladder.  gen#2 -> vlm#1 are CONSECUTIVE AI nodes
#: on different models: mid's 1-step window at gen#1 sees gen#2 (same engine,
#: nothing to warm) and only starts the B pre-warm at gen#2 - one short op
#: late; high's 3-step window at gen#1 already covers vlm#1 and the text
#: load starts at seq1 instead of seq2.  That is the mid/high divergence.
_LADDER_TEMPLATE = (
    ("nonai", "sequence"),
    ("nonai", "sequence"),
    ("gen", 1),
    ("gen", 2),
    ("vlm", 1),
    ("nonai", "web_sequence"),
    ("crag", None),
    ("nonai", "code"),
    ("gen", 3),
    ("nonai", "context"),
    ("comorag", None),
    ("nonai", "sequence"),
    ("vlm", 2),
    ("longdoc", None),
)


def build_sequence(cfg: dict) -> list:
    """The op sequence every profile runs (same work, different policy).

    Built from :data:`_LADDER_TEMPLATE`: gen/vlm reps beyond ``gen_reps`` /
    ``vlm_reps`` and ops outside ``ops`` are dropped, and a non-AI node
    survives only when the next AI node after it survives (no dangling
    prefetch windows).
    """
    raw_ops = cfg.get("ops")
    wanted = (set(raw_ops) if raw_ops is not None
              else {"gen", "vlm", "crag", "comorag", "longdoc"})
    gen_reps = max(1, int(cfg.get("gen_reps") or 3))
    vlm_reps = max(1, int(cfg.get("vlm_reps") or 2))
    work = float(cfg.get("seq_work") or cfg.get("gap") or 3.0)

    def ai_kept(item) -> bool:
        if item[0] == "gen":
            return "gen" in wanted and int(item[1]) <= gen_reps
        if item[0] == "vlm":
            return "vlm" in wanted and int(item[1]) <= vlm_reps
        return item[0] in wanted

    ops = []
    for i, item in enumerate(_LADDER_TEMPLATE):
        if item[0] == "nonai":
            nxt = next((j for j in _LADDER_TEMPLATE[i + 1:]
                        if j[0] != "nonai"), None)
            if nxt is not None and ai_kept(nxt):
                ops.append({"op": "gap", "label": item[1], "node": item[1],
                            "seconds": work})
        elif ai_kept(item):
            if item[0] in ("gen", "vlm"):
                ops.append({"op": item[0],
                            "label": "%s#%d" % (item[0], item[1])})
            else:
                ops.append({"op": item[0], "label": item[0]})
    return ops


def _needs_of(op: dict) -> set:
    return set(OP_ENGINES.get(str(op.get("op") or ""), ()))


def lookahead_plan(ops: list, index: int, depth: int) -> set:
    """Engine keys the ops AFTER *index* (up to *depth*) need, minus what op
    *index* itself needs.  The mid/high prefetch rule: warm these while the
    current node runs."""
    if depth <= 0 or not ops or index >= len(ops):
        return set()
    window = ops[index + 1: index + 1 + depth]
    needed = set()
    for op in window:
        needed |= _needs_of(op)
    return needed - _needs_of(ops[index])


def residency_policy(profile: str):
    """``(forced_toggle, lookahead_depth)`` for one profile.

    The forced flag is what ``LlamaCppEngine._release_sibling_bursts``
    inspects: low forces burst (a gen cold start releases the embed sibling),
    free forces the resident set (siblings stay loaded - no consumption
    upper limit), mid/high leave it to the RAM budget gate like the app does
    when the AI Settings toggle is unset.
    """
    if profile == "low":
        return False, 0
    if profile == "free":
        return True, 0
    return None, {"mid": 1, "high": 3}.get(profile, 1)


# --------------------------------------------------------- model engines ----

class ModelEngines:
    """One LlamaCppEngine per model key, each on its own port.

    "Resident" here means literally several llama-server processes alive at
    once (text + vision + embedding), which is what a multi-model chain needs
    and what the profiles decide about: which ones are started, when, and
    whether they are held between ops.
    """

    def __init__(self, cfg):
        self.cfg = cfg
        self.engines = {}     # key -> LlamaCppEngine
        self.device = {}      # key -> device report dict
        self.failed = {}      # key -> reason

    def spec(self, key: str):
        base = int(self.cfg.get("gen_port") or GEN_PORT)
        if key == "text":
            model = self.cfg.get("text_model") or ""
            if not model:
                return None
            return {"model_path": model, "server_port": base,
                    "gpu_layers": 0, "threads": -1, "context_size": 0}
        if key == "vlm":
            model = self.cfg.get("vlm_model") or ""
            if not model:
                return None
            config = {"model_path": model, "server_port": base + 1,
                      "gpu_layers": 0, "threads": -1, "context_size": 0}
            mmproj = self.cfg.get("vlm_mmproj") or ""
            if mmproj:
                config["mmproj_path"] = mmproj
            return config
        return None

    def is_running(self, key: str) -> bool:
        eng = self.engines.get(key)
        return eng is not None and bool(getattr(eng, "is_running", False))

    def ensure(self, key: str, state):
        """Start the engine for *key* (blocking); returns (engine|None, ms)."""
        if self.is_running(key):
            return self.engines[key], 0.0
        config = self.spec(key)
        if config is None:
            self.failed[key] = "no model file (use --gen-model / --vlm-model)"
            return None, 0.0
        try:
            from AI.llama_cpp_engine import LlamaCppEngine
        except Exception as exc:  # noqa: BLE001
            self.failed[key] = "llama_cpp_engine unavailable: %s" % exc
            return None, 0.0
        try:
            eng = LlamaCppEngine(config)
        except Exception as exc:  # noqa: BLE001
            self.failed[key] = "engine construction failed: %s" % exc
            return None, 0.0
        self.engines[key] = eng
        started = time.perf_counter()
        try:
            ok = eng.start_server(blocking=True)
        except Exception as exc:  # noqa: BLE001
            self.failed[key] = "start_server raised: %s" % exc
            ok = False
        load_ms = round((time.perf_counter() - started) * 1000.0, 1)
        if not ok:
            self.failed[key] = self.failed.get(key) or "start_server failed"
            return None, load_ms
        try:
            exe = eng._find_server_executable()
            self.device[key] = device_report(config.get("model_path", ""),
                                             exe or "")
            self.device[key]["eff_layers"] = int(
                getattr(eng, "_eff_gpu", 0) or 0)
            self.device[key]["ctx"] = int(
                getattr(eng, "context_size", 0) or 0)
        except Exception:  # noqa: BLE001
            self.device.setdefault(key, {"device": "?", "label": "unknown",
                                         "layers": 0, "backend": ""})
        return eng, load_ms

    def pid(self, key: str):
        eng = self.engines.get(key)
        proc = getattr(eng, "server_process", None)
        return getattr(proc, "pid", None)

    def stop(self, key: str):
        eng = self.engines.pop(key, None)
        if eng is not None:
            try:
                eng.stop_server(quick=True)
            except Exception:  # noqa: BLE001
                pass

    def stop_all(self):
        for key in list(self.engines.keys()):
            self.stop(key)


# ------------------------------------------------------- engine lifecycle ---

def _release_all(state):
    """Force every engine back to burst (the low policy, and the cooldown)."""
    try:
        import AI.embedding_server as embedding_server
        embedding_server.release(wait=0.5, force=True)
    except Exception:  # noqa: BLE001
        pass
    engines = state.get("engines")
    if engines is not None:
        engines.stop_all()


def _prewarm_worker(state, cfg, engine_name, log, event):
    """The background pre-warm body; marks *engine_name* warm ONLY on success.

    A failed start (or a server killed right after by a sibling release) must
    not leave a phantom "warm": the next op then pays the cold load itself
    and the timeline shows it.
    """
    ok = False
    load_ms = 0.0
    try:
        if engine_name in ("text", "vlm"):
            _engine, load_ms = state["engines"].ensure(engine_name, state)
            ok = _engine is not None
            if ok:
                log("[prewarm] %s engine ready in %.0f ms"
                    % (engine_name, load_ms))
        elif engine_name == "embed":
            from AI import embedding_server
            ok = embedding_server.get_embed_client() is not None
            if ok:
                log("[prewarm] embedding server ready")
    except Exception as exc:  # noqa: BLE001
        log("[prewarm] %s failed: %s" % (engine_name, exc))
    finally:
        event["t1"] = _now_rel(state)
        event["detail"] = "%s pre-warm %s%s" % (
            engine_name, "ok" if ok else "FAILED",
            (" in %.0f ms" % load_ms) if load_ms else "")
        with state["lock"]:
            state["warming"].discard(engine_name)
            if ok:
                state["warm"].add(engine_name)


def _prewarm(state, cfg, engine_name, log):
    """Start *engine_name* in the background AS A TIMELINE EVENT; the op
    that needs it waits for the event to close before running."""
    event = {"op": "prewarm", "label": "pw:%s" % engine_name,
             "t0": _now_rel(state), "t1": _now_rel(state),
             "device": "", "detail": "%s pre-warming..." % engine_name}
    state["events"].append(event)
    thread = threading.Thread(target=_prewarm_worker,
                              args=(state, cfg, engine_name, log, event),
                              daemon=True, name="prewarm-%s" % engine_name)
    with state["lock"]:
        state["warming"].add(engine_name)
    thread.start()
    state.setdefault("prewarm_threads", []).append((engine_name, thread))


def _await_warming(state, engine_name, timeout=600.0):
    """Block until an in-flight pre-warm of *engine_name* finishes (the op
    waits for the engine it is about to use; the wait is part of its wall)."""
    for name, thread in list(state.get("prewarm_threads") or []):
        if name == engine_name:
            thread.join(timeout=timeout)
    with state["lock"]:
        state["warming"].discard(engine_name)
        if engine_name not in state["warm"]:
            state["warm"].discard(engine_name)


# ------------------------------------------------------------ op runners ---

def _run_gen_op(state, cfg, op, engines, t_op, wait_ms=0.0):
    """One generation rep (text or vision model): wait + load + generate.

    ``t_op`` is when the runner STARTED preparing this op, so the segment
    covers the in-flight pre-warm wait, the cold load and the generation -
    nothing expensive is left as an unattributed blank.
    """
    label = op["label"]
    key = OP_ENGINES[op["op"]][0]
    engine, load_ms = engines.ensure(key, state)
    if engine is None:
        return _event(state, "skip", label, t_op, _now_rel(state),
                      detail="%s unavailable: %s"
                             % (key, engines.failed.get(key) or "?"),
                      skipped=True)
    prompt = _VLM_PROMPT if key == "vlm" else _GEN_PROMPT
    vram0 = vram_by_pid()
    cpu0 = proc_cpu_seconds()
    ram0 = rss_mb_of()
    t0 = t_op
    out = engine.generate(prompt,
                          max_tokens=int(cfg.get("gen_tokens") or 96),
                          temperature=0.0)
    t1 = _now_rel(state)
    wall_ms = round((t1 - t0) * 1000.0, 1)
    if not isinstance(out, dict) or out.get("error"):
        detail = "gen error: %s" % (
            (out or {}).get("error") if isinstance(out, dict) else out)
        return _event(state, "skip", label, t0, t1,
                      device=engines.device.get(key, {}).get("label", ""),
                      detail=detail, skipped=True)
    usage = out.get("usage") or {}
    tokens = int(usage.get("completion_tokens") or 0)
    gen_ms = wall_ms
    tok_s = round(tokens / (gen_ms / 1000.0), 2) if (tokens and gen_ms > 0) else 0.0
    # Per-pid VRAM first (this model's own llama-server), total GPU used as
    # the fallback when nvidia-smi cannot attribute processes.
    pid = engines.pid(key)
    vram_mb = 0.0
    for row in vram_by_pid():
        if pid is not None and row.get("pid") == pid:
            vram_mb = float(row.get("used_mb") or 0.0)
            break
    if not vram_mb:
        rows = nvidia_vram_rows()
        vram_mb = round(max((r["used_mb"] for r in rows), default=0.0), 1)
    else:
        vram_mb = round(vram_mb, 1)
    cpu_s = round(proc_cpu_seconds() - cpu0, 3)
    ram_delta = round(rss_mb_of() - ram0, 1)
    dev = engines.device.get(key, {})
    model_name = os.path.basename(
        str(engines.spec(key).get("model_path", "")) if engines.spec(key) else "")
    detail = ((("pre-warm wait %.0f ms | " % wait_ms) if wait_ms >= 1.0 else "")
              + ("load %s ms | %d tok in %s ms = %.2f tok/s | VRAM %s MB | "
                 "CPU %.2f s | RAM %+.1f MB | ctx %d | layers %d | %s"
                 % ("%.0f" % load_ms if load_ms else "warm",
                    tokens, "%.0f" % gen_ms, tok_s,
                    ("%.0f" % vram_mb) if vram_mb else "n/a",
                    cpu_s, ram_delta,
                    dev.get("ctx", 0), dev.get("eff_layers", 0),
                    model_name)))
    return _event(state, op["op"], label, t0, t1,
                  device=dev.get("label", ""), detail=detail, ms=wall_ms,
                  tokens=tokens, tok_s=tok_s, load_ms=load_ms,
                  vram_mb=vram_mb, cpu_s=cpu_s, model=model_name,
                  cold=bool(load_ms))


def _run_crag_op(state, cfg, op, t_op, wait_ms=0.0):
    """One real CRAG cycle over a synthetic corpus (embedding evaluator)."""
    label = op["label"]
    try:
        from AI.crag import (CRAGExternalKnowledge, ChunkStore, CRAGPipeline,
                             CRAGUnavailable, EmbeddingEvaluator,
                             default_config_from)
    except Exception as exc:  # noqa: BLE001
        return _event(state, "skip", label, t_op, _now_rel(state),
                      detail="crag unavailable: %s" % exc, skipped=True)
    try:
        from AI.crag import cache as _cache
        obj = _cache() if callable(_cache) else _cache
        obj.clear()          # a warm cache would measure hits, not forwards
    except Exception:  # noqa: BLE001
        pass
    query = "What is the capital of France, and why was it chosen?"
    passages = [
        "Paris became the capital of France under the Capetians in the twelfth century.",
        "The kernel schedules work across device queues in submission order.",
        "Embedding models map text into a vector space for cosine ranking.",
        "A cold model load reads every weight before the first token.",
        "Offloading layers trades host memory for device memory.",
        "Retrieval scores passages against the query before answering.",
        "Chunk overlap preserves sentences across chunk boundaries.",
        "The burst policy unloads an engine after its last request.",
        "Resident engines pay off when the next request is seconds away.",
        "Throughput is completion tokens divided by generation wall time.",
        "Time to first token bundles load, prefill and sampling setup.",
        "Laya scores passages with a small vision-language encoder.",
    ]
    external = CRAGExternalKnowledge([
        ChunkStore(retrieve=lambda q: passages[:4], max_chunks=4),
    ], max_blocks=4)
    evaluator = EmbeddingEvaluator(_embed_fn)
    pipeline = CRAGPipeline(evaluator, external=external, rewrite_llm=None,
                            config=default_config_from(None))
    t0 = t_op
    try:
        result = pipeline.run(query, chunks=passages)
    except CRAGUnavailable as exc:
        return _event(state, "skip", label, t0, _now_rel(state),
                      detail="CRAG unavailable (embedding server?): %s" % exc,
                      skipped=True)
    except Exception as exc:  # noqa: BLE001
        return _event(state, "skip", label, t0, _now_rel(state),
                      detail="crag error: %s" % exc, skipped=True)
    t1 = _now_rel(state)
    wall_ms = round((t1 - t0) * 1000.0, 1)
    detail = ((("pre-warm wait %.0f ms | " % wait_ms) if wait_ms >= 1.0 else "")
              + ("pipeline %.0f ms | %d forwards | verdict=%s | top=%.2f | "
                 "kept %d / dropped %d"
                 % (float(getattr(result, "elapsed", 0) or 0) * 1000.0,
                    int(getattr(result, "forwards", 0) or 0),
                    str(getattr(result, "action", "?")),
                    float(getattr(result, "top_score", 0) or 0),
                    int(getattr(result, "kept", 0) or 0),
                    int(getattr(result, "dropped", 0) or 0))))
    return _event(state, "crag", label, t_op, t1, device="embed server",
                  detail=detail, ms=wall_ms,
                  forwards=int(getattr(result, "forwards", 0) or 0))


def _run_comorag_op(state, cfg, op, t_op, wait_ms=0.0):
    """One hookless ComoRAG consolidation (pure embedding retrieval)."""
    label = op["label"]
    try:
        from AI.comorag_engine import EmbeddingFailureError
        from AI.comorag_engine import ProbeBasedConsolidator
    except Exception as exc:  # noqa: BLE001
        return _event(state, "skip", label, t_op, _now_rel(state),
                      detail="comorag unavailable: %s" % exc, skipped=True)
    doc = _long_doc(cfg)
    consolidator = ProbeBasedConsolidator(
        embed_client=None,               # the local embedding server
        cache_namespace="bench:%s" % state.get("namespace", "0"),
        chunk_size=int(cfg.get("chunk_size") or 1000),
        overlap=int(cfg.get("overlap") or 200),
        top_k=int(cfg.get("top_k") or 3),
        max_probes=int(cfg.get("max_probes") or 6),
        min_facts=int(cfg.get("min_facts") or 3),
    )
    prompt = ("Summarise what the documents say about engine residency and "
              "throughput measurement.")
    t0 = t_op
    try:
        answer = consolidator.consolidate(prompt=prompt,
                                          context_sources={"documents": [doc]})
    except EmbeddingFailureError as exc:
        return _event(state, "skip", label, t0, _now_rel(state),
                      detail="embedding failed: %s" % exc, skipped=True)
    except Exception as exc:  # noqa: BLE001
        return _event(state, "skip", label, t0, _now_rel(state),
                      detail="comorag error: %s" % exc, skipped=True)
    t1 = _now_rel(state)
    wall_ms = round((t1 - t0) * 1000.0, 1)
    facts = list(getattr(consolidator, "facts_pool", []) or [])
    detail = ((("pre-warm wait %.0f ms | " % wait_ms) if wait_ms >= 1.0 else "")
              + ("%d facts | answer %d chars" % (len(facts), len(answer or ""))))
    return _event(state, "comorag", label, t_op, t1, device="embed server",
                  detail=detail, ms=wall_ms, facts=len(facts))


def _long_doc(cfg) -> str:
    """Synthetic long document: the sentence pool cycled to --doc-chars."""
    target = max(2000, int(cfg.get("doc_chars") or 24000))
    parts = []
    size = 0
    i = 0
    while size < target:
        sentence = _DOC_SENTENCES[i % len(_DOC_SENTENCES)]
        parts.append(sentence)
        size += len(sentence) + 1
        i += 1
    return " ".join(parts)


def _chunk_doc(doc: str, chunk_chars: int = 800, overlap: int = 100):
    chunks = []
    start = 0
    while start < len(doc):
        chunks.append(doc[start:start + chunk_chars])
        start += max(1, chunk_chars - overlap)
    return chunks


def _run_longdoc_op(state, cfg, op, t_op, wait_ms=0.0):
    """Embed a long synthetic document; per-chunk and per-1k-char costs."""
    label = op["label"]
    doc = _long_doc(cfg)
    chunks = _chunk_doc(doc, int(cfg.get("chunk_chars") or 800),
                        int(cfg.get("chunk_overlap") or 100))
    ram0 = rss_mb_of()
    t0 = t_op
    vectors = []
    batch = int(cfg.get("embed_batch") or 32)
    try:
        for i in range(0, len(chunks), batch):
            got = _embed_fn(chunks[i:i + batch])
            if not got:
                break
            vectors.extend(got)
    except Exception as exc:  # noqa: BLE001
        return _event(state, "skip", label, t0, _now_rel(state),
                      detail="embedding failed: %s" % exc, skipped=True)
    t1 = _now_rel(state)
    wall_ms = round((t1 - t0) * 1000.0, 1)
    if not vectors:
        return _event(state, "skip", label, t0, t1,
                      detail="embedding server returned no vectors",
                      skipped=True)
    n = len(chunks)
    detail = ((("pre-warm wait %.0f ms | " % wait_ms) if wait_ms >= 1.0 else "")
              + ("%d chunks (%d chars) in %s ms = %.1f ms/chunk, "
                 "%.2f ms/1k chars | RAM %+.1f MB"
                 % (n, len(doc), "%.0f" % wall_ms, wall_ms / max(1, n),
                    wall_ms / max(1.0, len(doc) / 1000.0),
                    rss_mb_of() - ram0)))
    return _event(state, "longdoc", label, t_op, t1, device="embed server",
                  detail=detail, ms=wall_ms, chunks=n,
                  ms_per_chunk=round(wall_ms / max(1, n), 1),
                  ms_per_1k=round(wall_ms / max(1.0, len(doc) / 1000.0), 2))


# ------------------------------------------------------------- the runner ---

def run_profile_sequence(profile: str, cfg: dict, log=print) -> dict:
    """Run the multi-model op sequence under one consumption profile.

    ``{"profile", "events", "ram_trace", "warm_end", "device", "skips"}`` —
    events feed the timeline chart, ram_trace the RAM polyline under it.
    """
    import AI.engine_residency as residency

    ops = build_sequence(cfg)
    result = {"profile": profile, "events": [], "ram_trace": [],
              "warm_end": [], "device": "", "skips": []}
    if not ops:
        result["skips"].append("no ops selected")
        return result

    forced, depth = residency_policy(profile)
    residency.set_resident_mode(forced)
    residency.set_profile(profile)

    # Resolve the models ONCE; per-op availability comes from these.
    cfg = dict(cfg)
    cfg["text_model"] = cfg.get("text_model") or find_text_model(
        cfg.get("text_model_name") or "")
    vlm_path, vlm_mmproj = find_vlm_model(cfg.get("vlm_model_name") or "")
    cfg["vlm_model"], cfg["vlm_mmproj"] = vlm_path or "", vlm_mmproj
    engines = ModelEngines(cfg)
    ready = {"text": bool(cfg["text_model"]),
             "vlm": bool(cfg["vlm_model"]),
             "embed": embed_available()}

    state = {
        "t_start": time.perf_counter(),
        "events": result["events"],
        "ram_trace": result["ram_trace"],
        "lock": threading.Lock(),
        "warm": set(),
        "warming": set(),
        "prewarm_threads": [],
        "engines": engines,
        "ready": ready,
        "namespace": str(time.time()),
    }
    if not ready["text"]:
        engines.failed["text"] = "no llama*3b GGUF found (use --gen-model)"
    if not ready["vlm"]:
        engines.failed["vlm"] = "no LFM2.5-VL GGUF found (use --vlm-model)"

    if not any(ready.values()):
        result["skips"].append("no engine is available "
                               "(text/vlm GGUFs and the embedding server)")

    # free: start EVERY needed engine at sequence start, hold, release at end.
    needed_by_seq = set()
    for op in ops:
        needed_by_seq |= _needs_of(op)
    needed_by_seq = {k for k in needed_by_seq if ready.get(k)}
    if profile == "free":
        for engine_name in sorted(needed_by_seq):
            _prewarm(state, cfg, engine_name, log)
        try:
            from AI import embedding_server
            if "embed" in needed_by_seq and embedding_server.hold():
                state["warm"].add("embed")
        except Exception:  # noqa: BLE001
            pass

    # The RAM trace thread: engine MB every 0.25 s for the timeline.
    stop_trace = threading.Event()

    def _trace():
        while not stop_trace.wait(0.25):
            try:
                result["ram_trace"].append(
                    (round(time.perf_counter() - state["t_start"], 2),
                     rss_mb_of()))
            except Exception:  # noqa: BLE001
                return

    trace_thread = threading.Thread(target=_trace, daemon=True)
    trace_thread.start()

    try:
        for index, op in enumerate(ops):
            label = op["label"]
            needs = _needs_of(op)
            t_op = _now_rel(state)
            log("  [%s] %s ..." % (profile, label))

            # ── engine policy for THIS op ──
            # The op first waits for any pre-warm of an engine it needs that
            # is still in flight; the wait is MEASURED and reported inside
            # the op's segment (t_op was captured before this phase).
            wait_ms = 0.0
            for engine_name in sorted(needs):
                with state["lock"]:
                    # Block ONLY on an in-flight warm of an engine the op
                    # needs and does not have yet: a ready engine never
                    # waits, and without a warm in flight the op proceeds
                    # straight to its own load path.
                    warming = (engine_name in state["warming"]
                               and engine_name not in state["warm"])
                if warming:
                    w0 = time.perf_counter()
                    _await_warming(state, engine_name)
                    wait_ms += (time.perf_counter() - w0) * 1000.0

            if profile == "low":
                _release_all(state)
                with state["lock"]:
                    state["warm"].clear()
            elif profile in ("mid", "high"):
                # Warm what the FUTURE ops need while this op runs (never the
                # engine this op itself needs: it owns the switch).
                planned = lookahead_plan(ops, index, depth)
                for engine_name in sorted(planned - state["warm"]):
                    with state["lock"]:
                        already = (engine_name in state["warming"]
                                   or engine_name in state["warm"])
                    if already or not ready.get(engine_name):
                        continue
                    _prewarm(state, cfg, engine_name, log)
                # Hold the embedding server so the burst policy does not
                # unload it mid-sequence (gated by resident_allowed).
                if "embed" in needs and ready.get("embed"):
                    try:
                        from AI import embedding_server
                        if embedding_server.hold():
                            with state["lock"]:
                                state["warm"].add("embed")
                    except Exception:  # noqa: BLE001
                        pass

            # ── run the op ──
            skip_reason = ""
            missing = [k for k in needs if not ready.get(k)]
            if missing:
                skip_reason = "; ".join(
                    engines.failed.get(k, "%s unavailable" % k)
                    for k in missing)

            if op["op"] == "gap":
                time.sleep(max(0.0, float(op.get("seconds") or 0.0)))
                # Labelled as what it is: a deliberate sleep window the
                # mid/high prefetch warms into, NOT a slow node.
                _event(state, "gap", label, t_op, _now_rel(state),
                       detail="prefetch window (%s sleep %.1f s)"
                              % (op.get("node", "?"),
                                 float(op.get("seconds") or 0.0)))
            elif skip_reason:
                _event(state, "skip", label, t_op, _now_rel(state),
                      detail=skip_reason, skipped=True)
            elif op["op"] in ("gen", "vlm"):
                _run_gen_op(state, cfg, op, engines, t_op, wait_ms)
            elif op["op"] == "crag":
                _run_crag_op(state, cfg, op, t_op, wait_ms)
            elif op["op"] == "comorag":
                _run_comorag_op(state, cfg, op, t_op, wait_ms)
            elif op["op"] == "longdoc":
                _run_longdoc_op(state, cfg, op, t_op, wait_ms)
    finally:
        stop_trace.set()
        trace_thread.join(timeout=2.0)
        # Release everything this sequence took.
        for _name, thread in list(state.get("prewarm_threads") or []):
            thread.join(timeout=10.0)
        if profile in ("mid", "high", "free"):
            try:
                import AI.embedding_server as embedding_server
                while embedding_server.held():
                    embedding_server.unhold()
            except Exception:  # noqa: BLE001
                pass
        _release_all(state)

    result["warm_end"] = sorted(state["warm"])
    result["device"] = " / ".join(
        engines.device.get(k, {}).get("label", "")
        for k in ("text", "vlm") if engines.device.get(k))
    result["skips"] = [e["detail"] for e in result["events"] if e.get("skipped")]
    return result


# ------------------------------------------------------- combined timeline ---

def _nice_ticks(max_t):
    """A readable grid step for a 0..max_t seconds axis."""
    for step in (1, 2, 5, 10, 15, 30, 60, 120, 300, 600, 900, 1800):
        if max_t / float(step) <= 10:
            return step
    return 3600


def timeline_chart(lanes, width=980, lane_h=66, ram_h=24):
    """Gantt-style combined timeline: one lane per consumption profile.

    ``lanes`` is ``[{"name", "events", "ram_trace"}]`` exactly what
    :func:`run_profile_sequence` returns.  Each lane draws:

      - the op sequence as coloured segments (width = duration, colour = op,
        label inside when it fits, full hard-metric detail in the tooltip),
      - the engine-RAM polyline beneath it on a SHARED MB scale, so the
        resource drawback of every profile is comparable on one page.

    Inline SVG, no scripts, no network - same contract as report.py charts.
    """
    import html as _html

    lanes = [l for l in (lanes or []) if l.get("events") or l.get("ram_trace")]
    if not lanes:
        return '<p class="empty">no timeline samples</p>'

    # pad_l sized to the longest lane name: it can never collide with the
    # plot at any resolution; pad_t grows with the wrapped legend rows.
    name_w = max([len(str(l.get("name", "?"))) for l in lanes] or [4])
    pad_l = min(max(96, int(name_w * 7.2) + 16), 240)
    pad_r, pad_b = 16, 26
    plot_w = width - pad_l - pad_r
    max_t = max([float(e.get("t1") or 0.0) for l in lanes
                 for e in l["events"]] or [1.0]) or 1.0
    max_t = max(max_t, 1.0)
    ram_max = max([float(mb) for l in lanes for _t, mb in l.get("ram_trace")
                   or []] or [0.0]) or 0.0
    ram_top = ram_max if ram_max > 0 else 100.0
    step = _nice_ticks(max_t)

    def x_of(t):
        return round(pad_l + plot_w * (float(t) / max_t), 1)

    # legend: the op types actually present, WRAPPING onto extra rows
    present = []
    for l in lanes:
        for e in l["events"]:
            if e["op"] not in present:
                present.append(e["op"])
    chips = [30 + 7 * len(str(op)) for op in present]
    # keep ~230 px clear on the right of row 0 for the RAM-scale note
    limit = width - pad_r - 230
    rows, x = 1, pad_l
    for chip_w in chips:
        if x + chip_w > limit and x > pad_l:
            rows += 1
            x = pad_l
        x += chip_w
    pad_t = 12 + 13 * rows + 8

    height = pad_t + len(lanes) * (lane_h + 8) + pad_b
    parts = ['<svg viewBox="0 0 %d %d" width="100%%" '
             'style="max-width:%dpx" role="img">' % (width, height, width)]
    x, row = pad_l, 0
    for op, chip_w in zip(present, chips):
        if x + chip_w > limit and x > pad_l:
            row += 1
            x = pad_l
        y = 12 + row * 13
        parts.append('<rect x="%d" y="%d" width="10" height="10" rx="2" fill="%s"/>'
                     % (x, y + 1, OP_COLORS.get(op, "#6b7280")))
        parts.append('<text x="%d" y="%d" class="axis">%s</text>'
                     % (x + 14, y + 10, _html.escape(str(op))))
        x += chip_w
    if ram_max > 0:
        parts.append('<text x="%d" y="22" class="axis" text-anchor="end">'
                     'RAM trace: engine MB, scale 0..%.0f</text>'
                     % (width - pad_r, ram_top))

    # time grid
    t = 0.0
    while t <= max_t + 1e-9:
        xg = x_of(t)
        parts.append('<line x1="%s" y1="%d" x2="%s" y2="%d" class="grid"/>'
                     % (xg, pad_t - 4, xg, height - pad_b))
        parts.append('<text x="%s" y="%d" class="axis" text-anchor="middle">%gs</text>'
                     % (xg, height - pad_b + 14, t))
        t += step

    for lane_index, lane in enumerate(lanes):
        y0 = pad_t + lane_index * (lane_h + 8)
        parts.append('<text x="8" y="%d" class="bar-label">%s</text>'
                     % (y0 + lane_h / 2 + 4, _html.escape(str(lane.get("name", "?")))))
        # op strip
        strip_y, strip_h = y0 + 4, 24
        for e in lane["events"]:
            t0, t1 = float(e.get("t0") or 0.0), float(e.get("t1") or 0.0)
            x0, x1 = x_of(t0), x_of(max(t1, t0))
            # A 126 ms op on a 25 s lane is sub-pixel: enforce a minimum so
            # fast ops stay visible (the tooltip carries the truth).
            w = max(4.0, x1 - x0)
            op_name = str(e.get("op"))
            color = OP_COLORS.get(op_name, "#6b7280")
            # pre-warms run UNDER the ops they overlap: half opacity so both
            # the background load and the foreground op stay readable.
            opacity = "0.55" if op_name == "prewarm" else "0.92"
            title = "%s | %s" % (e.get("label", ""), e.get("detail", ""))
            if e.get("device"):
                title += " | %s" % e["device"]
            parts.append('<rect x="%s" y="%d" width="%s" height="%d" rx="3" '
                         'fill="%s" opacity="%s"><title>%s</title></rect>'
                         % (round(x0, 1), strip_y, round(w, 1), strip_h, color,
                            opacity, _html.escape(title)))
            if w > 46:
                label = str(e.get("label", ""))
                if len(label) > int(w // 6):
                    label = label[:max(1, int(w // 6) - 1)] + "\u2026"
                parts.append('<text x="%s" y="%d" class="axis" '
                             'style="fill:#fff">%s</text>'
                             % (round(x0 + 4, 1), strip_y + strip_h - 8,
                                _html.escape(label)))
        # RAM trace under the strip, shared scale
        trace = lane.get("ram_trace") or []
        ram_y0 = y0 + strip_h + 8
        if trace:
            pts = []
            for t_rel, mb in trace:
                y = ram_y0 + ram_h - ram_h * (float(mb) / ram_top)
                pts.append("%s,%s" % (x_of(t_rel), round(y, 1)))
            parts.append('<polyline fill="none" stroke="#64748b" '
                         'stroke-width="1.2" points="%s"/>' % " ".join(pts))
            parts.append('<text x="%s" y="%d" class="axis" text-anchor="end">'
                         '%.0f MB</text>'
                         % (width - pad_r, ram_y0 + 8, ram_top))
        parts.append('<line x1="%d" y1="%d" x2="%d" y2="%d" class="grid"/>'
                     % (pad_l, y0 + lane_h + 4, width - pad_r, y0 + lane_h + 4))

    parts.append('</svg>')
    return "".join(parts)