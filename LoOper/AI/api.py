import atexit
import base64
import functools
import json
import logging
import os
import re
import subprocess
import sys
import time
from typing import Any, Dict, List, Optional, Tuple, Union

import requests
import uvicorn
from fastapi import BackgroundTasks, FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import StreamingResponse
from pydantic import BaseModel

# Ensure project root is in sys.path so 'from AI.xxx' imports work
# When api.py runs as a subprocess, sys.path[0] is the AI/ directory
# but we need LoOper/ (the parent) to resolve AI.config_loader etc.
_api_dir = os.path.dirname(os.path.abspath(__file__))
_project_root = os.path.dirname(_api_dir)
if _project_root not in sys.path:
    sys.path.insert(0, _project_root)

# Unified telemetry: records propagate to the root dispatch (see
# logging_setup.py).  When api.py runs as its own subprocess it installs the
# dispatch with the parent's session id (ARROW_SESSION_ID), so API logs join
# the same session md instead of a separate file.
_api_logger = logging.getLogger("api.llamacpp")
_api_logger.setLevel(logging.DEBUG)
try:
    from logging_setup import setup_logging, uvicorn_log_config

    setup_logging()
except Exception:
    pass


_RE_CHAT_CONTROL = re.compile(
    r"""
    (?: <\|im_end\|>
      | <\|im_start\|>
      | </s>
      | <\|endoftext\|>
      | <\|eot_id\|>
      | <\|end\|>
    )
    \s*
    $
    """,
    re.VERBOSE,
)


def _sanitize_llamacpp_response(text: str) -> str:
    if not text:
        return text
    prev = None
    result = text
    while result != prev:
        prev = result
        result = _RE_CHAT_CONTROL.sub("", result).rstrip()
    return result


def _subprocess_no_window_kwargs():
    if os.name != "nt":
        return {}
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
    startupinfo = subprocess.STARTUPINFO()
    startupinfo.dwFlags |= getattr(subprocess, "STARTF_USESHOWWINDOW", 1)
    startupinfo.wShowWindow = getattr(subprocess, "SW_HIDE", 0)
    return {"creationflags": creationflags, "startupinfo": startupinfo}


# Use absolute package imports instead of path hacking
# OllamaEngine (optional — depends on aiohttp, psutil)
try:
    from AI.ollama_engine import OllamaEngine
except ImportError:
    try:
        from ollama_engine import OllamaEngine
    except ImportError:
        print("[WARNING] OllamaEngine not available (missing deps)")
        OllamaEngine = None

# Import llama.cpp engine (optional, graceful fallback)
try:
    from AI.llama_cpp_engine import LlamaCppEngine
    from AI.llama_cpp_engine import LlamaCppManager as llama_cpp_manager
    from AI.llama_cpp_engine import LLAMA_BIN_NAMES, pid_image_name
    from AI.llama_cpp_engine import reap_orphan_llama_servers
except ImportError:
    try:
        from llama_cpp_engine import LlamaCppEngine
        from llama_cpp_engine import LlamaCppManager as llama_cpp_manager
        from llama_cpp_engine import LLAMA_BIN_NAMES, pid_image_name
        from llama_cpp_engine import reap_orphan_llama_servers
    except ImportError:
        # llama.cpp not available, create stub classes
        print("[WARNING] llama.cpp engine not available, using stub")
        LLAMA_BIN_NAMES = set()

        def pid_image_name(pid: int) -> str:
            return ""

        def reap_orphan_llama_servers(logger=None) -> int:
            return 0

        class LlamaCppEngine:
            def __init__(self, config=None):
                self.config = config or {}
                self.model_path = (config or {}).get("model_path", "")
                self.is_running = False
                self.server_url = "http://127.0.0.1:8081"

            def start_server(self, blocking=False):
                return False

            def stop_server(self):
                pass

            def generate(self, *args, **kwargs):
                return {"error": "llama.cpp not available", "response": ""}

            def chat(self, *args, **kwargs):
                return {"error": "llama.cpp not available", "response": ""}

            def get_server_info(self):
                return {"status": "not_available"}

        class llama_cpp_manager:
            @staticmethod
            def create_engine(*args, **kwargs):
                return None

            @staticmethod
            def get_engine(*args, **kwargs):
                return None

            @staticmethod
            def stop_all():
                pass


import asyncio
import threading
from typing import Set

# Serializes the WHOLE llama.cpp engine lifecycle: every entry point that
# ensures (stop/start/reinit), generates, or schedules the model unload takes
# this lock, plus the background unloader itself.  The architecture is strictly
# sequential load -> use -> unload — a reinit can never interleave with an
# in-flight generation, and the unloader can never stop a server a running
# request still needs.  Without it, concurrent bursts made model instances race
# each other and blew the RAM budget (see the lifecycle section below).
_LLAMACPP_LIFECYCLE_LOCK = threading.RLock()


def _engine_locked(fn):
    """Acquire the engine lifecycle lock for the whole coroutine.

    Serializes ensure -> generate -> unload-scheduling against the background
    unloader and against the other engine entry points (/llamacpp/start,
    /llamacpp/stop, /llamacpp/status, node /llamacpp/generate calls).
    """

    @functools.wraps(fn)
    async def _wrapper(*args, **kwargs):
        with _LLAMACPP_LIFECYCLE_LOCK:
            return await fn(*args, **kwargs)

    return _wrapper


app = FastAPI(
    title="Arrow API Gateway",
    description="Local API gateway — the bundled llama.cpp engine is the "
                "default; Ollama and BYOK providers are routable targets",
    version="1.0.0",
)

# Configure CORS
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


# Ollama server configuration - use environment variables
def get_ollama_base_url():
    """Get Ollama base URL from environment variables"""
    ollama_host = os.getenv("OLLAMA_HOST", "127.0.0.1")
    ollama_port = os.getenv("OLLAMA_PORT", "11434")
    return f"http://{ollama_host}:{ollama_port}".rstrip("/")


OLLAMA_BASE_URL = get_ollama_base_url()

# Vision model detection
VISION_MODELS = [
    "llava",
    "bakllava",
    "moondream",
    "llava-llama3",
    "llava-phi3",
    "minicpm-v",
]

VISION_CAPABLE_CACHE: Dict[str, bool] = {}

# --- Model bootstrap and auto-pull helpers ---
HARDCODED_REQUIRED_EMBED_MODELS: List[str] = []
HARDCODED_REQUIRED_LLM_MODELS: List[str] = []
HARDCODED_REQUIRED_VISION_MODELS: List[str] = []


def _list_ollama_models() -> Set[str]:
    try:
        resp = requests.get(f"{get_ollama_base_url()}/api/tags")
        resp.raise_for_status()
        data = resp.json()
        names = set()
        models = data.get("models") if isinstance(data, dict) else data
        if isinstance(models, list):
            for m in models:
                n = m.get("name") if isinstance(m, dict) else str(m)
                if n:
                    names.add(n)
        return names
    except Exception:
        return set()


def _pull_ollama_model(model_name: str) -> bool:
    try:
        print(f"[BOOTSTRAP] Pulling model '{model_name}' from Ollama registry...")
        r = requests.post(
            f"{get_ollama_base_url()}/api/pull", json={"name": model_name}, stream=True
        )
        if r.status_code != 200:
            # Some older servers only accept GET with params
            r = requests.get(
                f"{get_ollama_base_url()}/api/pull",
                params={"name": model_name},
                stream=True,
            )
        if r.status_code != 200:
            print(
                f"[BOOTSTRAP] Failed to start pull for '{model_name}': {r.status_code}"
            )
            return False
        # Stream progress (non-critical)
        try:
            for line in r.iter_lines():
                if not line:
                    continue
                try:
                    msg = json.loads(line.decode())
                    status = msg.get("status") or msg.get("detail")
                    if status:
                        print(f"[BOOTSTRAP] {model_name}: {status}")
                except Exception:
                    pass
        except Exception:
            pass
        # Verify availability
        names = _list_ollama_models()
        present = any(
            n.startswith(model_name) or model_name.startswith(n) for n in names
        )
        if present:
            print(f"[BOOTSTRAP] Model '{model_name}' available.")
            return True
        print(f"[BOOTSTRAP] Model '{model_name}' not listed after pull; continuing.")
        return True
    except Exception as e:
        print(f"[BOOTSTRAP] Exception pulling '{model_name}': {e}")
        return False


def ensure_model_present(model_name: str) -> None:
    if not model_name:
        return
    names = _list_ollama_models()
    present = any(n.startswith(model_name) or model_name.startswith(n) for n in names)
    if present:
        return
    _pull_ollama_model(model_name)


def _parse_required_models_env(var_name: str, defaults: List[str]) -> List[str]:
    raw = os.getenv(var_name)
    if not raw:
        return defaults
    parts = [p.strip() for p in raw.split(",") if p.strip()]
    return parts or defaults


def _collect_required_models() -> List[str]:
    all_required: List[str] = []
    all_required.extend(HARDCODED_REQUIRED_EMBED_MODELS)
    all_required.extend(HARDCODED_REQUIRED_LLM_MODELS)
    all_required.extend(HARDCODED_REQUIRED_VISION_MODELS)

    seen = set()
    deduped: List[str] = []
    for m in all_required:
        key = (m or "").strip().lower()
        if key and key not in seen:
            seen.add(key)
            deduped.append(m)
    return deduped


# Bootstrap state for health/status endpoints
BOOTSTRAP_STATE: Dict[str, Any] = {
    "in_progress": False,
    "completed": False,
    "required": [],
    "missing": [],
    "errors": [],
}
_BOOTSTRAP_LOCK = threading.Lock()


def _refresh_missing(required: List[str]) -> List[str]:
    names = _list_ollama_models()
    missing: List[str] = []
    for m in required:
        present = any(n.startswith(m) or m.startswith(n) for n in names)
        if not present:
            missing.append(m)
    return missing


def bootstrap_required_models() -> None:
    required = _collect_required_models()
    with _BOOTSTRAP_LOCK:
        BOOTSTRAP_STATE["in_progress"] = True
        BOOTSTRAP_STATE["completed"] = False
        BOOTSTRAP_STATE["required"] = required
        BOOTSTRAP_STATE["missing"] = _refresh_missing(required)
        BOOTSTRAP_STATE["errors"] = []

    if not required:
        with _BOOTSTRAP_LOCK:
            BOOTSTRAP_STATE["in_progress"] = False
            BOOTSTRAP_STATE["completed"] = True
        print("[BOOTSTRAP] No required models configured.")
        return

    print(f"[BOOTSTRAP] Ensuring required models are available: {', '.join(required)}")
    for m in required:
        try:
            ensure_model_present(m)
        except Exception as e:
            print(f"[BOOTSTRAP] Failed ensuring model '{m}': {e}")
            with _BOOTSTRAP_LOCK:
                BOOTSTRAP_STATE["errors"].append(str(e))
        # Update missing after each attempt
        with _BOOTSTRAP_LOCK:
            BOOTSTRAP_STATE["missing"] = _refresh_missing(required)

    with _BOOTSTRAP_LOCK:
        BOOTSTRAP_STATE["in_progress"] = False
        BOOTSTRAP_STATE["completed"] = len(BOOTSTRAP_STATE["missing"]) == 0
    if BOOTSTRAP_STATE["completed"]:
        print("[BOOTSTRAP] All required models are present.")
    else:
        print(
            f"[BOOTSTRAP] Missing models after bootstrap: {', '.join(BOOTSTRAP_STATE['missing'])}"
        )


def _is_vision_model_static(model_name: str) -> bool:
    ml = model_name.lower()
    return any(v in ml for v in VISION_MODELS)


def is_vision_model(model_name: str) -> bool:
    if model_name in VISION_CAPABLE_CACHE:
        return VISION_CAPABLE_CACHE[model_name]
    base = get_ollama_base_url()
    try:
        url = f"{base}/api/show"
        resp = requests.get(url, params={"name": model_name})
        if resp.status_code != 200:
            resp = requests.post(url, json={"name": model_name})
        if resp.status_code == 200:
            data = resp.json() if isinstance(resp.json(), dict) else {}
            template = str(data.get("template", "")).lower()
            modalities = str(data.get("modality", "")).lower()
            model_info = data.get("model") or {}
            if isinstance(model_info, dict):
                m_mod = str(model_info.get("modality", "")).lower()
                if any(x in m_mod for x in ("image", "vision", "multimodal")):
                    VISION_CAPABLE_CACHE[model_name] = True
                    return True
            if any(x in modalities for x in ("image", "vision", "multimodal")):
                VISION_CAPABLE_CACHE[model_name] = True
                return True
            if any(x in template for x in ("image", "images")):
                VISION_CAPABLE_CACHE[model_name] = True
                return True
        result = _is_vision_model_static(model_name)
        VISION_CAPABLE_CACHE[model_name] = result
        return result
    except Exception:
        result = _is_vision_model_static(model_name)
        VISION_CAPABLE_CACHE[model_name] = result
        return result


