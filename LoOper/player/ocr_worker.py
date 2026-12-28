"""OCR worker subprocess — paddle inference runs HERE, isolated from the app.

A native paddle crash (WerFault / 0xc0000005 access violation during OCR
inference) used to kill the whole app: paddle runs in-process and a native
fault has no Python exception to catch.  In this worker the crash kills only
this process; the parent OCR caller detects the non-zero exit (or timeout)
and falls back to an empty result — the app survives.

Two modes:

  one-shot  ``python ocr_worker.py <image> <min_confidence> <lang> <out>``
            Load the model, run ONE image, write the JSON result, exit.
            This is the burst policy: every call pays the full model load.
            The worker reports its own load/inference split on stderr
            (``__OCR_METRICS__``) so the parent's recorder is not left
            guessing from wall time.

  resident  ``python ocr_worker.py --serve <lang>``
            Load the model ONCE, then serve OCR requests from stdin until
            shutdown — the held-engine path (chain-start preload / mid-high
            lookahead).  Protocol: the parent writes one JSON object per
            line; the worker answers one JSON line per request on stdout,
            prefixed with ``__OCR__ `` so paddle's own log noise on stdout
            can never be mistaken for a protocol message.  A
            ``{"ready": true, "load_ms": x}`` line is emitted once the
            model is loaded.

The JSON result format (both modes): {"elements": [{"text", "confidence",
"box", "center"}]}.
"""

import json
import os
import sys

# Make the LoOper package importable when run as a bare script.
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

# Force-disable MKLDNN before paddle loads (OneDnnContext native errors).
os.environ["FLAGS_use_mkldnn"] = "0"
os.environ["FLAGS_enable_mkldnn"] = "0"
os.environ.setdefault("KMP_DUPLICATE_LIB_OK", "TRUE")

# Load torch FIRST, before any wheel that bundles its own older msvcp140.dll
# (opencv ships one in cv2/, paddle ships one in paddle/libs/).  If one of
# those loads before torch, torch's shm.dll binds to the OLDER runtime and
# dies with WinError 127 ("procedure could not be found") — the exact
# failure seen when the worker imported cv2 before paddle.  Loading torch
# first lets it bind the matching runtime from torch/lib.
import torch  # noqa: F401  (intentional DLL preload)

#: Prefix every protocol line on stdout carries, so paddle log noise (which
#: the parent ignores) can never be mistaken for a worker message.
PROTO_PREFIX = "__OCR__ "


def _write_fd(fd: int, text: str) -> None:
    """Write text to a REAL file descriptor, bypassing the logging bridge.

    ``logging_setup._StdoutBridge`` wraps sys.stdout/sys.stderr and renders
    every line through the rich console (box characters, logging pipeline),
    so a protocol line written through them never reaches the parent's pipe
    intact.  os.write goes straight to the fd the parent gave us.
    """
    data = text.encode("utf-8", "replace")
    try:
        while data:
            written = os.write(fd, data)
            data = data[written:]
    except Exception:
        pass


def _emit(obj: dict) -> None:
    """Write one protocol line to stdout (fd 1; best effort)."""
    _write_fd(1, PROTO_PREFIX + json.dumps(obj) + "\n")


def _suppress_paddle_logs() -> None:
    """Keep paddle's own chatter off the protocol channel as much as possible.

    The ``__OCR__ `` prefix already makes the parent ignore foreign stdout
    lines; this just reduces the python-level noise.  NOTE: do NOT set the
    native GLOG variables here (``GLOG_minloglevel`` / ``GLOG_logtostderr``)
    - paddle's native init on this build is sensitive to them (observed:
    silent process exit in-process, hang when spawned as a worker); the
    prefix filter + the fd-level ``_write_fd`` are the noise protection.
    """
    try:
        import logging
        for name in ("paddle", "paddleocr"):
            logging.getLogger(name).setLevel(logging.ERROR)
    except Exception:
        pass


def _element(text: str, score: float, box) -> dict:
    xs = [p[0] for p in box] if box else []
    ys = [p[1] for p in box] if box else []
    center = (0, 0)
    if xs and ys:
        center = (sum(xs) / len(xs), sum(ys) / len(ys))
    return {"text": str(text), "confidence": float(score), "box": box, "center": center}


