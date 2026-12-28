"""laya_client.py — embedded client for the Laya System-1 decision engine.

Laya (ModernBERT-large, typed ``noul`` / ``choice`` / ``score`` questions, one
encoder pass, no token generation) ships inside the app bundle and runs as a
persistent child process:

    <AI>/bin/laya.exe daemon <model.gguf> --device <device> --threads N

The device chain prefers the CUDA build (``bin/laya-cuda/laya.exe``, the
ggmlc CUDA-sm86 release: RTX 30xx and newer NVIDIA GPUs) on ``cuda``, then
the Vulkan build (``bin/laya.exe``, any GPU) on ``vulkan``, then ``cpu``;
each GPU attempt is bounded, so a machine that cannot serve it (no GPU, no
driver, or not ready in time) drops to the next engine instead of wedging
the caller.  ``LOOPER_LAYA_DEVICE`` (cpu|cuda|vulkan|auto) overrides.
Threads default to the PHYSICAL core count -- SMT oversubscription can
livelock ggml's thread pool (measured 2026-12-23).

The daemon speaks newline JSON-RPC on stdin/stdout: the model loads once
(~2 s), then every verdict is a single forward (~2 s).
One request is one JSON line with an ``"id"``; responses carry the same
``"id"`` plus ``answers`` and ``usage`` (the first stdout line is a
``{"status": "ready"}`` banner).

Load -> use -> unload: the daemon is a BURST resource, not a resident one.
It shares one memory pool with llama-server (measured 2026-09-23 on the APU
build: a resident Laya collapsed the llama.cpp native context 262144 -> 1024
tokens and OOM'd the Vulkan KV-cache allocation), so it starts on the first
request and stops once the burst ends — ``LOOPER_LAYA_KEEP_ALIVE_SECONDS``
(grace after the last request, default 2; negative pins it resident) — and
``release()`` stops it on demand (the llama-server start path calls it before
allocating its model).  A request that arrives after a stop simply relaunches
the daemon (~2 s), exactly like a cold start.

This client is deliberately forgiving: **every** failure path returns ``None``
so callers (the orchestrator's Laya picker, the input node's decision
evaluator, ``AI/laya_hooks``) degrade to their LLM fallbacks instead of
failing the node.  ``LOOPER_LAYA=0/off/disabled`` forces every consumer onto
the LLM path (``LOOPER_JEV`` is honored as the legacy name of the same kill
switch).
"""

import atexit
import json
import logging
import os
import queue
import subprocess
import sys
import threading
import time
from typing import Dict, List, Optional, Sequence, Tuple

logger = logging.getLogger(__name__)

# Default quant: the fastest of the three shipped English quants (measured
# 9/22: q4_k_m 2.0 s / q8_0 2.6 s / f16 4.2 s per noul, same verdicts).
# LOOPER_LAYA_MODEL overrides (bare filename resolves in AI/models/laya-GGUF,
# an absolute path is used as-is).
_MODEL_DEFAULT = "laya_english_ud_q4_k_m.gguf"
_MODEL_FALLBACKS = ("laya_english_q8_0.gguf", "laya_english_f16.gguf")
_GGUF_DIR = "laya-GGUF"
_CUDA_SUBDIR = "laya-cuda"

# Burst policy knobs (see the module docstring).  The grace lets the calls of
# ONE decision burst (done-probe -> worker choice -> ask-probe, ~2 s apart)
# share a single loaded model; anything longer reloads it.
def _env_float(name: str, default: float) -> float:
    try:
        raw = (os.environ.get(name) or "").strip()
        return float(raw) if raw else default
    except ValueError:
        return default


_KEEP_ALIVE_SECONDS = _env_float("LOOPER_LAYA_KEEP_ALIVE_SECONDS", 2.0)

_PROC: Optional[subprocess.Popen] = None
_STDIN_LOCK = threading.Lock()
_QUEUE: "queue.Queue[str]" = queue.Queue()
_READY = False
_SESSION_DISABLED = False
_SEQ = 0
_INFLIGHT = 0
_LAUNCH_TRIED = False
# Balances of :func:`hold` calls.  While > 0 the daemon is a RESIDENT resource
# for the duration of a node execution: the idle unloader stands down and
# ``release()`` refuses (see ``AI/engine_residency.py`` for the RAM gate).
_HOLDS = 0