def process_images(images: List[str]) -> List[str]:
    """Process images from file paths or base64 strings to base64 format"""
    processed_images = []
    

    for i, image in enumerate(images):
        try:
            # Check if it's a file path that exists
            if os.path.exists(image):
                # File path - read and encode to raw base64
                
                with open(image, "rb") as img_file:
                    img_data = img_file.read()
                    base64_img = base64.b64encode(img_data).decode("utf-8")
                    processed_images.append(base64_img)
                    print(
                        f"[DEBUG] Image {i + 1}: Encoded to base64 ({len(base64_img)} chars)"
                    )
            elif image.startswith("data:image/"):
                # Data URL format - extract base64 part
                
                base64_part = image.split(",", 1)[1] if "," in image else image
                processed_images.append(base64_part)
                print(
                    f"[DEBUG] Image {i + 1}: Extracted base64 part ({len(base64_part)} chars)"
                )
            else:
                # Assume it's already raw base64 encoded
                print(
                    f"[DEBUG] Image {i + 1}: Assuming raw base64 ({len(image)} chars)"
                )
                processed_images.append(image)
        except Exception as e:
            print(f"[ERROR] Failed to process image {image}: {str(e)}")
            raise HTTPException(
                status_code=400, detail=f"Failed to process image {image}: {str(e)}"
            )

    print(f"[DEBUG] Successfully processed {len(processed_images)} images ")
    return processed_images


def _cleanup_ollama_runners(target_model: Optional[str] = None):
    try:
        r = requests.get(
            f"{get_ollama_base_url()}/api/ps",
            headers={"Connection": "close"},
            timeout=4,
        )
        if r.status_code != 200:
            try:
                _cleanup_ollama_runners_cli(target_model)
            except Exception:
                pass
            return
        data = r.json()
        items = (
            data.get("models")
            if isinstance(data, dict)
            else (data if isinstance(data, list) else [])
        )
        for m in items if isinstance(items, list) else []:
            pid = m.get("id") if isinstance(m, dict) else None
            name = (m.get("model") or m.get("name")) if isinstance(m, dict) else None

            # Skip target model
            if target_model and name:
                if (
                    name == target_model
                    or name.startswith(target_model + ":")
                    or target_model.startswith(name + ":")
                ):
                    continue

            payload: Dict[str, Any] = {}
            if pid:
                payload["id"] = pid
            if name:
                payload["model"] = name
            if not payload:
                continue
            try:
                requests.post(
                    f"{get_ollama_base_url()}/api/stop",
                    json=payload,
                    headers={"Connection": "close"},
                    timeout=3,
                )
            except Exception:
                pass
        try:
            _cleanup_ollama_runners_cli(target_model)
        except Exception:
            pass
    except Exception:
        pass


def _cleanup_ollama_runners_cli(target_model: Optional[str] = None) -> bool:
    try:

        def _find_ollama_bin() -> List[str]:
            cands: List[str] = []
            for k in ("OLLAMA_BIN", "OLLAMA_EXE"):
                v = os.getenv(k)
                if v:
                    cands.append(v)
            try:
                la = os.getenv("LOCALAPPDATA")
                if la:
                    p = os.path.join(la, "Programs", "Ollama", "ollama.exe")
                    cands.append(p)
            except Exception:
                pass
            cands.append(r"C:\\Program Files\\Ollama\\ollama.exe")
            cands.append("ollama")
            return cands

        env = os.environ.copy()
        data = None
        for cmd in _find_ollama_bin():
            try:
                p = subprocess.run(
                    [cmd, "ps", "--json"],
                    capture_output=True,
                    text=True,
                    timeout=4,
                    env=env,
                    **_subprocess_no_window_kwargs(),
                )
                if p.returncode != 0:
                    continue
                out = (p.stdout or "").strip()
                if not out:
                    data = {"models": []}
                    break
                data = json.loads(out)
                break
            except Exception:
                continue
        if data is None:
            return False
        items = (
            data.get("models")
            if isinstance(data, dict)
            else (data if isinstance(data, list) else [])
        )
        if not isinstance(items, list):
            return True
        for m in items:
            name = None
            if isinstance(m, dict):
                name = m.get("model") or m.get("name")
            if not name:
                continue

            # Skip target model
            if target_model:
                if (
                    name == target_model
                    or name.startswith(target_model + ":")
                    or target_model.startswith(name + ":")
                ):
                    continue

            for cmd in _find_ollama_bin():
                try:
                    subprocess.run(
                        [cmd, "stop", name],
                        capture_output=True,
                        text=True,
                        timeout=4,
                        env=env,
                        **_subprocess_no_window_kwargs(),
                    )
                    break
                except Exception:
                    continue
        return True
    except Exception:
        return False


def _list_http():
    try:
        r = requests.get(
            f"{get_ollama_base_url()}/api/ps",
            headers={"Connection": "close"},
            timeout=4,
        )
        if r.status_code != 200:
            return []
        data = r.json()
        items = (
            data.get("models")
            if isinstance(data, dict)
            else (data if isinstance(data, list) else [])
        )
        out = []
        for m in items if isinstance(items, list) else []:
            name = (m.get("model") or m.get("name")) if isinstance(m, dict) else None
            mid = m.get("id") if isinstance(m, dict) else None
            if name or mid:
                out.append({"name": name, "id": mid})
        return out
    except Exception:
        return []


def _stop_http(name=None, mid=None):
    try:
        payload = {}
        if name:
            payload["model"] = name
        if mid:
            payload["id"] = mid
        if not payload:
            return False
        requests.post(
            f"{get_ollama_base_url()}/api/stop",
            json=payload,
            headers={"Connection": "close"},
            timeout=10,
        )
        return True
    except Exception:
        return False


def _list_cli():
    try:
        env = os.environ.copy()
        p = subprocess.run(
            ["ollama", "ps", "--json"],
            capture_output=True,
            text=True,
            timeout=10,
            env=env,
            **_subprocess_no_window_kwargs(),
        )
        if p.returncode != 0:
            return []
        s = (p.stdout or "").strip()
        if not s:
            return []
        data = json.loads(s)
        items = (
            data.get("models")
            if isinstance(data, dict)
            else (data if isinstance(data, list) else [])
        )
        res = []
        if isinstance(items, list):
            for m in items:
                name = (
                    (m.get("model") or m.get("name")) if isinstance(m, dict) else None
                )
                if name:
                    res.append({"name": name})
        return res
    except Exception:
        return []


def _stop_cli(name):
    try:
        if not name:
            return False
        env = os.environ.copy()
        subprocess.run(
            ["ollama", "stop", name],
            capture_output=True,
            text=True,
            timeout=10,
            env=env,
            **_subprocess_no_window_kwargs(),
        )
        return True
    except Exception:
        return False


def _list_tags():
    try:
        r = requests.get(
            f"{get_ollama_base_url()}/api/tags",
            headers={"Connection": "close"},
            timeout=4,
        )
        if r.status_code != 200:
            return []
        data = r.json()
        models = data.get("models") if isinstance(data, dict) else []
        names = []
        for m in models if isinstance(models, list) else []:
            n = m.get("name") if isinstance(m, dict) else None
            if n:
                names.append(n)
        return names
    except Exception:
        return []


def _candidate_names():
    names = set()
    for x in _list_http():
        if x.get("name"):
            names.add(x.get("name"))
    for x in _list_cli():
        if x.get("name"):
            names.add(x.get("name"))
    for n in _list_tags():
        names.add(n)
    return list(names)


def _cleanup_all_exact(max_passes=3, wait_s=0.5):
    ok = False
    for _ in range(max_passes):
        for r in _list_http():
            _stop_http(r.get("name"), r.get("id"))
        for r in _list_cli():
            _stop_cli(r.get("name"))
        for name in _candidate_names():
            _stop_http(name, None)
            _stop_cli(name)
        time.sleep(wait_s)
        if not _list_http() and not _list_cli():
            ok = True
            break
    return ok


def _cleanup_model_exact(name, max_passes=2, wait_s=0.3):
    ok = False
    for _ in range(max_passes):
        _stop_http(name, None)
        _stop_cli(name)
        time.sleep(wait_s)
        names = [x.get("name") for x in _list_http()] + [
            x.get("name") for x in _list_cli()
        ]
        if name not in names:
            ok = True
            break
    return ok


def _background_cleanup_model(name: str):
    try:
        _cleanup_model_exact(name, max_passes=3, wait_s=0.5)
    except Exception:
        pass


# ── BYOK provider routing ──────────────────────────────────────────────
#
# One logical endpoint, three wire routes (llama.cpp engine / Ollama / BYOK
# providers).  Resolution order for every LLM and embedding route:
#   1. explicit ``provider`` field
#   2. model prefix "provider:model"
#   3. per-capability role (chat / embeddings / vision) from ``byok.json``
#   4. the house default: the BUNDLED llama.cpp engine.  Ollama is one
#      provider among the others — it serves explicit hints, ``ollama:``
#      prefixes, bare tags and roles, never an unnamed request.
# Roles are the cross-device switch: embeddings on the local engine + chat on
# a cloud provider is just roles.embeddings="llamacpp", roles.chat="openai".


def _with(request, **changes):
    """A copy of a pydantic request with fields replaced (v1 + v2 safe)."""
    try:
        return request.model_copy(update=changes)   # pydantic v2
    except AttributeError:
        return request.copy(update=changes)          # pydantic v1


def _role_key_for(request) -> str:
    """Image-bearing requests consult the ``vision`` role, else ``chat``."""
    return "vision" if getattr(request, "images", None) else "chat"


def _split_provider_prefix(model: str) -> Tuple[str, str]:
    """('provider', 'rest') when the model is prefixed with a known id.

    Only known provider ids count, so ``llama3.2:1b`` and Windows GGUF
    paths (``D:\\...gguf``) pass through untouched.
    """
    text = str(model or "")
    if ":" not in text:
        return "", text
    head, rest = text.split(":", 1)
    try:
        from AI import byok
        if byok.is_resolvable_provider_id(head.strip()):
            return head.strip(), rest.strip()
    except Exception:
        pass
    return "", text


def _resolve_provider(explicit, model: str, role_key: str):
    """(provider_id, model) after applying the resolution order.

    The per-capability role is a FALLBACK: it fires only when the request
    names no target at all.  An explicit provider, a ``provider:model``
    prefix, or ANY passed model (a local GGUF path, an Ollama tag, a bare
    name) already picked where this call runs and is never rerouted — a
    node set to a local llama.cpp model must run locally even when the
    chat role points at a cloud provider (measured 2026-10-09: the chat
    role handed a GGUF path to DeepSeek, which rejected it).

    When NOTHING was named the house default is the bundled llama.cpp
    engine (never a server the user has to install first), and a GGUF
    model always is the local engine's — an Ollama tag, hint or role is
    the only way to reach the Ollama wire.
    """
    provider = str(explicit or "").strip()
    text = str(model or "")
    prefix, rest = _split_provider_prefix(text)
    if prefix:
        provider = provider or prefix
        text = rest
    if not provider and not text and role_key:
        try:
            from AI import byok
            role = byok.get_role(byok.load_settings(), role_key) or {}
            pid = str(role.get("provider") or "").strip()
            if pid in (byok.LOCAL_ENGINE, byok.ARROW_NATIVE):
                # The local engine brings its own default model.
                provider = pid
            elif pid:
                name = str(role.get("model") or "").strip() or \
                    byok.resolve_model(pid, "")
                if name:
                    provider, text = pid, name
        except Exception:
            pass
    if not provider:
        if not text:
            # The house default: the bundled engine.  Its configured model
            # (_ensure_llamacpp_engine fills it in) serves an unnamed call.
            provider = "llamacpp"
        elif text.lower().endswith(".gguf"):
            # A GGUF path IS the local engine's model — sending it down the
            # Ollama wire asked Ollama to load a file path as a model tag.
            provider = "llamacpp"
    return provider, text


def _messages_to_prompt(messages, system):
    """Flatten an OpenAI-style message list for non-Ollama providers."""
    instructions = str(system or "")
    parts: List[str] = []
    for m in messages or []:
        if not isinstance(m, dict):
            continue
        content = m.get("content")
        if isinstance(content, list):
            content = " ".join(
                str(p.get("text") or "") for p in content
                if isinstance(p, dict))
        content = str(content or "").strip()
        if not content:
            continue
        if str(m.get("role") or "") == "system" and not instructions:
            instructions = content
        else:
            parts.append(content)
    return instructions, "\n\n".join(parts)


def _byok_generate(request, provider: str, model: str):
    """Non-Ollama BYOK provider generation → the legacy response shape."""
    from AI import byok
    if not byok.is_provider_id(provider):
        raise HTTPException(status_code=400,
                            detail=f"Unknown provider '{provider}'.")
    prompt = str(request.prompt or "")
    instructions = str(request.system or "")
    if request.messages and not prompt:
        instructions, prompt = _messages_to_prompt(request.messages,
                                                   instructions)
    images = None
    if request.images:
        try:
            images = process_images(request.images)
        except Exception as e:
            raise HTTPException(status_code=400,
                                detail=f"Image processing failed: {e}")
    try:
        text = byok.generate_text(provider, model, prompt,
                                  instructions=instructions, images=images)
    except byok.ByokProviderError as e:
        raise HTTPException(status_code=502, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500,
                            detail=f"Provider error: {str(e)}")
    return {
        "response": text,
        "model": byok.resolve_model(provider, model) or model,
        "created_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "done": True,
    }


