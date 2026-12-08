"""The compute pool, app side (Phase 1: introductions only).

What this module does: measure what THIS machine can offer (cores, RAM, GPU,
bundled GGUFs) and hand that to the background release peer, which carries it
to the other machines over the swarm socket it already holds (see
``release_peer/lib/pool.js``).  The peer's heartbeat broadcasts the result and
the AI Settings tab renders it.

What it does NOT do: route any work.  Task dispatch is the next phase; nothing
here sends a prompt anywhere.

Nothing on this path raises to the caller: a pool that cannot be announced is
a status line in a dialog, never a broken app.
"""

import json
import logging
import os
import platform
import re
import subprocess
import time

logger = logging.getLogger(__name__)

# The probe runs once per window: nvidia-smi on a machine without a GPU fails
# instantly but not for free, and the dialog asks for a snapshot every 2 s.
_GPU_TTL_S = 300.0
_GPU_CACHE = {"at": 0.0, "value": None}

_NO_WINDOW = 0x08000000 if os.name == "nt" else 0


def _config_path():
    """The one config file the AI settings dialog also writes."""
    try:
        from AI.config_loader import get_config_path
        return get_config_path()
    except Exception:
        return ""


def enabled():
    """Whether this machine announces its capacity (default: yes)."""
    path = _config_path()
    try:
        with open(path, "r", encoding="utf-8") as fh:
            value = json.load(fh).get("POOL_ENABLED")
    except Exception:
        return True
    if value is None:
        return True
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in ("true", "1", "yes", "on")


def set_enabled(flag):
    """Persist the sharing toggle next to the other AI settings."""
    path = _config_path()
    if not path:
        return bool(flag)
    try:
        with open(path, "r", encoding="utf-8") as fh:
            config = json.load(fh)
    except Exception:
        config = {}
    config["POOL_ENABLED"] = "true" if flag else "false"
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(config, fh, indent=2)
    except Exception as exc:
        logger.warning("pool: could not save POOL_ENABLED: %s", exc)
    return bool(flag)


def _gpu():
    """``{name, mb}`` for the first NVIDIA GPU, or None. Never raises."""
    now = time.time()
    if now - _GPU_CACHE["at"] < _GPU_TTL_S:
        return _GPU_CACHE["value"]
    value = None
    try:
        out = subprocess.run(
            ["nvidia-smi", "--query-gpu=name,memory.total",
             "--format=csv,noheader"],
            capture_output=True, text=True, timeout=2.0,
            creationflags=_NO_WINDOW,
        )
        first = (out.stdout or "").strip().splitlines()[0]
        name, _, memory = first.partition(",")
        value = {"name": name.strip() or "gpu",
                 "mb": int(re.sub(r"[^0-9]", "", memory) or 0)}
    except Exception:
        value = None
    _GPU_CACHE.update({"at": now, "value": value})
    return value


def capacity():
    """What this machine would contribute to the pool right now."""
    cores, ram_mb = 0, 0
    try:
        import psutil
        cores = int(psutil.cpu_count(logical=True) or 0)
        ram_mb = int(psutil.virtual_memory().total // (1024 * 1024))
    except Exception:
        pass
    models = []
    try:
        from AI.config_loader import llamacpp_models
        models = llamacpp_models()
    except Exception:
        pass
    version = ""
    try:
        from updater import APP_VERSION
        version = str(APP_VERSION or "")
    except Exception:
        pass
    return {
        "cores": cores,
        "ramMb": ram_mb,
        "gpu": _gpu(),
        # Names only: the peer exchanges what it HOLDS, never the bytes.
        "models": models,
        "engine": "llamacpp",
        "platform": platform.system().lower() or "",
        "arch": platform.machine().lower() or "",
        "version": version,
    }


def configure(peer, flag=None):
    """Tell a live peer what to announce. Returns its answer, or None."""
    if peer is None:
        return None
    announce = enabled() if flag is None else bool(flag)
    try:
        return peer.set_pool(announce, capacity())
    except Exception as exc:
        logger.debug("pool: announce failed: %s", exc)
        return None


def snapshot():
    """The last state the peer broadcast: ``{enabled, self, peers, totals}``.

    A cached dict read - never opens a socket, so a 2 s UI timer may call it.
    """
    try:
        from updater import pool_state
        return pool_state()
    except Exception:
        return {}