def _disabled() -> bool:
    """Global kill-switch: ``LOOPER_LAYA=0/off/disabled`` (legacy: LOOPER_JEV)."""
    val = (os.environ.get("LOOPER_LAYA")
           or os.environ.get("LOOPER_JEV") or "").strip().lower()
    return val in ("0", "off", "false", "disabled")


def _models_dir() -> str:
    try:
        from AI.config_loader import get_models_dir
        base = get_models_dir()
    except Exception:
        base = os.path.join(os.path.dirname(os.path.abspath(__file__)), "models")
    return os.path.join(base, _GGUF_DIR)


def _find_model() -> str:
    """Resolve the GGUF: LOOPER_LAYA_MODEL, else the default quant, else the
    first shipped fallback that exists, else any *.gguf in the models dir."""
    wanted = (os.environ.get("LOOPER_LAYA_MODEL") or "").strip()
    if wanted:
        cand = wanted if os.path.isabs(wanted) else os.path.join(_models_dir(), wanted)
        if os.path.exists(cand):
            return cand
        logger.info("Laya: LOOPER_LAYA_MODEL=%r not found — using defaults", wanted)
    d = _models_dir()
    for name in (_MODEL_DEFAULT,) + _MODEL_FALLBACKS:
        cand = os.path.join(d, name)
        if os.path.exists(cand):
            return cand
    try:
        for f in sorted(os.listdir(d)):
            if f.lower().endswith(".gguf"):
                return os.path.join(d, f)
    except OSError:
        pass
    return ""


def _exe_roots() -> List[str]:
    """Directories that can hold a laya binary, in preference order: the
    frozen bundle layouts under _MEIPASS, then the directory beside the
    frozen executable, else the source tree (LoOper/AI/bin)."""
    roots: List[str] = []
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        roots += [
            os.path.join(meipass, "bin"),
            os.path.join(meipass, "LoOper", "AI", "bin"),
            meipass,
        ]
    if getattr(sys, "frozen", False):
        roots.append(os.path.join(os.path.dirname(sys.executable), "bin"))
    else:
        roots.append(os.path.join(
            os.path.dirname(os.path.abspath(__file__)), "bin"))
    return roots


def _find_exes() -> List[str]:
    """Existing laya binaries, CUDA build first: bin/laya-cuda/laya.exe
    (the ggmlc CUDA-sm86 release, needs an NVIDIA GPU + driver) ahead of
    bin/laya.exe (the Vulkan build, any GPU).  LOOPER_LAYA_EXE overrides."""
    override = (os.environ.get("LOOPER_LAYA_EXE") or "").strip()
    if override and os.path.exists(override):
        return [override]
    try:  # LoOper/ on sys.path: the app and the test suite both run that way
        from platform_gate import exe_name
    except ImportError:  # imported as LoOper.*
        from LoOper.platform_gate import exe_name
    name = exe_name("laya")
    found: List[str] = []
    for suffix in (os.path.join(_CUDA_SUBDIR, name), name):
        for root in _exe_roots():
            cand = os.path.join(root, suffix)
            if os.path.exists(cand) and cand not in found:
                found.append(cand)
    return found


def _find_exe() -> str:
    """The preferred laya binary (CUDA build when present, else the Vulkan
    build); "" when none exists."""
    found = _find_exes()
    return found[0] if found else ""


def _threads() -> int:
    """Worker threads for the daemon.

    Physical cores beat SMT for ggml's thread pool (the same reasoning as
    ``llama_cpp_engine._server_cmd``), and oversubscribing the pool can
    livelock it: measured 2026-12-23 on a 6c/12t box, ``--threads 16`` never
    answered a request (sustained ~11 cores busy, no response) while
    physical-core counts answered in ~2 s.  The explicit override is capped
    at the logical core count for the same reason.
    """
    try:
        n = int((os.environ.get("LOOPER_LAYA_THREADS") or "").strip() or 0)
        if n > 0:
            return min(n, int(os.cpu_count() or 32), 32)
    except ValueError:
        pass
    try:
        import psutil
        n = int(psutil.cpu_count(logical=False) or 0)
    except Exception:
        n = 0
    if n <= 0:
        n = int(os.cpu_count() or 4)
    return min(n, 16)


