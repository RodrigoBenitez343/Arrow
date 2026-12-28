"""PaddleOCR engine — isolated subprocess execution with an optional resident worker.

Two execution paths share one crash-isolation guarantee (a native paddle
fault must never kill the app):

  one-shot (burst policy, the default)
      Every call spawns ``ocr_worker.py``, which cold-loads the paddle
      model, runs ONE image and exits.  The model-load cost is paid per
      call — the price of isolation.

  resident (held chains)
      ``hold()`` pins a resident worker (refcounted, refused below the
      ``AI.engine_residency`` budget, mirroring ``laya_client.hold()`` /
      ``embedding_server.hold()``); ``ensure_warm()`` loads the model once
      and ``extract_text_elements`` then reuses the warm worker.  The
      chain-start preload (free profile) and the mid/high lookahead drive
      these hooks so an OCR node never pays a cold load.

Both paths record into ``AI/engine_metrics.py`` (``engine_load`` /
``forward`` / ``engine_unload`` with the ``ocr`` engine code), so live runs
and the benchmarks count the same milliseconds.
"""

from functools import lru_cache
from typing import Any, Dict, List, Optional
import json
import logging
import queue
import threading

from .config import OCR_AVAILABLE, OCR_ENGINE
import os
import sys

logger = logging.getLogger(__name__)

# Force disable MKLDNN to avoid OneDnnContext errors
# This must be done before importing paddle
os.environ["FLAGS_use_mkldnn"] = "0"
os.environ["FLAGS_enable_mkldnn"] = "0"


def ocr_available() -> bool:
    return bool(OCR_AVAILABLE and OCR_ENGINE)


def ocr_engine() -> Optional[str]:
    return OCR_ENGINE


def _normalize_language_for_paddle(language: str) -> str:
    language = (language or "").strip().lower()
    if language in {"eng", "en", "english"}:
        return "en"
    if language in {"ch", "chi", "zh", "zho", "cn", "chinese"}:
        return "ch"
    return language or "en"


@lru_cache(maxsize=4)
def _get_paddle_ocr(lang: str):
    import os
    import sys
    import importlib

    # Force disable MKLDNN to avoid OneDnnContext errors
    os.environ["FLAGS_use_mkldnn"] = "0"
    os.environ["FLAGS_enable_mkldnn"] = "0"
    os.environ.setdefault("KMP_DUPLICATE_LIB_OK", "TRUE")

    try:
        paddle = importlib.import_module("paddle")
        if hasattr(paddle, "set_flags"):
            paddle.set_flags({'FLAGS_use_mkldnn': False})
    except Exception as e:
        raise e

    from paddleocr import PaddleOCR

    # Prepare arguments
    kwargs = {
        'use_angle_cls': True,
        'lang': lang,
        'enable_mkldnn': False
    }

    # Check for bundled models in frozen mode (PyInstaller)
    if getattr(sys, 'frozen', False):
        try:
            # In one-folder COLLECT mode, sys._MEIPASS is the directory
            # containing the executable (e.g. dist/arrow/).
            base_dir = getattr(sys, '_MEIPASS', os.path.dirname(sys.executable))
            exe_dir = os.path.dirname(sys.executable)

            # Collect candidate search paths for paddle_models.
            # Priority order:
            #   1. _internal/ subdirectory (traditional PyInstaller layout)
            #   2. sys._MEIPASS / exe directory root
            #   3. exe_dir as last resort
            candidates = []
            if os.path.basename(base_dir).lower() != '_internal':
                cand_internal = os.path.join(exe_dir, '_internal')
                if os.path.isdir(cand_internal):
                    candidates.append(cand_internal)
            candidates.append(base_dir)
            if exe_dir != base_dir:
                candidates.append(exe_dir)

            # Try each candidate until we find paddle_models
            models_dir = None
            for cand in candidates:
                test_path = os.path.join(cand, 'paddle_models')
                if os.path.exists(test_path):
                    models_dir = test_path
                    break

            if models_dir:
                logger.debug(f"Found bundled PaddleOCR models at {models_dir}")

                det_path = os.path.join(models_dir, 'det')
                rec_path = os.path.join(models_dir, 'rec')
                cls_path = os.path.join(models_dir, 'cls')

                if os.path.exists(det_path):
                    kwargs['det_model_dir'] = det_path
                if os.path.exists(rec_path):
                    kwargs['rec_model_dir'] = rec_path
                if os.path.exists(cls_path):
                    kwargs['cls_model_dir'] = cls_path
        except Exception as e:
            logger.error(f"Error checking for bundled models: {e}")

    # Try to initialize with enable_mkldnn first
    try:
        logger.debug(f"Initializing PaddleOCR with kwargs={kwargs}")
        ocr = PaddleOCR(**kwargs)
        logger.debug("PaddleOCR initialized successfully")
        return ocr
    except TypeError:
        # Fallback if the installed version doesn't support enable_mkldnn arg
        if 'enable_mkldnn' in kwargs:
            del kwargs['enable_mkldnn']
        logger.debug("PaddleOCR initialized with fallback (no enable_mkldnn arg)")
        return PaddleOCR(**kwargs)