def _elements_from_result(result, min_conf: float) -> list:
    """PaddleOCR 2.x list-of-lists or PaddleX dict -> filtered element list.

    PaddleOCR 2.x: result = [ [ [box4x2], (text, conf) ], ... ] (batch 1).
    PaddleX dict format: {"rec_texts": [...], "rec_scores": [...], "rec_polys": [...]}.
    """
    if not result:
        return []
    flat = result
    if (isinstance(result, list) and len(result) > 0
            and isinstance(result[0], list) and len(result[0]) > 0
            and isinstance(result[0][0], list)):
        flat = result[0]

    elements = []
    for line in flat or []:
        if not line:
            continue
        if isinstance(line, dict):
            rec_texts = line.get("rec_texts") or []
            rec_scores = line.get("rec_scores") or []
            rec_polys = line.get("rec_polys") or []
            for i, text in enumerate(rec_texts):
                if not text:
                    continue
                score = rec_scores[i] if i < len(rec_scores) else 0.0
                if float(score) < min_conf:
                    continue
                poly = rec_polys[i] if i < len(rec_polys) else None
                if poly is None:
                    continue
                box = poly.tolist() if hasattr(poly, "tolist") else poly
                elements.append(_element(text, float(score), box))
            continue
        try:
            box, pair = line[0], line[1]
            text, score = pair[0], float(pair[1])
        except Exception:
            continue
        if not text or score < min_conf:
            continue
        elements.append(_element(text, score, box))
    return elements


def _write_out(out_path: str, elements: list) -> None:
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump({"elements": elements}, f)


def _main() -> None:
    """One-shot mode: one image, one result file, exit (burst policy)."""
    image_path, min_conf, lang, out_path = (
        sys.argv[1], float(sys.argv[2]), sys.argv[3], sys.argv[4],
    )
    import time

    import cv2
    image = cv2.imread(image_path)
    if image is None:
        _write_out(out_path, [])
        return

    from player.ocr_engine import _get_paddle_ocr  # reuse the bundled-model loader
    started = time.perf_counter()
    ocr = _get_paddle_ocr(lang)
    load_ms = round((time.perf_counter() - started) * 1000.0, 1)

    started = time.perf_counter()
    result = ocr.ocr(image)
    infer_ms = round((time.perf_counter() - started) * 1000.0, 1)

    elements = _elements_from_result(result, min_conf)
    _write_out(out_path, elements)
    # Self-reported timings for the parent's engine_metrics record: the
    # parent's wall time conflates interpreter startup with the model load,
    # so the worker reports the split it knows.  Straight to fd 2 - the
    # logging bridge would render it into the stdout pipe instead.
    _write_fd(2, "__OCR_METRICS__ load_ms=%.1f infer_ms=%.1f\n"
              % (load_ms, infer_ms))


def _serve(lang: str) -> None:
    """Resident mode: load the model ONCE, serve requests from stdin.

    Request:  {"cmd": "ocr", "id": n, "image": path, "min_confidence": f}
              {"cmd": "shutdown"}
    Answer:   {"ready": true, "load_ms": x}                    (once, loaded)
              {"id": n, "ok": true, "ms": x, "count": k, "elements": [...]}
              {"id": n, "ok": false, "error": "..."}
    """
    import time

    _suppress_paddle_logs()
    import cv2  # noqa: F401  (DLL order: torch first, then cv2, then paddle)

    from player.ocr_engine import _get_paddle_ocr
    started = time.perf_counter()
    ocr = _get_paddle_ocr(lang)
    load_ms = round((time.perf_counter() - started) * 1000.0, 1)
    _emit({"ready": True, "load_ms": load_ms})

    # readline() (not "for raw in sys.stdin"): a pipe must deliver each
    # request line the moment it is written, never via a read-ahead buffer.
    while True:
        raw = sys.stdin.readline()
        if not raw:
            break  # EOF: the parent closed the pipe (or died)
        line = raw.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except Exception:
            continue
        if not isinstance(req, dict):
            continue
        cmd = str(req.get("cmd") or "")
        if cmd == "shutdown":
            break
        if cmd != "ocr":
            continue
        req_id = req.get("id")
        started = time.perf_counter()
        try:
            image = cv2.imread(str(req.get("image") or ""))
            elements = []
            if image is not None:
                min_conf = float(req.get("min_confidence", 0.6))
                result = ocr.ocr(image)
                elements = _elements_from_result(result, min_conf)
            ms = round((time.perf_counter() - started) * 1000.0, 1)
            _emit({"id": req_id, "ok": True, "ms": ms,
                   "count": len(elements), "elements": elements})
        except Exception as exc:
            _emit({"id": req_id, "ok": False, "error": str(exc)[:300]})


if __name__ == "__main__":
    try:
        if len(sys.argv) >= 3 and sys.argv[1] == "--serve":
            _serve(sys.argv[2])
        else:
            _main()
    except Exception as exc:
        # Never crash silently: write the failure so the parent can log it
        # (fd 2 directly - the logging bridge would swallow the line).
        _write_fd(2, f"OCR worker error: {exc}\n")
        try:
            if len(sys.argv) >= 5:
                with open(sys.argv[4], "w", encoding="utf-8") as f:
                    json.dump({"elements": [], "error": str(exc)}, f)
        except Exception:
            pass