# Bounded ready-wait for a non-CPU daemon attempt.  The CPU path
# deliberately has NO timeout (a long cold start is normal), but a daemon
# that cannot serve the requested device would otherwise wedge the caller
# forever; on timeout the client falls back to CPU, which is always there.
_GPU_READY_TIMEOUT = 60.0


def _gpu_device_of(exe: str) -> str:
    """The GPU device *exe* serves: the CUDA build lives in bin/laya-cuda
    (compiled with the cuda backend), the other shipped build is the Vulkan
    one (measured 2026-12-23: it refuses cuda outright)."""
    return "cuda" if os.path.basename(os.path.dirname(exe)) == _CUDA_SUBDIR else "vulkan"


def _engines() -> List[Tuple[str, str]]:
    """(exe, device) pairs to try, in order.

    Auto: every shipped build on its GPU device -- CUDA first (verdicts are
    identical and a GPU burst frees every CPU core, which is what matters on
    a CPU-bound app), then Vulkan (any GPU, no NVIDIA driver needed) -- then
    CPU.  The CPU attempt uses the VULKAN build when one is present: the
    CUDA exe imports cublas/cudart at LOAD time, so on a box without the
    NVIDIA driver even a CPU run through it can die with DLL-not-found.
    ``LOOPER_LAYA_DEVICE`` narrows the chain: ``cpu`` -> CPU only;
    ``cuda``/``vulkan`` -> that device on the build that ships it, CPU
    behind.  GPU attempts are bounded by ``_GPU_READY_TIMEOUT``; CPU has no
    timeout (a long cold start is normal).
    """
    found = _find_exes()
    if not found:
        return []
    cpu_exe = next((e for e in found if _gpu_device_of(e) != "cuda"), found[0])
    wanted = (os.environ.get("LOOPER_LAYA_DEVICE") or "").strip().lower()
    if wanted == "cpu":
        return [(cpu_exe, "cpu")]
    if wanted in ("cuda", "vulkan"):
        ordered = sorted(found, key=lambda e: 0 if _gpu_device_of(e) == wanted else 1)
        return [(ordered[0], wanted), (cpu_exe, "cpu")]
    attempts: List[Tuple[str, str]] = [(exe, _gpu_device_of(exe)) for exe in found]
    attempts.append((cpu_exe, "cpu"))
    return attempts


def _reader(proc: subprocess.Popen) -> None:
    """Drain stdout line-by-line (banner + responses) into the queue so a
    wedged model can never block the caller on a raw pipe read."""
    global _READY
    try:
        for line in proc.stdout:  # type: ignore[union-attr]
            line = (line or "").strip()
            if not line:
                continue
            if '"status"' in line:
                _READY = True
            _QUEUE.put(line)
    except Exception:
        pass


def _disable_for_session(reason: str) -> None:
    """Definitive unavailability: stop retrying for the whole session."""
    global _SESSION_DISABLED
    _SESSION_DISABLED = True
    logger.info(
        "Laya engine disabled for this session (%s) — Laya pickers/decisions "
        "fall back to the LLM path", reason,
    )


def _wait_response(req_id: int, timeout: Optional[float]) -> Optional[dict]:
    """Pop queue lines until the response with *req_id* arrives."""
    deadline = None if timeout is None else time.time() + timeout
    while True:
        remaining = None if deadline is None else deadline - time.time()
        if remaining is not None and remaining <= 0:
            return None
        try:
            line = _QUEUE.get(timeout=remaining)
        except queue.Empty:
            return None
        try:
            data = json.loads(line)
        except Exception:
            continue
        if isinstance(data, dict) and str(data.get("id")) == str(req_id):
            return data


def status() -> str:
    """Diagnostic state: 'ready' (model loaded), 'loading' (process up, model
    still loading), 'down' (nothing running), 'off' (kill switch)."""
    global _PROC
    if _disabled() or _SESSION_DISABLED:
        return "off"
    if _PROC is not None and _PROC.poll() is None:
        return "ready" if _READY else "loading"
    return "down"