def _ensure_numpy():
    import numpy as np

    return np


def _as_numpy_image(image: Any):
    np = _ensure_numpy()
    if hasattr(image, "convert"):
        arr = np.array(image.convert("RGB"))
        return arr[:, :, ::-1]
    return np.array(image)


def _ensure_color_bgr(image_arr):
    np = _ensure_numpy()
    if image_arr is None:
        return None
    if len(image_arr.shape) == 2:
        return np.stack([image_arr, image_arr, image_arr], axis=-1)
    if len(image_arr.shape) == 3 and image_arr.shape[2] == 4:
        return image_arr[:, :, :3]
    return image_arr


_OCR_WORKER_TIMEOUT = 180  # seconds; a hung worker must not hang the app


def _ocr_worker_script() -> Optional[str]:
    """Locate ``ocr_worker.py`` on disk, or None when it is missing.

    Source: the worker sits beside this file.  Frozen (PyInstaller): the module
    lives in the PYZ, so ``__file__`` is a fictional path and the worker is
    shipped as a loose data file (see LoOperApp.spec) - searched under
    ``_MEIPASS`` and the exe dir.
    """
    candidates = [
        os.path.join(os.path.dirname(os.path.abspath(__file__)), "ocr_worker.py")
    ]
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        candidates += [
            os.path.join(meipass, "player", "ocr_worker.py"),
            os.path.join(meipass, "LoOper", "player", "ocr_worker.py"),
            os.path.join(meipass, "_internal", "player", "ocr_worker.py"),
        ]
    if getattr(sys, "frozen", False):
        exe_dir = os.path.dirname(os.path.abspath(sys.executable))
        candidates += [
            os.path.join(exe_dir, "player", "ocr_worker.py"),
            os.path.join(exe_dir, "LoOper", "player", "ocr_worker.py"),
        ]
    for cand in candidates:
        try:
            if cand and os.path.isfile(cand):
                return cand
        except Exception:
            continue
    return None


def _ocr_worker_python() -> str:
    """Interpreter that runs the isolated OCR worker.

    Frozen: the app exe itself - its interpreter mode execs a .py argument with
    the bundled torch/paddle.  Source: the project venv python (paddle/torch
    are only tested there; ``sys.executable`` may be a system python when the
    app was launched outside the venv).
    """
    if getattr(sys, "frozen", False):
        return sys.executable
    current = os.path.dirname(os.path.abspath(__file__))
    for _ in range(8):
        for folder in (".venv", "venv", "virtualenv"):
            cand = os.path.join(current, folder, "Scripts", "python.exe")
            if os.path.isfile(cand):
                return cand
        parent = os.path.dirname(current)
        if parent == current:
            break
        current = parent
    return sys.executable


# ── Resident worker (hold API) ──────────────────────────────────────────────
# The paddle model load is the expensive part of every OCR call (seconds of
# torch/paddle import + model init).  The one-shot subprocess pays it per
# call; a HELD chain (free profile at chain start, mid/high lookahead) keeps
# one resident worker with the model loaded between calls instead.  Hold
# semantics mirror laya_client/embedding_server: refcounted, refused below
# the residency budget, the last unhold stops the worker.  Crash isolation
# is unchanged - a native fault kills only the worker; the reader thread
# wakes every waiter with an error and the caller gets an empty result.

#: Prefix every protocol line on stdout carries (see ocr_worker.PROTO_PREFIX).
_PROTO_PREFIX = "__OCR__ "
_RESIDENT_LANG_DEFAULT = "en"
_RESIDENT_READY_TIMEOUT = 90.0     # a cold paddle load can be slow
_RESIDENT_REQUEST_TIMEOUT = 120.0  # a request may still wait out a load
_RESIDENT_STOP_TIMEOUT = 5.0

