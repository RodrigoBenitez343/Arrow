"""gpu_probe.py -- can THIS llama.cpp binary use a GPU on THIS machine?

The app is CPU-first: an engine asks for ``--gpu-layers 0`` and stays on the
CPU unless a device is really usable.  The question is put to the BINARY
(``llama-server --list-devices``), never to a vendor guess or a driver query:
that one list covers CUDA, Vulkan, ROCm and Metal, reports FREE VRAM per
device, and prints nothing when the build has no GPU backend.  So a build that
ships a CUDA backend (``ggml-cuda.dll`` beside the exe) needs no code change
here -- its device is simply named ``CUDA0`` and outranks Vulkan.

``LOOPER_GPU=0|off|false|no|cpu`` forces the CPU path (broken driver, A/B a
slowdown, or a machine where a Vulkan device exists but misbehaves).
"""

import logging
import os
import re
import subprocess
import time

log = logging.getLogger(__name__)

# "  Vulkan1: NVIDIA GeForce RTX 3090 (24540 MiB, 23771 MiB free)"
_DEVICE_RE = re.compile(
    r"^\s{2,}(?P<name>\S+):\s+(?P<desc>.+?)\s+"
    r"\((?P<total>\d+)\s*MiB,\s*(?P<free>\d+)\s*MiB free\)"
)
# Same name + 2 MiB of slack, so a probe that reports both a CUDA and a Vulkan
# handle for one card collapses into the faster backend instead of two devices.
_BACKEND_RANK = {"CUDA": 0, "Vulkan": 1, "ROCM": 1, "HIP": 1, "Metal": 1,
                 "SYCL": 2, "OpenCL": 2, "MUSA": 2}
_CACHE = {}          # exe -> (mtime, deadline, devices)
_TTL = 30.0          # free VRAM moves as other apps load
_MIN_FREE_MIB = 2048  # a nearly-full device is not a usable target


def disabled() -> bool:
    """True when the user/environment asked for the CPU path."""
    raw = (os.getenv("LOOPER_GPU", "") or "").strip().lower()
    return raw in ("0", "off", "false", "no", "cpu", "none")


def parse(text: str):
    """GPU devices in ``--list-devices`` output.

    Returns ``[{"name", "desc", "backend", "total_mib", "free_mib"}]``.
    One-shot ``llama-mtmd-cli`` style output is accepted too (same format).
    """
    found = {}
    for line in (text or "").splitlines():
        m = _DEVICE_RE.match(line)
        if not m:
            continue
        name = m.group("name")
        backend = re.sub(r"[\d:].*$", "", name).upper() or "GPU"
        found.setdefault(name, {
            "name": name,
            "desc": m.group("desc").strip(),
            "backend": backend,
            "total_mib": int(m.group("total")),
            "free_mib": int(m.group("free")),
        })
    return list(found.values())


def devices(exe: str, ttl: float = _TTL):
    """Devices the binary at *exe* can actually offload to ([] = CPU only)."""
    if not exe or not os.path.exists(exe) or disabled():
        return []
    try:
        mtime = os.path.getmtime(exe)
    except OSError:
        return []
    cached = _CACHE.get(exe)
    if cached and cached[0] == mtime and cached[1] > time.time():
        return cached[2]

    kwargs = {}
    if os.name == "nt":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
    try:
        out = subprocess.run(
            [exe, "--list-devices"],
            capture_output=True, text=True, timeout=30, **kwargs,
        )
        found = parse((out.stdout or "") + "\n" + (out.stderr or ""))
    except Exception as exc:  # noqa: BLE001 - a probe never breaks a start
        log.debug("device probe failed for %s: %s", exe, exc)
        found = []
    _CACHE[exe] = (mtime, time.time() + ttl, found)
    return found


def pick(exe: str, min_free_mib: int = _MIN_FREE_MIB):
    """The device worth offloading to: CUDA over Vulkan, then most free VRAM.

    Same-card duplicates (one device, one CUDA + one Vulkan handle) are
    collapsed into the faster backend first.
    """
    usable = [d for d in devices(exe) if d["free_mib"] >= min_free_mib]
    if not usable:
        return None
    # Collapse same-card duplicates: keep the faster backend per card.
    by_card = {}
    for d in usable:
        key = (d.get("desc") or "").strip().lower()
        cur = by_card.get(key)
        if cur is None:
            by_card[key] = d
            continue
        if _BACKEND_RANK.get(d["backend"], 9) < _BACKEND_RANK.get(cur["backend"], 9):
            by_card[key] = d
    usable = list(by_card.values())
    usable.sort(key=lambda d: (_BACKEND_RANK.get(d["backend"], 9), -d["free_mib"]))
    return usable[0]


def plan(model_path: str, exe: str, reserve_ratio: float = 0.25,
         overhead_mib: int = 512):
    """``(layers, device_name)`` for *model_path*; ``(0, "")`` = stay on CPU.

    ``reserve_ratio`` keeps a quarter of free VRAM for the KV cache and the
    compute buffers -- the server allocates those on the device too, and a
    fully packed heap is the measured ``ErrorOutOfDeviceMemory`` at load.
    """
    if disabled():
        return 0, ""
    device = pick(exe)
    if device is None:
        return 0, ""
    try:
        model_mib = os.path.getsize(model_path) / (1024.0 * 1024.0)
    except OSError:
        return 0, ""
    if model_mib <= 0:
        return 0, ""

    budget = device["free_mib"] * (1.0 - reserve_ratio) - overhead_mib
    need = model_mib * 1.05  # GGUF file size + loader padding
    if budget <= 0:
        return 0, ""
    if need <= budget:
        layers = 999  # llama.cpp clamps to n_layer + 1 = every layer
    else:
        n_layer = layer_count(model_path)
        layers = int(n_layer * (budget / need)) if n_layer else 0
        layers = max(0, min(layers, n_layer - 1))
    if layers <= 0:
        log.info("GPU %s present but %.0f MiB model does not fit %.0f MiB - CPU",
                 device["name"], model_mib, budget)
        return 0, ""
    return layers, device["name"]


def layer_count(model_path: str) -> int:
    """Transformer blocks in the GGUF, 0 when the metadata cannot be read."""
    try:
        from AI.gguf_model_info import read_model_block_count
        return int(read_model_block_count(model_path) or 0)
    except Exception:  # noqa: BLE001 - only used to split a partial offload
        return 0


def describe(exe: str) -> str:
    """One log line: what the binary offers, or that it offers nothing."""
    found = devices(exe)
    if not found:
        return "no GPU backend/device (CPU)"
    return "; ".join(
        "%s %s (%d MiB free)" % (d["name"], d["desc"], d["free_mib"]) for d in found
    )