def available() -> bool:
    return status() == "ready"


def _metrics():
    """The shared time/compute recorder, or None when it cannot load."""
    try:
        from AI import engine_metrics
        return engine_metrics
    except Exception:
        return None


def hold() -> bool:
    """Keep the daemon loaded until the matching :func:`unhold`.

    A form pass scores one burst per field; without a hold every field pays a
    cold load (~2 s) because the burst policy stops the daemon as soon as one
    sweep ends.  Holding is refused when the machine cannot afford it
    (``AI.engine_residency``), so a small box keeps the burst policy. The
    AI Settings toggle (``LLAMA_CPP.keep_engines_loaded``) overrides the gate.
    """
    global _HOLDS
    try:
        from AI.engine_residency import resident_allowed
        if not resident_allowed():
            return False
    except Exception:
        return False
    _HOLDS += 1
    return True


def unhold() -> None:
    """Release one :func:`hold` (idempotent floor at zero)."""
    global _HOLDS
    if _HOLDS > 0:
        _HOLDS -= 1


def held() -> bool:
    """True while a caller is holding the daemon resident."""
    return _HOLDS > 0


def ensure_running() -> bool:
    """Lazily start the daemon once, then report readiness.

    Auto-detection: runtime = the engine chain from :func:`_engines`
    (``LOOPER_LAYA_EXE`` override, else bin/laya-cuda, else bin/laya);
    model = ``LOOPER_LAYA_MODEL`` or the first shipped quant under
    ``AI/models/laya-GGUF``; device = ``LOOPER_LAYA_DEVICE`` or the chain
    (cuda -> vulkan -> cpu).  When prerequisites are missing the engine is
    disabled for the session (logged once) and every consumer keeps its LLM
    fallback.
    """
    global _PROC, _LAUNCH_TRIED, _READY
    if _disabled() or _SESSION_DISABLED:
        return False
    if _PROC is not None and _PROC.poll() is None:
        return _READY
    engines = _engines()
    if not engines:
        _disable_for_session("laya.exe not found — run build_pipeline or copy it to AI/bin")
        return False
    model = _find_model()
    if not model:
        _disable_for_session("no Laya GGUF under AI/models/laya-GGUF")
        return False
    _LAUNCH_TRIED = True
    for exe, device in engines:
        _load_started = time.perf_counter()
        cmd = [exe, "daemon", model, "--device", device,
               "--threads", str(_threads())]
        try:
            kwargs = {}
            if os.name == "nt":
                kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
            _READY = False
            while not _QUEUE.empty():  # stale lines from a dead process
                _QUEUE.get_nowait()
            # The CUDA build imports cublas/cudart from the bin directory
            # ONE LEVEL ABOVE its own (bin/laya-cuda/), and a plain child
            # process only searches its own directory by default -- put the
            # exe's dir and its parent on the child's PATH so the DLLs
            # resolve in source runs AND frozen bundles alike.
            env = os.environ.copy()
            exe_dir = os.path.dirname(exe)
            env["PATH"] = os.pathsep.join(
                [exe_dir, os.path.dirname(exe_dir), env.get("PATH", "")])
            _PROC = subprocess.Popen(
                cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL, text=True, encoding="utf-8",
                bufsize=1, cwd=os.path.dirname(model), env=env, **kwargs,
            )
            threading.Thread(target=_reader, args=(_PROC,), daemon=True,
                             name="laya-daemon-reader").start()
            logger.info("Laya engine launching: %s", " ".join(cmd))
        except Exception as e:
            _abandon_proc()
            if device != "cpu":
                logger.warning("Laya %s launch failed (%s) — trying the next engine",
                               device, e)
                continue
            _disable_for_session(f"launch failed: {e}")
            return False

        # CPU: NO timeout -- wait until the model is loaded (a long cold
        # start on CPU is normal) or the daemon dies (a real failure).  A
        # fixed grace made a slow start look like an unavailable engine, so
        # the pipeline gave up mid-load (measured 2026-10-03).  We want the
        # run to proceed, not to be fast.
        #
        # GPU attempt: bounded (``_GPU_READY_TIMEOUT``).  A daemon that
        # cannot serve the device would otherwise wedge the caller forever;
        # on death/timeout it is abandoned and the NEXT engine in the chain
        # takes over.
        #
        # ``_PROC`` is read through a LOCAL each pass: the idle unloader and
        # ``release()`` clear the module global from another thread, and the
        # bare ``_PROC.poll()`` was an AttributeError ('NoneType' has no
        # 'poll') that killed a form pass the moment a scoring burst raced
        # the 2 s unload (measured 2026-11-01 on a live run).
        deadline = (None if device == "cpu"
                    else time.time() + _GPU_READY_TIMEOUT)
        timed_out = False
        while not _READY:
            proc = _PROC
            if proc is None:
                # Another thread released the engine (burst end / explicit
                # release): this is a stop, not a fault - do NOT disable the
                # session, the next request simply relaunches it.
                return False
            if proc.poll() is not None:
                break
            if deadline is not None and time.time() > deadline:
                timed_out = True
                break
            time.sleep(0.2)
        if _READY:
            break
        _abandon_proc()
        if device == "cpu":
            _disable_for_session("daemon exited during startup — check AI/bin/laya.exe")
            return False
        if timed_out:
            logger.warning("Laya %s daemon not ready in %.0f s — "
                           "trying the next engine", device, _GPU_READY_TIMEOUT)
        else:
            logger.warning("Laya %s daemon died during startup — "
                           "trying the next engine", device)
    else:
        # Unreachable in practice (the CPU attempt is last and never times
        # out); kept so a silent fall-through cannot report success.
        return False

    _load_ms = round((time.perf_counter() - _load_started) * 1000, 1)
    recorder = _metrics()
    if recorder is not None:
        recorder.record("engine_load", engine_code=recorder.engine_code("laya"),
                        ms=_load_ms, load_ms=_load_ms)
    return True