_RESIDENT_LOCK = threading.Lock()
_RESIDENT_PROC = None              # subprocess.Popen of the resident worker
_RESIDENT_HOLDS = 0
_RESIDENT_STOPPING = False
_RESIDENT_READY = threading.Event()
_RESIDENT_LOAD_MS = 0.0
_RESIDENT_LANG = _RESIDENT_LANG_DEFAULT
_WAITER_LOCK = threading.Lock()
_WAITERS: Dict[Any, "queue.Queue"] = {}
_REQ_SEQ = 0


def _resident_metrics():
    """The shared time/compute recorder, or None when it cannot load."""
    try:
        from AI import engine_metrics
        return engine_metrics
    except Exception:
        return None


def _resident_lang() -> str:
    """Language the resident worker serves (env-tunable, one model at a time)."""
    return _normalize_language_for_paddle(
        os.getenv("LOOPER_OCR_LANG", "").strip() or _RESIDENT_LANG_DEFAULT)


def hold() -> bool:
    """Keep the OCR engine (resident worker + loaded model) until unhold.

    Mirrors ``laya_client.hold()`` / ``embedding_server.hold()``: refused
    when the machine cannot afford it (``AI.engine_residency``), so a small
    box keeps the burst policy (one-shot worker per call).
    """
    global _RESIDENT_HOLDS
    if not ocr_available():
        return False
    try:
        from AI.engine_residency import resident_allowed
        if not resident_allowed():
            return False
    except Exception:
        return False
    with _RESIDENT_LOCK:
        _RESIDENT_HOLDS += 1
    return True


def unhold() -> None:
    """Release one :func:`hold` (idempotent floor at zero).

    The last hold stopping the resident worker is what frees its RAM; the
    next held call respawns it.
    """
    global _RESIDENT_HOLDS
    with _RESIDENT_LOCK:
        if _RESIDENT_HOLDS <= 0:
            return
        _RESIDENT_HOLDS -= 1
        remaining = _RESIDENT_HOLDS
    if remaining == 0:
        _stop_resident()


def held() -> bool:
    """True while a caller is holding the OCR engine resident."""
    with _RESIDENT_LOCK:
        return _RESIDENT_HOLDS > 0


def resident_pid() -> Optional[int]:
    """Pid of the resident worker (None when it is not running)."""
    with _RESIDENT_LOCK:
        proc = _RESIDENT_PROC
    return int(proc.pid) if proc is not None else None


def status() -> str:
    """'ready' (model loaded), 'loading' (worker up), 'down' (no worker),
    'off' (OCR unavailable).  Same vocabulary as ``laya_client.status()``."""
    if not ocr_available():
        return "off"
    with _RESIDENT_LOCK:
        proc = _RESIDENT_PROC
    if proc is None or proc.poll() is not None:
        return "down"
    return "ready" if _RESIDENT_READY.is_set() else "loading"


def ensure_warm(timeout: Optional[float] = None) -> bool:
    """Start the resident worker (when held) and wait until the model is loaded.

    True = ready within *timeout*; False = not ready (or refused).  A worker
    that is still loading keeps loading in the background: the next request
    waits it out, so a timeout here never strands the engine.
    """
    with _RESIDENT_LOCK:
        if _RESIDENT_HOLDS <= 0:
            logger.debug("[ocr] ensure_warm without a hold - refused")
            return False
        proc = _RESIDENT_PROC
        alive = (proc is not None and not _RESIDENT_STOPPING
                 and proc.poll() is None)
    if not ocr_available():
        return False
    if not alive:
        if _spawn_resident() is None:
            return False
    return _RESIDENT_READY.wait(
        _RESIDENT_READY_TIMEOUT if timeout is None else timeout)