def _byok_stream_response(request, provider: str, model: str):
    """NDJSON stream in the app's {"text": accumulated} contract."""
    from AI import byok
    if not byok.is_provider_id(provider):
        raise HTTPException(status_code=400,
                            detail=f"Unknown provider '{provider}'.")
    instructions = str(request.system or "")
    prompt = str(request.prompt or "")
    if request.messages and not prompt:
        instructions, prompt = _messages_to_prompt(request.messages,
                                                   instructions)
    try:
        deltas = byok.generate_stream(provider, model, prompt,
                                      instructions=instructions)
        # The provider answers (or rejects the model) on its FIRST chunk, and
        # by then a streaming response is already committed — which is how a
        # "model decommissioned" 400 reached the caller as "no text".  Pull it
        # here so a rejected request is still a real HTTP error with the
        # provider's own words.
        first = next(deltas)
    except StopIteration:
        first = ""
    except byok.ByokProviderError as e:
        raise HTTPException(status_code=502, detail=str(e))

    def _chunks():
        if first:
            yield first
        yield from deltas

    def _iter():
        accumulated = ""
        try:
            for chunk in _chunks():
                accumulated += chunk
                yield json.dumps({"text": accumulated}) + "\n"
        except byok.ByokProviderError as e:
            yield json.dumps({"text": accumulated, "error": str(e)}) + "\n"

    return StreamingResponse(_iter(), media_type="application/x-ndjson")


async def _remote_generate(request, provider: str, model: str,
                           background_tasks: BackgroundTasks):
    """Dispatch a non-default provider from any route."""
    provider = str(provider or "").strip()
    from AI import byok
    if provider == "ollama":
        return await chat_with_model(
            _with(request, provider="ollama", model=model or request.model),
            background_tasks)
    if byok.is_local_engine_id(provider):
        with _LLAMACPP_LIFECYCLE_LOCK:
            return await _llamacpp_generate_impl(
                _with(request, provider=provider,
                      model=model or request.model),
                background_tasks, unload_after=True)
    return _byok_generate(request, provider, model)


async def _remote_embeddings(request, provider: str, model: str):
    """Dispatch /embeddings to the local engine or a BYOK provider."""
    from AI import byok
    provider = str(provider or "").strip()
    inputs = [str(x) for x in (request.inputs or [])]
    if provider == byok.POOL_PROVIDER:
        raise HTTPException(status_code=400,
                            detail="Compute Pool serves embeddings peer-side, not through this path.")
    if byok.is_local_engine_id(provider):
        try:
            from AI.embedding_server import embed_texts as _local_embed_texts
            vectors = _local_embed_texts(inputs)
        except Exception as e:
            raise HTTPException(
                status_code=503,
                detail=f"Local embedding server failed: {e}")
        if not vectors or len(vectors) != len(inputs):
            raise HTTPException(
                status_code=503,
                detail="Local embedding model unavailable (check "
                       "LLAMA_CPP.embedding_model_path).")
        return {"embeddings": vectors}
    if not byok.is_provider_id(provider):
        raise HTTPException(status_code=400,
                            detail=f"Unknown provider '{provider}'.")
    try:
        vectors = byok.embed_texts(provider, model, inputs)
    except byok.ByokProviderError as e:
        raise HTTPException(status_code=502, detail=str(e))
    return {"embeddings": vectors}


# Pydantic models for request/response
class ChatRequest(BaseModel):
    model: str
    provider: Optional[str] = None  # BYOK provider id, "llamacpp", or None
    prompt: Optional[str] = None
    messages: Optional[List[Dict[str, str]]] = None
    stream: bool = False
    temperature: Optional[float] = 0.7
    max_tokens: Optional[int] = None
    system: Optional[str] = None
    images: Optional[List[str]] = None  # List of base64 encoded images or file paths
    raw_completion: Optional[bool] = False  # bypass chat template (probe generation)
    chat_template_kwargs: Optional[Dict[str, object]] = None  # e.g. {"enable_thinking": False}
    cleanup_after: Optional[bool] = True
    # Llama.cpp specific parameters
    use_llamacpp: Optional[bool] = False
    gpu_layers: Optional[int] = None
    threads: Optional[int] = None
    context_size: Optional[int] = None
    kv_type: Optional[str] = None  # KV cache quant type ("q8_0", "f16", ...); None = engine default
    repeat_penalty: Optional[float] = None  # forwarded to llama-server sampling
    # Continuation rounds for a truncated generation: short structured callers
    # (consolidation hooks) send 1 so a rambling small model is not continued
    # for minutes; None keeps the engine default.
    max_rounds: Optional[int] = None
    # Arrow Native (BitNet) stepped build: decompose -> outline -> fill ->
    # evaluate.  None = auto (only when a single pass got truncated), True =
    # always, False = never (single-step data processing).
    stepped: Optional[bool] = None


class ChatResponse(BaseModel):
    response: str
    model: str
    created_at: str
    done: bool


class EmbeddingsRequest(BaseModel):
    model: str
    provider: Optional[str] = None  # BYOK provider id or "llamacpp"
    inputs: List[str]
    # Optional request tuning, kept simple for now
    normalize: Optional[bool] = None
    pooling: Optional[str] = None  # e.g., "mean"
    cleanup_after: Optional[bool] = True


class EmbeddingsResponse(BaseModel):
    embeddings: List[List[float]]


class ModelInfo(BaseModel):
    name: str
    size: int
    digest: str
    modified_at: str


@app.get("/")
async def root():
    """Root endpoint with API information"""
    port = os.getenv("API_PORT", "8000")

    return {
        "message": "Arrow API Gateway",
        "version": "1.0.0",
        "server_info": {
            "host": "localhost",
            "port": port,
            "access_url": f"http://localhost:{port}",
        },
        "environment_variables": {
            "API_PORT": "API server port (default: 8000)",
        },
        "endpoints": {
            "/models": "GET - List available models",
            "/vision-models": "GET - List available vision-enabled models",
            "/chat": "POST - Chat with a model (supports images for vision models)",
            "/generate": "POST - Generate text with a model (supports images for vision models)",
            "/health": "GET - Check Ollama server health",
        },
        "vision_support": {
            "description": "Vision models can process images along with text prompts",
            "supported_formats": ["base64 encoded images", "local file paths"],
            "example_models": [
                "llava",
                "bakllava",
                "moondream",
                "llava-llama3",
                "llava-phi3",
            ],
        },
    }


@app.get("/health")
async def health_check():
    """Check if Ollama server is running"""
    try:
        response = requests.get(f"{get_ollama_base_url()}/api/tags", timeout=5)
        models_status = "running" if response.status_code == 200 else "not responding"
        # Report bootstrap state and missing models
        with _BOOTSTRAP_LOCK:
            bs = {
                "in_progress": BOOTSTRAP_STATE["in_progress"],
                "completed": BOOTSTRAP_STATE["completed"],
                "required": BOOTSTRAP_STATE["required"],
                "missing": BOOTSTRAP_STATE["missing"],
                "errors": BOOTSTRAP_STATE["errors"],
            }
        return {
            "status": "healthy" if response.status_code == 200 else "unhealthy",
            "ollama_server": models_status,
            "models_ready": bs["completed"] and len(bs["missing"]) == 0,
            "bootstrap": bs,
        }
    except requests.exceptions.RequestException as e:
        raise HTTPException(
            status_code=503, detail=f"Ollama server is not accessible: {str(e)}"
        )


def _gguf_model_files():
    """Every ``.gguf`` under the models dir: ``[{'name', 'path', 'size'}]``.

    The local engine's models live on DISK, not in a server, so a model list
    that only asks Ollama and the BYOK providers reports llama.cpp as empty
    while the files sit right there.
    """
    from AI.config_loader import get_models_dir

    models_dir = get_models_dir()
    found = []
    if not os.path.exists(models_dir):
        return found
    for root, _dirs, files in os.walk(models_dir):
        for name in files:
            if not name.endswith(".gguf"):
                continue
            if "mmproj" in name.lower():
                # A vision PROJECTOR, not a model: loading it as one fails.
                continue
            path = os.path.join(root, name)
            found.append({
                # Relative and forward-slashed: that is what a chain stores.
                "name": os.path.relpath(path, models_dir).replace("\\", "/"),
                "path": path,
                "size": os.path.getsize(path),
            })
    return sorted(found, key=lambda entry: entry["name"])


@app.get("/models", response_model=List[ModelInfo])
async def list_models():
    """List locally available models plus configured BYOK provider models.

    BYOK entries carry the ``provider:model`` form the gateway dispatches
    on, so listing them here turns every GUI model dropdown into a
    provider+model selector (the choice routes through the prefix).  The
    llama.cpp GGUFs are listed as their bare file names for the same
    reason: every engine's models come from this one list, and the dialog's
    ``models_for_engine`` keeps each picker to its own provider.
    """
    models: List[ModelInfo] = []
    for entry in _gguf_model_files():
        models.append(ModelInfo(name=entry["name"], size=int(entry["size"]),
                                digest="", modified_at=""))
    ollama_error: Optional[Exception] = None
    try:
        response = requests.get(f"{get_ollama_base_url()}/api/tags", timeout=8)
        response.raise_for_status()

        data = response.json()

        def to_model_info(m: Any) -> ModelInfo:
            if isinstance(m, dict):
                return ModelInfo(
                    name=str(m.get("name", "Unknown")),
                    size=int(m.get("size", 0) or 0),
                    digest=str(m.get("digest", "")),
                    modified_at=str(m.get("modified_at", "")),
                )
            return ModelInfo(name=str(m), size=0, digest="", modified_at="")

        raw_models = data.get("models") if isinstance(data, dict) else data
        if isinstance(raw_models, list):
            for m in raw_models:
                try:
                    models.append(to_model_info(m))
                except Exception:
                    try:
                        name = m.get("name") if isinstance(m, dict) else str(m)
                    except Exception:
                        name = "Unknown"
                    models.append(
                        ModelInfo(name=name, size=0, digest="", modified_at="")
                    )
    except requests.exceptions.RequestException as e:
        # Ollama may be down while cloud providers are configured — keep
        # serving those instead of failing the whole listing.
        ollama_error = e
        _api_logger.info("Ollama unreachable for /models: %s", e)
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Internal server error: {str(e)}")

    try:
        from AI import byok
        byok_names = byok.prefixed_model_names()
    except Exception:
        byok_names = []
    for name in byok_names:
        models.append(ModelInfo(name=name, size=0, digest="", modified_at=""))

    if not models and ollama_error is not None:
        raise HTTPException(
            status_code=503,
            detail=f"Failed to fetch models from Ollama: {str(ollama_error)}",
        )
    return models