def _abandon_proc() -> None:
    """Kill the current daemon (if any) so the next attempt starts clean."""
    global _PROC, _READY
    proc = _PROC
    _PROC = None
    _READY = False
    if proc is not None and proc.poll() is None:
        try:
            proc.kill()
        except Exception:
            pass


def _stop_daemon(reason: str) -> bool:
    """Terminate the daemon and clear the process state (idempotent)."""
    global _PROC, _READY
    with _STDIN_LOCK:
        proc = _PROC
        _PROC = None
        _READY = False
        if proc is None or proc.poll() is not None:
            return False
        try:
            proc.terminate()
        except Exception:
            return False
    while not _QUEUE.empty():  # stale lines from the dead process
        try:
            _QUEUE.get_nowait()
        except queue.Empty:
            break
    logger.info("Laya model unloaded (%s) — load -> use -> unload per burst", reason)
    recorder = _metrics()
    if recorder is not None:
        recorder.record("engine_unload", engine_code=recorder.engine_code("laya"))
    return True


def release(wait: float = 5.0, force: bool = False) -> bool:
    """Stop the daemon NOW, freeing its RAM; the next request relaunches it.

    Called by the llama-server start path (ONE model per memory pool) and by
    the idle unloader once a burst ends.  A forward in flight is never killed
    out from under its caller: wait up to *wait* s for it, then give up and
    return False (the daemon stays up; the caller keeps its verdict).

    While a caller HOLDS the daemon (``hold()``) this refuses unless *force*
    is set: the generation server's start path passes ``force=True`` because
    its KV cache must be sized with this engine's RAM back in the pool.
    """
    if _HOLDS > 0 and not force:
        return False
    deadline = time.time() + max(0.0, float(wait or 0.0))
    while _INFLIGHT > 0 and time.time() < deadline:
        time.sleep(0.02)
    if _INFLIGHT > 0:
        return False
    return _stop_daemon("released")


def _unload_after_idle(seq_at_schedule: int) -> None:
    """Stop the daemon once the burst that scheduled this check is done."""
    if _KEEP_ALIVE_SECONDS > 0:
        time.sleep(_KEEP_ALIVE_SECONDS)
    if _SEQ != seq_at_schedule or _INFLIGHT > 0:
        return  # a newer request is using the daemon — keep it loaded
    release(wait=0.0)