def _spawn_resident():
    """Start the resident worker process (idempotent while one is alive)."""
    global _RESIDENT_PROC, _RESIDENT_LOAD_MS, _RESIDENT_LANG, _RESIDENT_STOPPING
    worker = _ocr_worker_script()
    if not worker:
        logger.warning("OCR worker script (ocr_worker.py) not found - OCR disabled")
        return None
    lang = _resident_lang()
    with _RESIDENT_LOCK:
        if (_RESIDENT_PROC is not None and not _RESIDENT_STOPPING
                and _RESIDENT_PROC.poll() is None):
            return _RESIDENT_PROC
        _RESIDENT_READY.clear()
        _RESIDENT_LOAD_MS = 0.0
        _RESIDENT_LANG = lang
        _RESIDENT_STOPPING = False
        try:
            import subprocess
            proc = subprocess.Popen(
                [_ocr_worker_python(), worker, "--serve", lang],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                encoding="utf-8",
                errors="replace",
                creationflags=0x08000000 if os.name == "nt" else 0,  # CREATE_NO_WINDOW
            )
        except Exception as exc:
            logger.warning("OCR resident worker failed to start: %s", exc)
            return None
        _RESIDENT_PROC = proc
    threading.Thread(
        target=_resident_read_loop, args=(proc,),
        name="ocr-resident-reader", daemon=True,
    ).start()
    return proc


def _stop_resident() -> None:
    """Ask the resident worker to exit; kill it if it ignores the request.

    The state is cleared by the reader thread's exit handler (which also
    records the unload); ``_RESIDENT_STOPPING`` keeps concurrent requests
    off a worker that is on its way out.
    """
    global _RESIDENT_STOPPING
    with _RESIDENT_LOCK:
        proc = _RESIDENT_PROC
        if proc is None or _RESIDENT_STOPPING:
            return
        _RESIDENT_STOPPING = True
    try:
        if proc.stdin is not None and proc.poll() is None:
            proc.stdin.write(json.dumps({"cmd": "shutdown"}) + "\n")
            proc.stdin.flush()
    except Exception:
        pass
    try:
        proc.wait(timeout=_RESIDENT_STOP_TIMEOUT)
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass


def _resident_read_loop(proc) -> None:
    """Consume the worker's stdout: protocol lines are dispatched, anything
    else (paddle log noise) is ignored.  EOF = the worker exited."""
    try:
        stream = proc.stdout
        if stream is None:
            return
        for raw in stream:
            line = str(raw or "").strip()
            if line.startswith(_PROTO_PREFIX):
                _dispatch_protocol(line[len(_PROTO_PREFIX):].strip())
    except Exception:
        pass
    finally:
        _on_resident_exit(proc)


def _dispatch_protocol(payload: str) -> None:
    """Parse one ``__OCR__`` line: the ready line arms the wait, responses
    are routed to the request that spawned them."""
    global _RESIDENT_LOAD_MS
    try:
        data = json.loads(payload)
    except Exception:
        return
    if not isinstance(data, dict):
        return
    if data.get("ready"):
        try:
            _RESIDENT_LOAD_MS = float(data.get("load_ms") or 0.0)
        except (TypeError, ValueError):
            _RESIDENT_LOAD_MS = 0.0
        _RESIDENT_READY.set()
        recorder = _resident_metrics()
        if recorder is not None and _RESIDENT_LOAD_MS > 0:
            recorder.record(
                "engine_load",
                engine_code=recorder.engine_code("ocr"),
                ms=round(_RESIDENT_LOAD_MS, 1),
                load_ms=round(_RESIDENT_LOAD_MS, 1))
        logger.debug("[ocr] resident worker ready (model loaded in %.0f ms)",
                     _RESIDENT_LOAD_MS)
        return
    if data.get("ok"):
        # The worker reports its own inference ms: record it so a held
        # chain's OCR calls land in the same recorder as the one-shot path.
        recorder = _resident_metrics()
        if recorder is not None:
            try:
                ms = float(data.get("ms") or 0.0)
            except (TypeError, ValueError):
                ms = 0.0
            if ms > 0:
                recorder.record("forward",
                                engine_code=recorder.engine_code("ocr"),
                                ms=round(ms, 1))
    req_id = data.get("id")
    with _WAITER_LOCK:
        waiter = _WAITERS.get(req_id)
    if waiter is not None:
        waiter.put(data)