@app.post("/chat")
async def chat_with_model(request: ChatRequest, background_tasks: BackgroundTasks):
    """Chat with a model.

    Named targets (explicit ``provider`` field, a ``provider:model`` prefix,
    the configured role) are dispatched to the BYOK runtime or the local
    llama.cpp engine; an UNNAMED request defaults to the bundled engine too.
    Only an explicit Ollama hint/prefix/tag reaches the legacy Ollama route
    below.
    """
    provider, _model = _resolve_provider(
        request.provider, request.model, _role_key_for(request))
    if provider and provider != "ollama":
        return await _remote_generate(request, provider, _model,
                                      background_tasks)
    if _model and _model != request.model:
        request = _with(request, model=_model)
    try:
        try:
            _cleanup_ollama_runners(request.model)
        except Exception:
            pass
        # Ensure requested model is available
        try:
            ensure_model_present(request.model)
        except Exception:
            pass
        used_chat = False

        # Structured messages format → route to Ollama /api/chat
        if request.messages:
            payload = {
                "model": request.model,
                "messages": request.messages,
                "stream": request.stream,
                "keep_alive": 60,
                "options": {"num_predict": -1},
            }
            if request.temperature is not None:
                payload["options"]["temperature"] = request.temperature
            response = requests.post(
                f"{get_ollama_base_url()}/api/chat",
                json=payload,
                headers={"Connection": "close"},
            )
            used_chat = True

        elif request.images and len(request.images) > 0:
            if is_vision_model(request.model):
                processed_images = process_images(request.images)
                message = {
                    "role": "user",
                    "content": request.prompt,
                    "images": processed_images,
                }
                messages_list = []
                if request.system:
                    messages_list.append({"role": "system", "content": request.system})
                messages_list.append(message)
                payload = {
                    "model": request.model,
                    "messages": messages_list,
                    "stream": request.stream,
                    "keep_alive": 60,
                    "options": {"num_predict": -1},
                }
                if request.temperature is not None:
                    payload["options"]["temperature"] = request.temperature
                response = requests.post(
                    f"{get_ollama_base_url()}/api/chat",
                    json=payload,
                    headers={"Connection": "close"},
                )
                used_chat = True
            else:
                payload = {
                    "model": request.model,
                    "prompt": request.prompt,
                    "stream": request.stream,
                    "keep_alive": 60,
                    "options": {"num_predict": -1},
                }
                if request.temperature is not None:
                    payload["options"]["temperature"] = request.temperature
                if request.system is not None:
                    payload["system"] = request.system
                response = requests.post(
                    f"{get_ollama_base_url()}/api/generate",
                    json=payload,
                    headers={"Connection": "close"},
                )
        else:
            payload = {
                "model": request.model,
                "prompt": request.prompt,
                "stream": request.stream,
                "keep_alive": 60,
                "options": {"num_predict": -1},
            }
            if request.temperature is not None:
                payload["options"]["temperature"] = request.temperature
            if request.system is not None:
                payload["system"] = request.system
            response = requests.post(
                f"{get_ollama_base_url()}/api/generate",
                json=payload,
                headers={"Connection": "close"},
            )

        response.raise_for_status()

        result = response.json()
        if used_chat:
            message = result.get("message", {})
            response_text = (
                message.get("content")
                or result.get("response")
                or result.get("text")
                or ""
            )
        else:
            response_text = result.get("response") or result.get("text") or ""
        if not response_text:
            try:
                if used_chat:
                    gp = {
                        "model": request.model,
                        "prompt": request.prompt,
                        "stream": False,
                        "keep_alive": 60,
                        "options": {"num_predict": -1},
                    }
                    if request.temperature is not None:
                        gp["options"]["temperature"] = request.temperature
                    if request.system is not None:
                        gp["system"] = request.system
                    fr = requests.post(
                        f"{get_ollama_base_url()}/api/generate",
                        json=gp,
                        headers={"Connection": "close"},
                    )
                    fr.raise_for_status()
                    fres = fr.json()
                    response_text = fres.get("response") or fres.get("text") or ""
                else:
                    msg = [{"role": "user", "content": request.prompt}]
                    if request.system:
                        msg.insert(0, {"role": "system", "content": request.system})
                    cp = {
                        "model": request.model,
                        "messages": msg,
                        "stream": False,
                        "keep_alive": 60,
                        "options": {"num_predict": -1},
                    }
                    if request.temperature is not None:
                        cp["options"]["temperature"] = request.temperature
                    fr = requests.post(
                        f"{get_ollama_base_url()}/api/chat",
                        json=cp,
                        headers={"Connection": "close"},
                    )
                    fr.raise_for_status()
                    fres = fr.json()
                    response_text = (
                        (fres.get("message", {}) or {}).get("content")
                        or fres.get("response")
                        or fres.get("text")
                        or ""
                    )
            except Exception:
                response_text = response_text

        resp_obj = {
            "response": response_text,
            "model": result.get("model", request.model),
            "created_at": result.get("created_at", ""),
            "done": result.get("done", True),
            "total_duration": result.get("total_duration"),
            "load_duration": result.get("load_duration"),
            "prompt_eval_count": result.get("prompt_eval_count"),
            "eval_count": result.get("eval_count"),
        }
        if request.cleanup_after:
            background_tasks.add_task(_background_cleanup_model, request.model)
        return resp_obj
    except HTTPException as e:
        # Preserve explicit HTTP errors raised above (e.g., 400 for unsupported vision)
        raise e
    except requests.exceptions.Timeout:
        raise HTTPException(
            status_code=408, detail="Request timeout - model took too long to respond"
        )
    except requests.exceptions.RequestException as e:
        raise HTTPException(
            status_code=503, detail=f"Failed to communicate with Ollama: {str(e)}"
        )
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Internal server error: {str(e)}")


@app.post("/generate")
async def generate_text(request: ChatRequest, background_tasks: BackgroundTasks):
    """Generate text with an Ollama model (alias for chat endpoint)"""
    return await chat_with_model(request, background_tasks)


@app.post("/generate_stream")
async def generate_stream(request: ChatRequest):
    from AI import byok
    provider, _model = _resolve_provider(
        request.provider, request.model, _role_key_for(request))
    if provider and provider != "ollama" and not byok.is_local_engine_id(provider):
        return _byok_stream_response(request, provider, _model)
    if byok.is_local_engine_id(provider):
        return await _llamacpp_stream_impl(
            _with(request, provider=provider, model=_model or request.model))
    if _model and _model != request.model:
        request = _with(request, model=_model)
    try:
        payload = {
            "model": request.model,
            "prompt": request.prompt,
            "stream": True,
            "keep_alive": 60,
            "options": {"num_predict": -1},
        }
        if request.temperature is not None:
            payload["options"]["temperature"] = request.temperature
        if request.system is not None:
            payload["system"] = request.system
        r = requests.post(
            f"{get_ollama_base_url()}/api/generate",
            json=payload,
            headers={"Connection": "close"},
            stream=True,
        )
        r.raise_for_status()

        def _iter():
            accumulated = ""
            for line in r.iter_lines(decode_unicode=True):
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                    chunk = (
                        obj.get("response")
                        or obj.get("text")
                        or (obj.get("message", {}) or {}).get("content")
                    )
                    if chunk:
                        accumulated += chunk
                        yield json.dumps({"text": accumulated}) + "\n"
                except Exception:
                    continue

        return StreamingResponse(_iter(), media_type="application/x-ndjson")
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/embeddings", response_model=EmbeddingsResponse)
async def get_embeddings(request: EmbeddingsRequest, background_tasks: BackgroundTasks):
    """Return embeddings using Ollama's embeddings endpoint.

    Accepts a list of input strings and returns a list of embedding vectors.
    """
    provider, _model = _resolve_provider(request.provider, request.model,
                                         "embeddings")
    if provider and provider != "ollama":
        return await _remote_embeddings(request, provider, _model)
    if _model and _model != request.model:
        request = _with(request, model=_model)
    try:
        try:
            _cleanup_ollama_runners(request.model)
        except Exception:
            pass
        # Ensure embedding model is available
        try:
            ensure_model_present(request.model)
        except Exception:
            pass

        # Sanitize inputs: ensure strings and strip whitespace
        inputs: List[str] = []
        for x in request.inputs:
            try:
                s = str(x)
            except Exception:
                s = ""
            s = s if s is not None else ""
            inputs.append(s)

        # If all inputs are empty, return empty embeddings
        if not inputs or all((not s) or (s.strip() == "") for s in inputs):
            print("[DEBUG] Embeddings: No valid inputs provided")
            return {"embeddings": []}

        print(
            f"[DEBUG] Embeddings: Processing {len(inputs)} inputs for model {request.model}"
        )
        if inputs:
            print(f"[DEBUG] Embeddings: Input 0 preview: {inputs[0][:50]}...")

        # Prepare payload  embeddings API
        # Ollama expects { model: <model>, input: <string or [strings]> }
        multiple = len(inputs) > 1
        val = inputs if multiple else inputs[0]
        ollama_payload: Dict[str, Any] = {
            "model": request.model,
            "input": val,
            "keep_alive": 0,
        }
        # Optional fields if needed in future
        if request.normalize is not None:
            ollama_payload["normalize"] = request.normalize
        if request.pooling is not None:
            ollama_payload["pooling"] = request.pooling

        print(
            f"[DEBUG] Embeddings: Sending payload to Ollama: {json.dumps(ollama_payload)[:200]}..."
        )

        # Try /api/embed first (newer endpoint)
        url = f"{get_ollama_base_url()}/api/embed"
        try:
            response = requests.post(
                url, json=ollama_payload, headers={"Connection": "close"}
            )
            if response.status_code == 404:
                # Fallback to /api/embeddings (legacy)
                # Some older/custom Ollama versions require "prompt" instead of "input"
                ollama_payload["prompt"] = val
                url = f"{get_ollama_base_url()}/api/embeddings"
                response = requests.post(
                    url, json=ollama_payload, headers={"Connection": "close"}
                )
        except requests.exceptions.RequestException:
            # If /api/embed fails completely (e.g. connection error), try /api/embeddings
            ollama_payload["prompt"] = val
            url = f"{get_ollama_base_url()}/api/embeddings"
            response = requests.post(
                url, json=ollama_payload, headers={"Connection": "close"}
            )

        print(
            f"[DEBUG] Embeddings: Request to {url} returned status {response.status_code}"
        )
        try:
            print(f"[DEBUG] Embeddings: Raw response body: {response.text[:500]}")
        except Exception:
            pass

        response.raise_for_status()
        data = response.json()

        if isinstance(data, dict):
            print(f"[DEBUG] Embeddings: Response keys: {list(data.keys())}")

        # Normalize Ollama response variants robustly
        def _normalize_response(
            payload_inputs_count: int, resp_data: Any
        ) -> List[List[float]]:
            if isinstance(resp_data, dict):
                # Preferred batch format
                if "embeddings" in resp_data and isinstance(
                    resp_data["embeddings"], list
                ):
                    return resp_data["embeddings"]
                # Single-vector format
                if "embedding" in resp_data and isinstance(
                    resp_data["embedding"], list
                ):
                    # If we sent multiple inputs but received a single embedding,
                    # re-query per-input to ensure correct cardinality.
                    if payload_inputs_count > 1:
                        print(
                            "[DEBUG] Embeddings: Received single embedding for multiple inputs, falling back to per-input"
                        )
                        return _query_per_input(inputs, request.model)
                    return [resp_data["embedding"]]
                # Unexpected dict format
                print(f"[ERROR] Embeddings: Unexpected dict format: {resp_data.keys()}")
                raise HTTPException(
                    status_code=500, detail="Unexpected embeddings dict format"
                )
            # Some servers may return a list directly
            if isinstance(resp_data, list):
                if resp_data and isinstance(resp_data[0], float):
                    # Single embedding vector
                    if payload_inputs_count > 1:
                        print(
                            "[DEBUG] Embeddings: Received single list embedding for multiple inputs, falling back to per-input"
                        )
                        return _query_per_input(inputs, request.model)
                    return [resp_data]
                if resp_data and isinstance(resp_data[0], list):
                    return resp_data
            print(f"[ERROR] Embeddings: Invalid response type: {type(resp_data)}")
            raise HTTPException(
                status_code=500, detail="Invalid embeddings response type"
            )

        def _query_per_input(texts: List[str], model_name: str) -> List[List[float]]:
            out: List[List[float]] = []
            for i, t in enumerate(texts):
                # Try /api/embed first
                sub_payload = {"model": model_name, "input": t, "keep_alive": 0}
                sub_url = f"{get_ollama_base_url()}/api/embed"

                try:
                    sub_resp = requests.post(
                        sub_url,
                        json=sub_payload,
                        headers={"Connection": "close"},
                        timeout=10,
                    )
                except requests.exceptions.RequestException:
                    sub_resp = type(
                        "obj", (object,), {"status_code": 500, "json": lambda: {}}
                    )()

                if sub_resp.status_code == 404 or sub_resp.status_code != 200:
                    # Fallback
                    sub_payload["prompt"] = t
                    # Ensure we don't send 'input' to legacy endpoint as it might break it
                    if "input" in sub_payload:
                        del sub_payload["input"]
                    sub_url = f"{get_ollama_base_url()}/api/embeddings"
                    try:
                        sub_resp = requests.post(
                            sub_url,
                            json=sub_payload,
                            headers={"Connection": "close"},
                            timeout=10,
                        )
                    except requests.exceptions.RequestException as e:
                        print(
                            f"[ERROR] Embeddings: Per-input fallback request failed: {e}"
                        )
                        raise HTTPException(
                            status_code=500,
                            detail=f"Per-input fallback request failed: {str(e)}",
                        )

                if sub_resp.status_code != 200:
                    print(
                        f"[ERROR] Embeddings: Per-input request {i} failed: {sub_resp.status_code}"
                    )
                    raise HTTPException(
                        status_code=500,
                        detail=f"Per-input request failed: {sub_resp.status_code}",
                    )

                sub_data = sub_resp.json()
                if isinstance(sub_data, dict):
                    if (
                        "embeddings" in sub_data
                        and isinstance(sub_data["embeddings"], list)
                        and sub_data["embeddings"]
                    ):
                        out.append(sub_data["embeddings"][0])
                    elif "embedding" in sub_data and isinstance(
                        sub_data["embedding"], list
                    ):
                        out.append(sub_data["embedding"])
                    else:
                        print(
                            f"[ERROR] Embeddings: Per-input {i} invalid dict: {sub_data.keys()}"
                        )
                        raise HTTPException(
                            status_code=500,
                            detail="Sub-embedding response format invalid",
                        )
                elif (
                    isinstance(sub_data, list)
                    and sub_data
                    and isinstance(sub_data[0], float)
                ):
                    out.append(sub_data)
                else:
                    print(
                        f"[ERROR] Embeddings: Per-input {i} invalid type: {type(sub_data)}"
                    )
                    raise HTTPException(
                        status_code=500, detail="Sub-embedding response format invalid"
                    )
            return out

        embeddings = _normalize_response(len(inputs), data)

        print(f"[DEBUG] Embeddings: Generated {len(embeddings)} vectors")
        if embeddings:
            print(
                f"[DEBUG] Embeddings: First vector length: {len(embeddings[0]) if embeddings[0] else 0}"
            )

        # Ensure cardinality and non-empty vectors
        if len(embeddings) != len(inputs) or any(
            (not v) or (isinstance(v, list) and len(v) == 0) for v in embeddings
        ):
            print(
                "[DEBUG] Embeddings: Validation failed (empty vectors or count mismatch), retrying per-input"
            )
            embeddings = _query_per_input(inputs, request.model)
            # If still empty, raise error to indicate unusable embeddings
            if len(embeddings) != len(inputs) or any(
                (not v) or (isinstance(v, list) and len(v) == 0) for v in embeddings
            ):
                print(
                    f"[ERROR] Embeddings: Final validation failed. Inputs: {len(inputs)}, Vectors: {len(embeddings)}"
                )
                valid_count = sum(1 for v in embeddings if v and len(v) > 0)
                print(f"[ERROR] Embeddings: Valid vectors: {valid_count}")
                raise HTTPException(
                    status_code=500, detail="Embeddings endpoint returned empty vectors"
                )

        if request.cleanup_after:
            try:
                _cleanup_model_exact(request.model, max_passes=3, wait_s=0.5)
            except Exception:
                pass
        return {"embeddings": embeddings}
    except HTTPException as e:
        raise e
    except requests.exceptions.RequestException as e:
        raise HTTPException(
            status_code=503, detail=f"Failed to fetch embeddings from Ollama: {str(e)}"
        )
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Internal server error: {str(e)}")