def _schedule_unload(seq_at_schedule: int) -> None:
    """Arm the idle unloader after every completed request."""
    if _KEEP_ALIVE_SECONDS < 0 or _HOLDS > 0:
        return  # pinned resident (operator) or held for a node execution
    threading.Thread(
        target=_unload_after_idle, args=(seq_at_schedule,),
        daemon=True, name="laya-idle-unloader",
    ).start()


def _request(payload: Dict, timeout: Optional[float] = None) -> Optional[dict]:
    """One JSON-RPC round-trip with the daemon (serialized)."""
    global _SEQ, _INFLIGHT
    if _disabled() or _SESSION_DISABLED:
        return None
    if not available() and not ensure_running():
        return None
    proc = _PROC
    if proc is None or proc.poll() is not None:
        return None
    with _STDIN_LOCK:
        if _PROC is not proc or proc.poll() is not None:
            return None  # a concurrent release stopped it — next call relaunches
        _SEQ += 1
        req_id = _SEQ
        _INFLIGHT += 1
        payload = dict(payload, id=str(req_id))
        try:
            proc.stdin.write(json.dumps(payload) + "\n")  # type: ignore[union-attr]
            proc.stdin.flush()  # type: ignore[union-attr]
        except Exception as e:
            _INFLIGHT -= 1
            logger.debug("Laya daemon write failed: %s", e)
            return None
    started = time.perf_counter()
    try:
        resp = _wait_response(req_id, timeout)
    finally:
        _INFLIGHT -= 1
        _schedule_unload(req_id)  # burst end: unload unless a newer request lands
    recorder = _metrics()
    if recorder is not None:
        recorder.record("forward", engine_code=recorder.engine_code("laya"),
                        ms=round((time.perf_counter() - started) * 1000, 1))
    if resp is None:
        logger.debug("Laya daemon gave no response for id=%s", req_id)
    return resp


def _answer(resp: Optional[dict], qid: str) -> Optional[dict]:
    if not resp:
        return None
    answers = resp.get("answers") or {}
    return answers.get(qid) if isinstance(answers, dict) else None


# ---------------------------------------------------------------- primitives

def noul(state: str, instructions: str) -> Optional[float]:
    """P(the statement *instructions* holds for *state*), or None on failure."""
    resp = _request({"state": str(state), "questions": {
        "q": {"type": "noul", "instructions": str(instructions)}}})
    ans = _answer(resp, "q")
    if ans is None:
        return None
    try:
        return float(ans.get("noul"))
    except (TypeError, ValueError):
        return None


def choice(state: str, instructions: str,
           criteria: Dict[str, str]) -> Optional[str]:
    """The criterion key the model picks for *state*, or None on failure."""
    if not criteria:
        return None
    resp = _request({"state": str(state), "questions": {
        "q": {"type": "choice", "instructions": str(instructions),
              "criteria": criteria}}})
    ans = _answer(resp, "q")
    if ans is None:
        return None
    picked = ans.get("choice")
    return picked if picked in criteria else None


# ------------------------------------------------------------- verdict API

def decision(premise: str, criterion: str) -> Optional[bool]:
    """Binary decision: does the premise satisfy the criterion?
    Calibrated noul probability with a 0.5 threshold; None when unreachable."""
    p = noul(premise, criterion)
    if p is None:
        return None
    return bool(p > 0.5)


def rerank(premise: str, options: Sequence[str]) -> Optional[int]:
    """Index of the best-matching option for the premise, or None.

    Laya answers with one 'choice' among the option texts (single forward);
    the app's pickers treat the returned index exactly like the old
    entailment-argmax rerank."""
    opts = [str(o) for o in options if str(o).strip()]
    if not opts:
        return None
    picked = choice(
        str(premise),
        "Which option is the best next step for the state?",
        {o: "" for o in opts},
    )
    if picked is None:
        return None
    try:
        return opts.index(picked)
    except ValueError:
        return None


def _shutdown() -> None:
    release(wait=1.0, force=True)


atexit.register(_shutdown)