def _on_resident_exit(proc) -> None:
    """The resident worker exited (shutdown or crash): wake every waiter,
    record the unload, clear the state when THIS proc was the resident."""
    global _RESIDENT_PROC, _RESIDENT_STOPPING
    with _RESIDENT_LOCK:
        if _RESIDENT_PROC is not proc:
            return  # already replaced or stopped by a newer worker
        _RESIDENT_PROC = None
        _RESIDENT_STOPPING = False
        _RESIDENT_READY.clear()
        code = proc.poll()
    with _WAITER_LOCK:
        waiters = list(_WAITERS.values())
        _WAITERS.clear()
    for waiter in waiters:
        waiter.put({"ok": False, "error": "worker exited (rc=%s)" % code})
    recorder = _resident_metrics()
    if recorder is not None:
        recorder.record("engine_unload",
                        engine_code=recorder.engine_code("ocr"))
    if code not in (0, None):
        logger.warning("OCR resident worker exited with rc=%s - the next "
                       "held call respawns it", code)


def _drop_waiter(req_id) -> None:
    with _WAITER_LOCK:
        _WAITERS.pop(req_id, None)


def _resident_request(image_path: str, min_confidence: float,
                      language: str) -> Optional[List[Dict[str, Any]]]:
    """Run one OCR request on the resident worker.

    Returns the element list, ``[]`` when the worker ran but failed (crash
    isolation - the caller must NOT retry on a fresh process), or ``None``
    when the resident path is unavailable (the caller falls back to the
    one-shot subprocess).
    """
    global _REQ_SEQ
    if not ocr_available():
        return None
    lang = _normalize_language_for_paddle(language)
    with _RESIDENT_LOCK:
        proc = _RESIDENT_PROC
        holds = _RESIDENT_HOLDS
        stopping = _RESIDENT_STOPPING
    if stopping:
        return None
    if proc is None or proc.poll() is not None:
        if holds <= 0:
            return None  # burst policy: no resident worker to use
        # Held but the worker died (crash): respawn once so this call (and
        # the next) can find a warm engine again.
        proc = _spawn_resident()
        if proc is None:
            return None
        if proc.poll() is not None:
            return []
    with _RESIDENT_LOCK:
        resident_lang = _RESIDENT_LANG
    if lang != resident_lang:
        return None  # the resident worker serves ONE language
    with _WAITER_LOCK:
        _REQ_SEQ += 1
        req_id = _REQ_SEQ
        waiter: "queue.Queue" = queue.Queue(maxsize=1)
        _WAITERS[req_id] = waiter
    try:
        proc.stdin.write(json.dumps({
            "cmd": "ocr", "id": req_id, "image": image_path,
            "min_confidence": float(min_confidence),
        }) + "\n")
        proc.stdin.flush()
    except Exception as exc:
        _drop_waiter(req_id)
        logger.warning("[ocr] resident request failed (worker %s): %s",
                       getattr(proc, "pid", "?"), exc)
        return []
    try:
        data = waiter.get(timeout=_RESIDENT_REQUEST_TIMEOUT)
    except queue.Empty:
        data = None
    _drop_waiter(req_id)
    if not isinstance(data, dict):
        logger.warning("[ocr] resident worker timed out after %.0fs - "
                       "returning empty result", _RESIDENT_REQUEST_TIMEOUT)
        return []
    if not data.get("ok"):
        logger.warning("[ocr] resident worker error: %s", data.get("error"))
        return []
    elements = data.get("elements")
    return elements if isinstance(elements, list) else []


def _remove_quiet(path: Optional[str]) -> None:
    if not path:
        return
    try:
        os.remove(path)
    except Exception:
        pass


def _write_tmp_png(image_arr) -> Optional[str]:
    """Write a BGR ndarray to a temp PNG; None when cv2 cannot."""
    try:
        import cv2
        import tempfile
        fd, tmp_img = tempfile.mkstemp(suffix=".png")
        os.close(fd)
        if not cv2.imwrite(tmp_img, image_arr):
            _remove_quiet(tmp_img)
            return None
        return tmp_img
    except Exception as exc:
        logger.warning("OCR temp image write failed: %s", exc)
        return None


def _record_worker_metrics(stderr) -> None:
    """Feed the one-shot worker's self-reported timings into engine_metrics.

    The parent's wall time conflates interpreter startup with the model
    load; the worker knows the split (``__OCR_METRICS__`` on stderr).
    """
    recorder = _resident_metrics()
    if recorder is None:
        return
    try:
        text = (stderr.decode("utf-8", "replace")
                if isinstance(stderr, (bytes, bytearray))
                else str(stderr or ""))
    except Exception:
        return
    for line in text.splitlines():
        line = line.strip()
        if not line.startswith("__OCR_METRICS__"):
            continue
        fields = {}
        for part in line.split()[1:]:
            key, _, value = part.partition("=")
            if key:
                fields[key] = value
        try:
            load_ms = float(fields.get("load_ms", 0) or 0)
            infer_ms = float(fields.get("infer_ms", 0) or 0)
        except (TypeError, ValueError):
            continue
        code = recorder.engine_code("ocr")
        if load_ms > 0:
            recorder.record("engine_load", engine_code=code,
                            ms=round(load_ms, 1), load_ms=round(load_ms, 1))
        if infer_ms > 0:
            recorder.record("forward", engine_code=code,
                            ms=round(infer_ms, 1))