@app.post("/cleanup")
async def cleanup_endpoint(body: Dict[str, Any]):
    try:
        all_flag = bool(body.get("all", False))
        model = body.get("model")
        retries = int(body.get("retries", 3))
        wait_s = float(body.get("wait", 0.5))
        if all_flag or not model:
            ok = _cleanup_all_exact(max_passes=retries, wait_s=wait_s)
            return {"ok": ok}
        else:
            ok = _cleanup_model_exact(model, max_passes=retries, wait_s=wait_s)
            return {"ok": ok, "model": model}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/stop")
def stop_all_inference():
    """Provider-agnostic ESC stop: end in-flight generation and free the model
    for EVERY backend — a stop is a stop for all providers, never selective.

    Deliberately NOT ``@_engine_locked`` and declared sync: a running generation
    holds the lifecycle lock for its whole duration, so a lock-guarded stop
    could only WAIT for it.  Terminating the server process aborts the
    in-flight request directly; the sync handler runs in the threadpool, so the
    kill never stalls the event loop.  Covers llama.cpp, Ollama and the sibling
    burst engines (embedding, Laya).  BYOK (remote) has no server-side stop.
    """
    result = {"llamacpp": "not_running", "ollama": False}
    engine = LLAMACPP_ENGINE
    if engine is not None:
        try:
            engine.stop_server()
            result["llamacpp"] = "stopped"
        except Exception as exc:
            result["llamacpp"] = f"error: {exc}"
    # Sibling burst engines: free the RAG embedding server + the Laya scorer.
    try:
        from AI import embedding_server as _emb
        _emb.release(wait=0.0)
    except Exception:
        pass
    try:
        from AI import laya_client as _laya
        _laya.release(wait=0.0)
    except Exception:
        pass
    # Ollama: stop the currently LOADED model(s) only — never sweep every
    # installed tag (a stop must be fast).  HTTP + CLI cover both builds.
    try:
        for _r in _list_http():
            _stop_http(_r.get("name"), _r.get("id"))
        for _r in _list_cli():
            _stop_cli(_r.get("name"))
        result["ollama"] = True
    except Exception:
        pass
    return result


@app.get("/vision-models")
async def list_vision_models():
    """List all available vision-enabled models"""
    try:
        # Get all models first
        response = requests.get(f"{OLLAMA_BASE_URL}/api/tags")
        response.raise_for_status()

        data = response.json()
        vision_models = []

        for model in data.get("models", []):
            model_name = model["name"]
            if is_vision_model(model_name):
                vision_models.append(
                    ModelInfo(
                        name=model_name,
                        size=model["size"],
                        digest=model["digest"],
                        modified_at=model["modified_at"],
                    )
                )

        return vision_models

    except requests.exceptions.RequestException as e:
        raise HTTPException(
            status_code=503, detail=f"Failed to fetch models from Ollama: {str(e)}"
        )
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Internal server error: {str(e)}")


@app.get("/bootstrap/status")
async def bootstrap_status():
    """Return current bootstrap state including required and missing models."""
    try:
        with _BOOTSTRAP_LOCK:
            return {
                "in_progress": BOOTSTRAP_STATE["in_progress"],
                "completed": BOOTSTRAP_STATE["completed"],
                "required": BOOTSTRAP_STATE["required"],
                "missing": BOOTSTRAP_STATE["missing"],
                "errors": BOOTSTRAP_STATE["errors"],
            }
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


# ========== Llama.cpp Endpoints ==========


def _find_free_port(start: int = 9090, max_attempts: int = 100) -> int:
    """Find an available TCP port starting from `start`."""
    import socket
    for port in range(start, start + max_attempts):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            try:
                sock.bind(('127.0.0.1', port))
                return port
            except OSError:
                continue
    _api_logger.error(
        "No available port found for llama.cpp server (scanned %d-%d)",
        start, start + max_attempts - 1,
    )
    raise HTTPException(
        status_code=503,
        detail=f"No available port found for llama.cpp server"
    )


def _port_held_by_foreign_process(port: int) -> bool:
    """True if *port* is being listened on by a non-llama.cpp process.

    Guards old-port reuse during engine reinit.  A leftover llama-server
    is a legitimate kill target (the engine's port-scoped cleanup removes
    it), but a foreign process — most importantly the agent web server,
    which binds the engine's default port (8081) inside the main app
    process — must never be killed or reused over; we pick a fresh free
    port instead.
    """
    if os.name != "nt":
        return False
    try:
        _net = subprocess.run(
            ["netstat", "-ano"],
            capture_output=True, text=True, timeout=5,
            creationflags=0x08000000 if os.name == "nt" else 0,
        )
    except Exception:
        return False
    for _line in _net.stdout.splitlines():
        _parts = _line.strip().split()
        if len(_parts) >= 2 and f":{port}" in _parts[1]:
            _pid = _parts[-1]
            if _pid.isdigit() and int(_pid) > 0:
                _img = pid_image_name(int(_pid))
                if _img and _img not in LLAMA_BIN_NAMES:
                    return True
    return False


def _ensure_llamacpp_engine(
    model_path: str, gpu_layers: int = 0, threads: int = -1, context_size: int = 0,
    skip_server_if_grounding: bool = False,
    provider: str = "",
    kv_type: str = "",
) -> None:
    """
    Dynamically initialize or reinitialize the llama.cpp engine for the given model.

    Defaults follow the CPU-first design and llama.cpp's own tuned auto
    values: gpu_layers=0 (CPU-only), threads=-1 (auto-detect), context_size=0
    (model's native training context).

    ``provider == "arrow-native"`` (or a bitnet-quantized model) routes the
    engine to the bitnet.cpp fork binary (I2_S/TL kernels) — stock llama.cpp
    cannot decode those quants.

    Raises HTTPException on error.
    """
    global LLAMACPP_ENGINE

    from AI import arrow_native
    from AI import byok

    path = (model_path or "").strip()
    _is_bitnet = provider == byok.ARROW_NATIVE
    if _is_bitnet and not path:
        path = arrow_native.default_model_path()
    if not path and provider in ("", byok.LOCAL_ENGINE):
        # The house default: an unnamed call runs the engine's configured
        # model (LLAMA_CPP.model_path) instead of failing with "not
        # specified" — the bundled engine IS the default API now.
        try:
            from AI.config_loader import get_llamacpp_config
            path = str((get_llamacpp_config() or {}).get("model_path")
                       or "").strip()
        except Exception:
            path = ""
    if not path:
        raise HTTPException(status_code=400, detail="Model path not specified")

    # Resolve relative model path against AI/models directory
    if not os.path.isabs(path):
        from AI.config_loader import get_models_dir
        models_dir = get_models_dir()
        resolved = os.path.normpath(os.path.join(models_dir, path))
        if os.path.exists(resolved):
            path = resolved

    if not os.path.exists(path):
        raise HTTPException(status_code=400, detail=f"Model not found: {path}")

    # Guard: reject mmproj files passed as model path (common user mistake)
    # mmproj files contain CLIP vision encoder weights and cannot be loaded
    # as standalone language models.
    _basename = os.path.basename(path).lower()
    if _basename.startswith("mmproj-"):
        _api_logger.error(
            "Model path points to an mmproj file (%s) instead of a GGUF model. "
            "mmproj files are projector weights for vision-language models and "
            "cannot be loaded as a standalone model. Select the actual .gguf model "
            "file in the same directory.",
            path,
        )
        raise HTTPException(
            status_code=400,
            detail=(
                f"The selected file is an mmproj projector ({os.path.basename(path)}), "
                f"not a language model. Please select the actual .gguf model file "
                f"in the directory instead."
            ),
        )

    # A bitnet-quantized model must run on the bitnet fork binary regardless of
    # how it was selected (provider label, model path, role fallback).
    if not _is_bitnet:
        _is_bitnet = arrow_native.is_bitnet_model(path)

    # Check if we need to (re)initialize the engine.  The engine is compared
    # on model path, requested context size, gpu_layers AND threads: in
    # multi-model pipelines every node must run with ITS OWN exact params —
    # keeping the running engine frozen when only params differ silently runs
    # the node on the wrong configuration (observed: multi-node chains
    # stalling while the frozen server fought the per-node model switch).
    # Correctness wins over the seconds saved on single-model chains.
    current_model = (
        getattr(LLAMACPP_ENGINE, "model_path", "")
        if LLAMACPP_ENGINE is not None
        else ""
    )
    _engine_ctx = getattr(LLAMACPP_ENGINE, "context_size", 0) or 0
    _want_ctx = int(context_size or 0)
    _engine_gpu = getattr(LLAMACPP_ENGINE, "gpu_layers", 0) or 0
    _want_gpu = int(gpu_layers or 0)
    _engine_thr = getattr(LLAMACPP_ENGINE, "threads", -1)
    _want_thr = int(threads if threads not in (None, "") else -1)
    # KV cache type is a per-node knob now: a different value must restart
    # the server so the node runs on ITS cache type, never a stale one.
    _engine_kv = (getattr(LLAMACPP_ENGINE, "kv_type", "") or "").strip()
    _want_kv = (kv_type or "").strip()
    # Only an EXPLICIT positive context is a reinit trigger: a native (0)
    # request must not restart the engine just because the running server
    # resolved a RAM-aware effective window (e.g. 512) at startup — that
    # would restart the server between every pair of native-context nodes.
    needs_reinit = (
        LLAMACPP_ENGINE is None
        or current_model != path
        or (getattr(LLAMACPP_ENGINE, "server_exe", "") or "")
        != (arrow_native.server_exe() if _is_bitnet else "")
        or (_want_ctx > 0 and _engine_ctx != _want_ctx)
        or _engine_gpu != _want_gpu
        or _engine_thr != _want_thr
        or _engine_kv != _want_kv
    )
    if needs_reinit and LLAMACPP_ENGINE is not None and current_model == path:
        _api_logger.info(
            "llamacpp engine reinit for the node's exact params "
            "(engine: gpu_layers=%d threads=%d; request: gpu_layers=%d "
            "threads=%d) — multi-model pipelines run each node with its own "
            "configuration",
            _engine_gpu, _engine_thr, _want_gpu, _want_thr,
        )

    if needs_reinit:
        # Save the old port BEFORE stopping so we can reuse it for the new
        # engine.  Reusing the old port ensures start_server() ->
        # _ensure_port_free() -> taskkill will kill any leftover process
        # on that port, preventing orphaned server stacking.
        old_port = None
        if LLAMACPP_ENGINE is not None:
            try:
                old_port = LLAMACPP_ENGINE.server_port
                # Call stop_server() UNCONDITIONALLY — the method is safe
                # to call even when is_running is False (it checks
                # self.server_process internally).  The old guard
                # "if self.is_running:" caused orphaned server processes
                # when the engine's state was out of sync with the actual
                # process (e.g. after a crash).
                LLAMACPP_ENGINE.stop_server()
            except Exception:
                pass

        # Auto-detect mmproj file for vision models (same dir, starts with mmproj-)
        # Prefer the mmproj whose quantization matches the model file name.
        mmproj_path = ""
        model_dir = os.path.dirname(path)
        if os.path.isdir(model_dir):
            # Extract model variant (e.g. Q8_0, F16, Q4_0) from the model filename
            model_variant = ""
            model_base = os.path.basename(path).lower()
            for variant in ("q8_0", "q4_0", "q4_k_m", "q5_k_m", "f16", "f32"):
                if variant in model_base:
                    model_variant = variant
                    break

            mmproj_candidates = []
            for fname in os.listdir(model_dir):
                if fname.lower().startswith("mmproj-") and fname.lower().endswith(
                    ".gguf"
                ):
                    candidate = os.path.join(model_dir, fname)
                    if os.path.exists(candidate):
                        # Score: matching variant = 0, non-matching = 1
                        match = model_variant and model_variant in fname.lower()
                        mmproj_candidates.append((0 if match else 1, candidate))

            if mmproj_candidates:
                # Sort by score (matching first), then alphabetically
                mmproj_candidates.sort(key=lambda x: (x[0], x[1]))
                mmproj_path = mmproj_candidates[0][1]
                _api_logger.info(
                    "Auto-detected mmproj: %s (match=%s)",
                    mmproj_path,
                    mmproj_candidates[0][0] == 0,
                )

        # Classify model capability (text-only, multimodal, grounding)
        # to set correct server flags and inference routing.
        try:
            from AI.gguf_model_info import classify_model
            model_capability = classify_model(path, mmproj_path)
            _api_logger.info(
                "Model capability: type=%s, arch=%s, special=%s, mtmd=%s, "
                "native_ctx=%s",
                model_capability.model_type,
                model_capability.architecture,
                model_capability.needs_special_tokens,
                model_capability.needs_mtmd_cli,
                model_capability.context_size or "unknown",
            )
        except Exception as _cap_exc:
            _api_logger.warning("Model capability detection failed: %s", _cap_exc)
            model_capability = None

        engine_config = {
            "model_path": path,
            "mmproj_path": mmproj_path,
            # Reuse the old port if available.  This prevents stacking:
            # an orphaned llama-server left on this port is killed by
            # start_server() → _ensure_port_free() → taskkill.  If the
            # port is held by a FOREIGN process (e.g. the agent web
            # server on the shared default 8081), never reuse it — the
            # engine would either fail to start or (pre-fix) taskkill the
            # main app process.  Pick a fresh free port instead.
            "server_port": (
                old_port
                if (old_port and not _port_held_by_foreign_process(old_port))
                else _find_free_port()
            ),
            "gpu_layers": gpu_layers,
            "threads": threads,
            # Context size: 0 means the model's native training context
            # (the engine resolves it and applies a RAM-aware cap at
            # start_server).  A positive caller value is capped by the
            # model's native context as a practical infrastructure limit
            # (memory, hardware constraints).
            "context_size": (
                min(context_size, model_capability.context_size)
                if (context_size and context_size > 0
                    and model_capability and model_capability.context_size > 0)
                else (context_size if context_size and context_size > 0 else 0)
            ),
            "kv_type": kv_type,
            "batch_size": 2048,
        }
        if _is_bitnet:
            engine_config["server_exe"] = arrow_native.server_exe()
            engine_config["llama_cpp_path"] = arrow_native.bin_dir()
            _api_logger.info(
                "Arrow Native (BitNet) engine: exe=%s",
                engine_config["server_exe"],
            )
        _api_logger.info(
            "Allocated port %d for llama.cpp engine (model=%s, ctx=%d)",
            engine_config["server_port"],
            os.path.basename(path),
            engine_config["context_size"],
        )
        LLAMACPP_ENGINE = LlamaCppEngine(engine_config)
        if model_capability is not None:
            LLAMACPP_ENGINE.capability = model_capability

            # The projector is kept on the engine for EVERY model type: the
            # engine itself gates the server's --mmproj on
            # cap.model_type == "multimodal" (see start_server), while
            # generate_mtmd needs the path to pass its own --mmproj.  Clearing
            # it here stripped --mmproj from the mtmd-cli run as well, so a
            # grounding model (LocateAnything) answered with mtmd-cli's Usage
            # text instead of a <box>, and the Handle node aborted with an
            # empty response.
            if (model_capability.model_type != "multimodal"
                    and LLAMACPP_ENGINE.mmproj_path):
                _api_logger.info(
                    "Model type '%s' - server will not load mmproj (mtmd-cli "
                    "still passes it): %s",
                    model_capability.model_type,
                    LLAMACPP_ENGINE.mmproj_path,
                )

    # Start server if not running.  Models whose engine preference is
    # llama-mtmd-cli (grounding models like LocateAnything, and LFM vision
    # variants whose server load hangs) skip the server entirely: their
    # inference runs in llama-mtmd-cli as a one-shot process, so loading the
    # model into the server too would double the memory footprint and
    # OOM-crash the mtmd-cli subprocess.  The engine choice follows the
    # MODEL's own default preference (capability.needs_mtmd_cli) — it must
    # never depend on the chain's execution order.
    _cap = getattr(LLAMACPP_ENGINE, "capability", None)
    _skip_server = bool(
        skip_server_if_grounding
        and _cap is not None
        and _cap.needs_mtmd_cli
    )
    if _skip_server:
        _api_logger.info(
            "Model (%s) prefers llama-mtmd-cli — server skipped; "
            "inference via one-shot mtmd",
            getattr(_cap, "architecture", "?"),
        )
    elif not LLAMACPP_ENGINE.is_running:
        if not LLAMACPP_ENGINE.start_server(blocking=True):
            raise HTTPException(
                status_code=503, detail="Failed to start llama.cpp server"
            )


async def _llamacpp_generate_impl(request: ChatRequest,
                                  background_tasks: BackgroundTasks,
                                  unload_after: bool):
    """Chat with a model using llama.cpp engine.

    Dynamically initializes the engine from the request's `model` field,
    so only one model is loaded at a time (ideal for low-end PCs).

    Node-execution calls (/llamacpp/generate) follow a sequential load -> use
    -> unload lifecycle, serialized by the lifecycle lock: the executor keeps
    the model loaded through its whole burst (main generation + consolidation
    probes + recursion) via cleanup_after=False and releases it with one
    /llamacpp/release when the burst is done — never on a fixed idle clock, so
    a slow probe never gets its server unloaded underneath it.  The
    interactive /llamacpp/chat dialog keeps the model warm instead.

    Provider dispatch runs first: an explicit ``provider`` field, a
    ``provider:model`` prefix or the chat/vision role reroutes this engine
    call to another provider (and vice versa from the other routes).
    """
    from AI import byok
    provider, _model = _resolve_provider(
        request.provider, request.model, _role_key_for(request))
    if provider and not byok.is_local_engine_id(provider):
        return await _remote_generate(request, provider, _model,
                                      background_tasks)
    if _model and _model != request.model:
        request = _with(request, model=_model)
    _provider = provider or ""
    try:
        global LLAMACPP_ENGINE

        _unload_after = bool(unload_after)
        _req_seq = _bump_llamacpp_request_seq()

        _ensure_llamacpp_engine(
            model_path=request.model,
            gpu_layers=request.gpu_layers or 0,
            threads=request.threads or -1,
            context_size=request.context_size or 0,
            kv_type=request.kv_type or "",
            skip_server_if_grounding=bool(request.images),
            provider=_provider,
        )

        # Fresh "instance" per node: erase the slot prompt cache so the
        # node runs against a fresh context WITHOUT reinitializing the
        # engine (no server restart).  Best-effort; never raises.
        try:
            if (LLAMACPP_ENGINE is not None
                    and getattr(LLAMACPP_ENGINE, "is_running", False)
                    and getattr(LLAMACPP_ENGINE, "_server_started", True)):
                LLAMACPP_ENGINE.erase_context()
        except Exception:
            pass

        # Initialize locals for all code paths (avoids UnboundLocalError
        # on older Python versions or edge-case control flow)
        messages = None
        processed_images = None

        # Raw completion mode: bypasses the chat template so no reasoning/
        # think block is generated — the model must output its answer
        # immediately.  Used by probe generation, where a small model
        # otherwise spends the whole token budget "thinking" and the chat
        # path then strips the thinking, returning an empty response.
        if request.raw_completion and not request.images:
            # Keep ``messages`` as an empty list (not None): the response
            # block below iterates it for the _debug payload.
            messages = []
            result = LLAMACPP_ENGINE.generate(
                prompt=request.prompt or "",
                max_tokens=request.max_tokens,
                temperature=request.temperature,
                max_rounds=request.max_rounds,
                # Probe/utility completion: one short pass only.
                native_build=False,
            )
        # Build messages — include images for vision-capable GGUF models
        elif request.messages:
            messages = request.messages
            result = LLAMACPP_ENGINE.chat(
                messages=messages,
                max_tokens=request.max_tokens,
                temperature=request.temperature,
                max_rounds=request.max_rounds,
                chat_template_kwargs=request.chat_template_kwargs,
                # Arrow Native: None = autodetect, True/False = force/never.
                native_build=request.stepped,
            )
        else:
            messages = []
            if request.system:
                messages.append({"role": "system", "content": request.system})

            # Process images if present
            if request.images:
                _api_logger.info(f"Received {len(request.images)} image(s) in request")
                try:
                    processed_images = process_images(request.images)
                    _api_logger.info(
                        f"Processed {len(processed_images)} image(s) to base64"
                    )
                    if processed_images:
                        _api_logger.info(
                            f"First image base64 length: {len(processed_images[0])}"
                        )
                except Exception as e:
                    _api_logger.error(f"Image processing failed: {e}")
            else:
                _api_logger.info("No images in request")

            if processed_images:
                # Multimodal content: text + images
                content_parts = [{"type": "text", "text": request.prompt or ""}]
                for img in processed_images:
                    content_parts.append(
                        {
                            "type": "image_url",
                            "image_url": {"url": f"data:image/png;base64,{img}"},
                        }
                    )
                messages.append({"role": "user", "content": content_parts})
            else:
                messages.append({"role": "user", "content": request.prompt or ""})

            result = LLAMACPP_ENGINE.chat(
                messages=messages,
                max_tokens=request.max_tokens,
                temperature=request.temperature,
                max_rounds=request.max_rounds,
                chat_template_kwargs=request.chat_template_kwargs,
                # Arrow Native: None = autodetect, True/False = force/never.
                # The engine builds long/artifact answers in bounded steps.
                native_build=request.stepped,
            )

        if "error" in result:
            _err_body = str(result["error"])
            if (
                "exceed_context_size_error" in _err_body
                or "exceeds the available" in _err_body
            ):
                # Deterministic prompt-overflow: the payload cannot fit the
                # effective context no matter how often it is retried.  Return
                # 4xx so callers trim/shrink the prompt instead of retrying
                # the identical body (previously mapped to 500, which every
                # retry layer treated as transient and re-sent verbatim).
                raise HTTPException(status_code=400, detail=_err_body)
            raise HTTPException(status_code=500, detail=_err_body)

        # Arrow Native stepped build lives in the ENGINE (native_build=...),
        # so every route — this one, /generate_stream, the Code Studio worker
        # and the LLM node — gets the same finished-artifact behaviour instead
        # of a 256-token cut of the base model.

        # Warn if engine returned empty response despite success
        resp_text = result.get("response") or ""
        if not resp_text:
            _api_logger.warning(
                "llamacpp_chat: engine returned empty response. "
                "Engine keys: %s, usage: %s, result: %s",
                list(result.keys()),
                result.get("usage", {}),
                str(result)[:500],
            )
            print(
                f"[API_DEBUG] llamacpp_chat empty response! "
                f"Keys: {list(result.keys())}, "
                f"usage: {result.get('usage', {})}, "
                f"result: {str(result)[:300]}",
                flush=True,
            )

        # Release the model once the response is done (load -> use -> unload)
        # — unless the client keeps its burst alive: the executor sends
        # cleanup_after=False on every call of a node's consolidation burst so
        # the model survives the whole burst (probe after probe) and is
        # released by one explicit /llamacpp/release when the burst ends,
        # instead of on a fixed idle clock.
        if (
            _unload_after
            and request.cleanup_after is not False
            and LLAMACPP_ENGINE is not None
        ):
            background_tasks.add_task(_unload_llamacpp_after_idle, _req_seq)

        return {
            "response": _sanitize_llamacpp_response(resp_text),
            "model": result.get("model", request.model),
            "_debug": {
                "images_received": bool(request.images),
                "images_count": len(request.images) if request.images else 0,
                "images_processed": bool(processed_images),
                "images_processed_count": len(processed_images)
                if processed_images
                else 0,
                "multimodal_messages": any(
                    isinstance(m.get("content"), list) for m in messages
                ),
                "image_data_in_result": "image_data" in str(result.keys())
                if isinstance(result, dict)
                else False,
            },
            "created_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "done": result.get("done", True),
            "truncated": result.get("truncated", False),
            "usage": result.get("usage", {}),
        }
    except HTTPException as e:
        raise e
    except Exception as e:
        # Log the traceback: the caller only sees a one-line detail, and a
        # NameError in the engine command builder surfaced as a bare 500 with
        # nothing in the log to find it by.
        _api_logger.exception("llamacpp_chat failed: %s", e)
        raise HTTPException(status_code=500, detail=f"llama.cpp error: {str(e)}")