def _ocr_via_subprocess(image_path: str, min_confidence: float,
                        language: str) -> List[Dict[str, Any]]:
    """Run paddle OCR in an isolated one-shot worker process (burst policy).

    Paddle's native inference has crashed the whole app before (WerFault /
    0xc0000005 access violation during OCR - a native fault has no Python
    exception to catch).  In the worker the crash kills only the worker;
    a non-zero exit or timeout yields an empty result and a warning, never
    a dead app.  The worker also pays the model-load cost per call, which
    is the price of crash isolation - a held chain uses the resident
    worker instead (see ``hold()`` / ``ensure_warm()``).
    """
    import subprocess
    import tempfile

    tmp_out = None
    try:
        fd, tmp_out = tempfile.mkstemp(suffix=".json")
        os.close(fd)
        worker = _ocr_worker_script()
        if not worker:
            logger.warning(
                "OCR worker script (ocr_worker.py) not found — OCR disabled"
            )
            return []
        lang = _normalize_language_for_paddle(language)
        proc = subprocess.run(
            [
                _ocr_worker_python(), worker, image_path,
                str(float(min_confidence)), lang, tmp_out,
            ],
            capture_output=True,
            timeout=_OCR_WORKER_TIMEOUT,
            creationflags=0x08000000 if os.name == "nt" else 0,  # CREATE_NO_WINDOW
        )
        _record_worker_metrics(proc.stderr)
        if proc.returncode != 0:
            _err = proc.stderr.decode("utf-8", "replace")[:300]
            logger.warning(
                "OCR worker crashed (rc=%s) — returning empty result%s",
                proc.returncode, f": {_err}" if _err else "",
            )
            return []
        with open(tmp_out, "r", encoding="utf-8") as f:
            data = json.load(f)
        if data.get("error"):
            logger.warning("OCR worker reported an error: %s", data["error"])
        return data.get("elements") or []
    except subprocess.TimeoutExpired:
        logger.warning(
            "OCR worker timed out after %ds — returning empty result",
            _OCR_WORKER_TIMEOUT,
        )
        return []
    except Exception as exc:
        logger.warning("OCR subprocess failed: %s", exc)
        return []
    finally:
        _remove_quiet(tmp_out)


def extract_text_elements(image: Any, min_confidence: float = 0.6, language: str = "eng") -> List[Dict[str, Any]]:
    if not ocr_available():
        return []

    engine = ocr_engine()
    if engine == "paddle":
        # Resident worker first: a held chain (free profile at chain start,
        # mid/high lookahead) keeps the paddle model loaded between calls,
        # so an OCR node never pays the cold load.  The one-shot isolated
        # subprocess stays the burst-policy fallback - and crash isolation
        # is unchanged in both paths.
        image_arr = _ensure_color_bgr(_as_numpy_image(image))
        if image_arr is None:
            return []
        tmp_img = _write_tmp_png(image_arr)
        if not tmp_img:
            return []
        try:
            resident = _resident_request(tmp_img, min_confidence, language)
            if resident is not None:
                return resident
            return _ocr_via_subprocess(tmp_img, min_confidence, language)
        finally:
            _remove_quiet(tmp_img)

    return []


def extract_text(image: Any, min_confidence: float = 0.0, language: str = "eng") -> str:
    elements = extract_text_elements(image=image, min_confidence=min_confidence, language=language)
    if not elements:
        return ""
    return "\n".join([e["text"] for e in elements if e.get("text")])


def extract_text_elements_from_image_path(image_path: str, min_confidence: float = 0.6, language: str = "eng"):
    try:
        from PIL import Image
    except Exception:
        return []

    try:
        image = Image.open(image_path)
    except Exception:
        return []

    return extract_text_elements(image=image, min_confidence=min_confidence, language=language)