@app.post("/llamacpp/chat")
@_engine_locked
async def llamacpp_chat(request: ChatRequest, background_tasks: BackgroundTasks, raw_request: Request):
    """Interactive chat: keeps the model warm (never unloads after use)."""
    return await _llamacpp_generate_impl(
        request, background_tasks,
        unload_after=raw_request.url.path.rstrip("/") == "/llamacpp/generate")


@app.post("/llamacpp/generate")
@_engine_locked
async def llamacpp_generate(request: ChatRequest, background_tasks: BackgroundTasks, raw_request: Request):
    """Generate text using llama.cpp engine (node execution path)."""
    return await _llamacpp_generate_impl(request, background_tasks,
                                         unload_after=True)


@app.post("/llamacpp/hold")
async def llamacpp_hold():
    """Pin the generation server for one node execution.

    A pass that asks the same model once per field holds it for its duration,
    so the llama-server start and the evidence prefill are paid ONCE instead of
    once per field.  Refused below the resident budget (the burst policy then
    stands as before).
    """
    held = hold_llamacpp()
    return {"held": bool(held), "depth": _LLAMACPP_HOLDS}


@app.post("/llamacpp/unhold")
async def llamacpp_unhold():
    """Drop one hold; the last one releases the burst engine."""
    unhold_llamacpp()
    return {"held": llamacpp_held(), "depth": _LLAMACPP_HOLDS}


@app.post("/llamacpp/residency")
async def llamacpp_residency(request: Request):
    """Force or restore the engine-residency policy at runtime.

    The AI Settings toggle lives in the APP process, but holds are decided
    HERE -- the gateway is a separate subprocess with its own
    ``_FORCED_RESIDENT``.  The dialog pushes the checkbox state to this
    endpoint; ``{"keep": null}`` hands the decision back to the RAM budget
    gate.  The dialog also pushes the consumption profile (low/mid/high/
    free) here via ``{"profile": ...}`` -- an absent key leaves it untouched.
    A gateway that is not running picks both up from config on its own
    (``load_ai_config`` re-reads the file, so saves need no restart).
    """
    try:
        body = await request.json()
    except Exception:
        body = {}
    keep = body.get("keep", None) if isinstance(body, dict) else None
    from AI.engine_residency import (
        resident_allowed, resident_forced, set_resident_mode,
        set_profile, consumption_profile,
    )
    set_resident_mode(None if keep is None else bool(keep))
    if isinstance(body, dict) and "profile" in body:
        set_profile(body.get("profile"))
    return {"forced": resident_forced(), "allowed": resident_allowed(),
            "profile": consumption_profile()}


@app.post("/llamacpp/release")
async def llamacpp_release():
    """Burst-end release: unload the current model as soon as it is no longer
    needed, with NO fixed keep-alive clock.

    The node executor fires this once its whole call burst (main generation +
    consolidation probes + recursion) has finished.  The unload is
    seq-guarded under the lifecycle lock: if a newer inference request already
    claimed the engine, the model stays loaded for it.  A HELD engine ignores
    it: the cost of unload-then-reload is the whole reason the hold exists.
    """
    if llamacpp_held():
        return {"status": "ok", "held": True}
    with _LLAMACPP_LIFECYCLE_LOCK:
        _eng = LLAMACPP_ENGINE
        if _eng is not None and getattr(_eng, "is_running", False):
            _seq = _bump_llamacpp_request_seq()
            threading.Thread(
                target=_unload_llamacpp_after_idle,
                args=(_seq,),
                daemon=True,
            ).start()
    return {"status": "ok"}


async def _llamacpp_stream_impl(request: ChatRequest):
    """Stream text generation using llama.cpp engine"""
    try:
        global LLAMACPP_ENGINE

        provider, _model = _resolve_provider(
            request.provider, request.model, _role_key_for(request))
        if _model and _model != request.model:
            request = _with(request, model=_model)
        _provider = provider or ""

        # The lifecycle lock is held for the WHOLE stream (ensure -> generate
        # chunks -> unload scheduling), so a reinit from a concurrent request
        # can never stop the model out from under an active stream.
        async def stream_generator():
            with _LLAMACPP_LIFECYCLE_LOCK:
                _req_seq = _bump_llamacpp_request_seq()

                _ensure_llamacpp_engine(
                    model_path=request.model,
                    gpu_layers=request.gpu_layers or 0,
                    threads=request.threads or -1,
                    context_size=request.context_size or 0,
                    kv_type=request.kv_type or "",
                    provider=_provider,
                )

                try:
                    if (LLAMACPP_ENGINE is not None
                            and getattr(LLAMACPP_ENGINE, "is_running", False)):
                        LLAMACPP_ENGINE.erase_context()
                except Exception:
                    pass

                # Build messages so the model's chat template is applied
                # server-side (raw completion prompts produce garbled
                # instruction following).
                messages = []
                if request.system:
                    messages.append({"role": "system", "content": request.system})
                messages.append({"role": "user", "content": request.prompt or ""})

                accumulated = ""
                try:
                    # The engine owns the Arrow Native stepped build: for the
                    # native (BitNet) engine a long or artifact-shaped request
                    # is planned and continued in bounded chunks, and each
                    # finished chunk is yielded as it lands.  Other engines
                    # stream token by token exactly as before.
                    for chunk in LLAMACPP_ENGINE.chat_stream(
                        messages=messages,
                        max_tokens=request.max_tokens,
                        temperature=request.temperature,
                        repeat_penalty=request.repeat_penalty,
                        native_build=request.stepped,
                    ):
                        accumulated += chunk
                        yield json.dumps({"text": accumulated}) + "\n"
                finally:
                    # Unload the model once the stream ends (load -> use ->
                    # unload) unless the client keeps its burst alive via
                    # cleanup_after=False.
                    if (
                        request.cleanup_after is not False
                        and LLAMACPP_ENGINE is not None
                    ):
                        threading.Thread(
                            target=_unload_llamacpp_after_idle,
                            args=(_req_seq,),
                            daemon=True,
                        ).start()

        return StreamingResponse(stream_generator(), media_type="application/x-ndjson")
    except HTTPException as e:
        raise e
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/llamacpp/generate_stream")
async def llamacpp_generate_stream(request: ChatRequest):
    """Stream text generation: engine, Ollama or BYOK providers."""
    from AI import byok
    provider, _model = _resolve_provider(
        request.provider, request.model, _role_key_for(request))
    if provider and not byok.is_local_engine_id(provider):
        if provider == "ollama":
            return await generate_stream(
                _with(request, provider="ollama",
                      model=_model or request.model))
        return _byok_stream_response(request, provider, _model)
    if _model and _model != request.model:
        request = _with(request, model=_model)
    return await _llamacpp_stream_impl(
        _with(request, provider=provider, model=_model or request.model))


@app.get("/llamacpp/models")
async def llamacpp_list_models():
    """List available GGUF models"""
    try:
        return {"models": [dict(entry, type="gguf")
                           for entry in _gguf_model_files()]}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/llamacpp/start")
@_engine_locked
async def llamacpp_start_server(body: Dict[str, Any]):
    """Start llama.cpp server with specific model"""
    try:
        global LLAMACPP_ENGINE

        model_path = body.get("model_path", "")
        if not model_path or not os.path.exists(model_path):
            raise HTTPException(
                status_code=400, detail=f"Model not found: {model_path}"
            )

        # Guard: reject mmproj files passed as model path
        if os.path.basename(model_path).lower().startswith("mmproj-"):
            raise HTTPException(
                status_code=400,
                detail=(
                    f"The selected file is an mmproj projector "
                    f"({os.path.basename(model_path)}), not a language model. "
                    f"Please select the actual .gguf model file instead."
                ),
            )

        config = {
            "model_path": model_path,
            "server_port": _find_free_port(),
            "gpu_layers": int(body.get("gpu_layers", 0)),
            "threads": int(body.get("threads", -1)),
            # Placeholder — will be overridden below after model detection
            "context_size": 0,
            "kv_type": str(body.get("kv_type") or ""),
            "batch_size": int(body.get("batch_size", 2048)),
        }

        # Auto-detect mmproj for vision models
        mmproj_path = ""
        model_dir = os.path.dirname(model_path)
        if os.path.isdir(model_dir):
            for fname in os.listdir(model_dir):
                if fname.lower().startswith("mmproj-") and fname.lower().endswith(".gguf"):
                    candidate = os.path.join(model_dir, fname)
                    if os.path.exists(candidate):
                        mmproj_path = candidate
                        config["mmproj_path"] = mmproj_path
                        break

        LLAMACPP_ENGINE = LlamaCppEngine(config)

        # Classify model and set capability for proper server flags/routing
        try:
            from AI.gguf_model_info import classify_model
            model_capability = classify_model(model_path, mmproj_path)
            LLAMACPP_ENGINE.capability = model_capability
            _api_logger.info(
                "[/llamacpp/start] Model capability: type=%s, arch=%s",
                model_capability.model_type,
                model_capability.architecture,
            )

            # Safety: clear mmproj for text-only models
            if model_capability.model_type == "text" and LLAMACPP_ENGINE.mmproj_path:
                _api_logger.warning(
                    "[/llamacpp/start] Model is text-only - "
                    "clearing incompatible mmproj: %s",
                    LLAMACPP_ENGINE.mmproj_path,
                )
                LLAMACPP_ENGINE.mmproj_path = ""

            # Auto-detect context size from model metadata
            if model_capability.context_size > 0:
                caller_ctx = int(body.get("context_size", 0))
                # 0 (or unset) means the model's native training context —
                # passed through as 0 so the engine applies its RAM-aware
                # cap at start_server.  A positive caller value is capped
                # by the native context.
                effective_ctx = (
                    0
                    if not caller_ctx or caller_ctx <= 0
                    else min(caller_ctx, model_capability.context_size)
                )
                LLAMACPP_ENGINE.context_size = effective_ctx
                _api_logger.info(
                    "[/llamacpp/start] Context: %s (caller: %d, native: %d)",
                    "native (RAM-capped at start)" if effective_ctx == 0 else effective_ctx,
                    caller_ctx,
                    model_capability.context_size,
                )
        except Exception as _cap_exc:
            _api_logger.warning(
                "[/llamacpp/start] Capability detection failed: %s", _cap_exc
            )

        # Safeguard: if context_size was never set (detection failed),
        # fall back to the caller-provided value; 0 = native model context.
        if LLAMACPP_ENGINE.context_size <= 0:
            LLAMACPP_ENGINE.context_size = int(body.get("context_size", 0)) or 0

        if not LLAMACPP_ENGINE.start_server(blocking=True):
            raise HTTPException(
                status_code=503, detail="Failed to start llama.cpp server"
            )

        return {"status": "started", "url": LLAMACPP_ENGINE.server_url}
    except HTTPException as e:
        raise e
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/llamacpp/stop")
@_engine_locked
async def llamacpp_stop_server():
    """Stop llama.cpp server"""
    try:
        global LLAMACPP_ENGINE

        if LLAMACPP_ENGINE:
            LLAMACPP_ENGINE.stop_server()
            return {"status": "stopped"}
        return {"status": "not_running"}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/llamacpp/status")
@_engine_locked
async def llamacpp_status():
    """Get llama.cpp server status"""
    try:
        global LLAMACPP_ENGINE

        if LLAMACPP_ENGINE:
            return LLAMACPP_ENGINE.get_server_info()
        return {"status": "not_initialized"}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


# ========== End Llama.cpp Endpoints ==========


OLLAMA_ENGINE = None  # Optional[OllamaEngine] when available
LLAMACPP_ENGINE: Optional[LlamaCppEngine] = None
SETTINGS: Any = None

# ---------------------------------------------------------------------------
# llama.cpp model lifecycle: sequential load -> use -> unload (burst-scoped)
# ---------------------------------------------------------------------------
# Every inference request bumps this counter.  A scheduled unload only fires
# if NO newer request has started in the meantime, so a just-started request
# never gets its server killed out from under it.  The model is released when
# the BURST that used it finishes — not on a fixed idle clock:
#   - Node-execution clients keep the model through their whole burst by
#     sending cleanup_after=False on every call (the executor does this for a
#     node's consolidation probes + main generation + recursion), so a slow
#     probe never gets its server unloaded underneath it.
#   - When the burst is done the client fires one explicit /llamacpp/release,
#     which schedules the (seq-guarded) unload immediately.
#   - Clients that do not manage bursts keep the old per-call behavior: the
#     unload is scheduled right after the response and fires as soon as no
#     newer request claimed the engine (opt-in grace below).
# The old unconditional "keep the server resident forever" behavior
# OOM-crashed big-model workflows such as Handle nodes on low-RAM machines and
# leaked llama-server/mtmd-cli processes at app exit; the fixed 20s idle clock
# that replaced it unloaded MID-burst on slow/CPU-first runs (the consolidation
# pause between probe phases), forcing a reload that re-ran the RAM-aware
# context cap while the embedding server was resident — collapsing the context
# window to its 1024-token floor and 400-rejecting every subsequent probe.
_LLAMACPP_REQUEST_SEQ = 0
# Optional operator grace AFTER a request finishes before the model is unloaded
# (LLAMACPP_KEEP_ALIVE_SECONDS).  Default 0: unload as soon as the request that
# scheduled it is done and no newer request has claimed the engine.
_LLAMACPP_UNLOAD_IDLE_SECONDS = float(
    os.getenv("LLAMACPP_KEEP_ALIVE_SECONDS", "0") or 0
)
# Ref-counted RESIDENT hold on the generation server.  ``cleanup_after=False``
# keeps the model for one client's burst, but any other client's request - or
# its /llamacpp/release - still unloads it mid-pass.  A form pass runs for
# minutes and asks the same model once per field: under the burst policy every
# field paid a llama-server start (~3.5 s) AND a full prompt re-prefill,
# because no KV state survived to be reused (live: 29 starts / 121.9 s of pure
# startup in a 44 min pass, 30 s of prefill for a 2-char reply).  A hold makes
# the server resident for the pass, which is what lets --cache-reuse / --keep
# carry the evidence prefix from one field to the next.  Below
# ``LOOPER_RESIDENT_BUDGET_MB`` the hold is refused and the burst policy stands
# (see ``AI/engine_residency.py``).
_LLAMACPP_HOLDS = 0
_LLAMACPP_HOLD_LOCK = threading.Lock()


def _record_hold(held: bool) -> None:
    """One numeric sample per hold change (the Logs charts read this)."""
    try:
        from AI import engine_metrics as _metrics
        _metrics.record("engine_hold",
                        engine_code=_metrics.engine_code("llama"),
                        held=1 if held else 0, depth=_LLAMACPP_HOLDS)
    except Exception:
        pass


def hold_llamacpp() -> bool:
    """Pin the generation server for one node execution; False = refused.

    The AI Settings toggle (``LLAMA_CPP.keep_engines_loaded``) overrides the
    RAM budget gate -- see ``AI/engine_residency.py``.
    """
    global _LLAMACPP_HOLDS
    try:
        from AI.engine_residency import resident_allowed
        if not resident_allowed():
            _api_logger.info("[llamacpp] hold refused: resident budget")
            _record_hold(False)
            return False
    except Exception:
        pass
    with _LLAMACPP_HOLD_LOCK:
        _LLAMACPP_HOLDS += 1
    _record_hold(True)
    return True


def unhold_llamacpp() -> None:
    """Drop one hold; the last one schedules the unload it was standing in for."""
    global _LLAMACPP_HOLDS
    with _LLAMACPP_HOLD_LOCK:
        _LLAMACPP_HOLDS = max(0, _LLAMACPP_HOLDS - 1)
        depth = _LLAMACPP_HOLDS
    _record_hold(depth > 0)
    if depth:
        return
    with _LLAMACPP_LIFECYCLE_LOCK:
        engine = LLAMACPP_ENGINE
        if engine is None or not getattr(engine, "is_running", False):
            return
        seq = _bump_llamacpp_request_seq()
        threading.Thread(target=_unload_llamacpp_after_idle,
                         args=(seq,), daemon=True).start()


def llamacpp_held() -> bool:
    """True while a node execution is holding the generation server."""
    return _LLAMACPP_HOLDS > 0


def _bump_llamacpp_request_seq() -> int:
    """Mark a new inference request; returns the seq the unloader compares."""
    global _LLAMACPP_REQUEST_SEQ
    _LLAMACPP_REQUEST_SEQ += 1
    return _LLAMACPP_REQUEST_SEQ


def _unload_llamacpp_after_idle(seq_at_schedule: int) -> None:
    """Stop the llama.cpp server once the request/burst that used it is done.

    Runs in a background thread (never blocks the event loop) and takes the
    lifecycle lock, so it can never race an in-flight generation or a reinit.
    Guards:
    - lock: serialized against ensure/generate/release — a running generation
      holds the lock for its whole duration, so the server is never stopped
      out from under it;
    - seq check: if a newer request started after this one was scheduled,
      the model stays loaded for it;
    - process-identity check: only the exact server process this request
      used is stopped — a server a newer request has already spawned is
      left alone;
    - quick stop: terminate only that process, never sweep the port (the
      next request's start_server() does its own port cleanup), so a
      concurrently starting server on the same port is never killed.
    """
    global LLAMACPP_ENGINE, _LLAMACPP_REQUEST_SEQ
    # Optional operator grace; 0 (default) unloads as soon as the burst ends.
    if _LLAMACPP_UNLOAD_IDLE_SECONDS > 0:
        time.sleep(_LLAMACPP_UNLOAD_IDLE_SECONDS)
    with _LLAMACPP_LIFECYCLE_LOCK:
        if _LLAMACPP_HOLDS > 0:
            # A node execution is holding the server (a form pass asks the same
            # model once per field).  The last unhold schedules this unload.
            return
        if _LLAMACPP_REQUEST_SEQ != seq_at_schedule:
            return  # a newer request is using the engine - keep it loaded
        engine = LLAMACPP_ENGINE
        if engine is None:
            return
        proc = getattr(engine, "server_process", None)
        if proc is None:
            return
        if getattr(engine, "server_process", None) is not proc:
            return  # a newer server took over - do not touch it
        try:
            engine.stop_server(quick=True)
            _api_logger.info(
                "[llamacpp] Model unloaded (load -> use -> unload per burst)"
            )
        except Exception as exc:
            _api_logger.warning("[llamacpp] Model unload failed: %s", exc)


def _shutdown_llamacpp() -> None:
    """Stop every llama.cpp server owned by this process at exit."""
    global LLAMACPP_ENGINE
    if LLAMACPP_ENGINE is not None:
        try:
            LLAMACPP_ENGINE.stop_server()
            _api_logger.info("[llamacpp] Engine stopped at exit")
        except Exception as exc:
            _api_logger.warning("[llamacpp] Engine stop failed at exit: %s", exc)
        finally:
            LLAMACPP_ENGINE = None
    try:
        llama_cpp_manager.stop_all()
    except Exception:
        pass


atexit.register(_shutdown_llamacpp)


@app.on_event("shutdown")
async def shutdown_event():
    """Best-effort teardown when the gateway stops: stop the llama.cpp engine
    (and the sibling burst engines) so a graceful gateway stop never leaves a
    llama-server behind.  Complements the atexit hook — atexit only fires on
    a clean process exit, and a stopped/restarted gateway can otherwise leak
    its child server."""
    try:
        _shutdown_llamacpp()
    except Exception as _sd_exc:
        _api_logger.debug("llamacpp shutdown skipped: %s", _sd_exc)
    try:
        from AI import embedding_server as _emb
        _emb.release(wait=0.0)
    except Exception:
        pass


def _apply_residency_toggle_from_config() -> None:
    """Apply the AI Settings toggle in THIS process (the gateway).

    The gateway is a subprocess of the app, so main.py's ``set_resident_mode``
    never reaches it; without this the generation holds fall back to the RAM
    budget gate even when the operator forced the resident set on.
    """
    try:
        from AI.config_loader import get_keep_engines_loaded
        from AI.engine_residency import set_resident_mode
        _keep = get_keep_engines_loaded()
        if _keep is not None:
            set_resident_mode(_keep)
            _api_logger.info(
                "[residency] gateway toggle applied: keep_engines_loaded=%s",
                _keep,
            )
    except Exception as exc:  # noqa: BLE001 - never breaks gateway startup
        _api_logger.debug("residency toggle from config skipped: %s", exc)


@app.on_event("startup")
async def startup_event():
    global OLLAMA_ENGINE, LLAMACPP_ENGINE, SETTINGS

    _apply_residency_toggle_from_config()

    # Initialize Ollama Engine (using settings from LoOper config or defaults)
    try:
        try:
            from AI.settings import OllamaSettings, Settings

            SETTINGS = Settings()
        except ImportError:
            # Fallback for frozen builds or flat structure
            from settings import OllamaSettings, Settings

            SETTINGS = Settings()
    except ImportError:
        # Fallback if settings.py isn't fully integrated yet
        class MockSettings:
            pass

        SETTINGS = MockSettings()
        SETTINGS.ollama = MockSettings()
        SETTINGS.ollama.base_url = os.getenv("OLLAMA_HOST", "http://localhost:11434")

    if OllamaEngine is not None:
        try:
            OLLAMA_ENGINE = OllamaEngine(
                SETTINGS.ollama if hasattr(SETTINGS, "ollama") else None
            )
        except Exception as e:
            print(f"Warning: Failed to create Ollama engine: {e}")
            OLLAMA_ENGINE = None
    else:
        OLLAMA_ENGINE = None

    # Initialize llama.cpp Engine
    #
    # FIRST reap orphans: a crashed/killed previous run leaves llama-server /
    # llama-embedding children alive (Windows children outlive the parent).
    # They keep their models in RAM, and the next run picks a FRESH port
    # (the old one is still bound), so on a long multi-LLM chain the orphans'+
    # new server's memory OOMs the box.  At startup nothing of ours is up
    # yet, so every llama.cpp binary is an orphan.  Scoped to LLAMA_BIN_NAMES.
    try:
        _reaped = reap_orphan_llama_servers(_api_logger)
        if _reaped:
            _api_logger.info(
                "[LLAMA.CPP] Reaped %d orphaned llama.cpp process(es) "
                "from a previous run", _reaped,
            )
    except Exception as _reap_exc:
        _api_logger.debug("Orphan reap skipped: %s", _reap_exc)

    try:
        print("[LLAMA.CPP] Reading llamacpp configuration...")
        # Use config_loader which handles frozen-build path resolution
        try:
            from AI.config_loader import get_llamacpp_config
        except ImportError:
            get_llamacpp_config = lambda: {
                "enabled": False, "model_path": "",
                "server_port": 9090, "gpu_layers": 0,
                "threads": -1, "context_size": 0, "batch_size": 2048,
            }
        llamacpp_config = get_llamacpp_config().copy()

        # Resolve model_path — it may be just a filename in bundled configs.
        # Absolute paths come from source-tree configs; basenames come from
        # patched build configs.  Both need to resolve to the actual file.
        model_path = llamacpp_config.get("model_path", "")
        if model_path and not os.path.isabs(model_path):
            from AI.config_loader import get_models_dir
            resolved = os.path.join(get_models_dir(), model_path)
            if os.path.exists(resolved):
                llamacpp_config["model_path"] = resolved
                _api_logger.info(
                    "Resolved model filename '%s' -> '%s'", model_path, resolved
                )

        if llamacpp_config.get("enabled", False) and llamacpp_config.get("model_path"):
            # The engine's config port (8081) collides with the AGENT WEB
            # SERVER, which binds 127.0.0.1:8081 in THIS same process — the
            # port-scoped cleanup then refuses to kill it and start_server()
            # times out with 503 "Failed to start llama.cpp server".  Allocate
            # a real free port (>=9090), exactly like the lazy
            # /llamacpp/generate path does.
            llamacpp_config["server_port"] = _find_free_port()
            LLAMACPP_ENGINE = LlamaCppEngine(llamacpp_config)
            print(
                f"[LLAMA.CPP] Engine initialized with model: {llamacpp_config['model_path']}"
            )
        else:
            print("[LLAMA.CPP] Engine disabled or model not configured")
            LLAMACPP_ENGINE = None
    except Exception as e:
        print(f"Warning: Failed to create llama.cpp engine: {e}")
        LLAMACPP_ENGINE = None

    async def _init_engines_in_background():
        global OLLAMA_ENGINE
        try:
            if OLLAMA_ENGINE is not None:
                await OLLAMA_ENGINE.initialize()
        except Exception as e:
            print(f"Warning: Failed to initialize Ollama engine: {e}")

    try:
        asyncio.create_task(_init_engines_in_background())
    except Exception as e:
        print(f"Warning: Failed to start background engine initialization: {e}")


if __name__ == "__main__":
    bind_host = os.getenv("API_BIND_HOST") or "0.0.0.0"
    port = int(os.getenv("API_PORT", "8000"))

    print(f"Starting Arrow API Gateway on {bind_host}:{port}")

    # Start model bootstrap in background so API binds immediately
    def _run_bootstrap_async():
        try:
            print("[BOOTSTRAP] Starting background model bootstrap...")
            bootstrap_required_models()
            print("[BOOTSTRAP] Background model bootstrap completed.")
        except Exception as e:
            print(f"[BOOTSTRAP] Background bootstrap error: {e}")

    try:
        threading.Thread(target=_run_bootstrap_async, daemon=True).start()
    except Exception as e:
        print(f"[BOOTSTRAP] Failed to start background bootstrap thread: {e}")

    # Unified telemetry: let uvicorn loggers propagate to the root dispatch
    # (colorized console + logs/automation.log + session md).
    # log_config MUST be None: uvicorn's dictConfig calls
    # logging._clearExistingHandlers(), which CLOSES the app's file/session
    # handlers and silently drops every later record from disk.  None keeps
    # uvicorn's default propagate=True so its logs still reach the handlers.
    uvicorn.run(
        app,
        host=bind_host,
        port=port,
        reload=False,
        log_level="info",
        log_config=None,
    )
