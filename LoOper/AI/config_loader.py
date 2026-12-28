# AI/config_loader.py

import os
import sys
import json
import shutil
from typing import Dict, Any, List, Tuple, Optional


# In frozen builds, __file__ may resolve to a different path than where
# data files are bundled.  Search multiple candidate locations.
def _find_config_path() -> str:
    # Default: next to this module
    candidates = [os.path.join(os.path.dirname(__file__), "config.json")]
    if getattr(sys, "frozen", False):
        exe_dir = os.path.dirname(sys.executable)
        for prefix in ["", "_internal", "arrow", os.path.join("_internal", "arrow"), os.path.join("_internal", "LoOper")]:
            candidates.append(os.path.join(exe_dir, prefix, "AI", "config.json"))
        # One-file builds: everything is inside sys._MEIPASS
        meipass = getattr(sys, "_MEIPASS", None)
        if meipass:
            for prefix in ["", "LoOper"]:
                candidates.append(os.path.join(meipass, prefix, "AI", "config.json"))
    for p in candidates:
        normalized = os.path.normpath(p)
        if os.path.isfile(normalized):
            return normalized
    return candidates[0]  # fall back to default


_CONFIG_PATH = _find_config_path()


def get_config_path() -> str:
    """Return the resolved AI config.json path."""
    return _CONFIG_PATH


def _frozen_root() -> str:
    """The folder that holds arrow.exe (NOT _internal)."""
    return os.path.dirname(sys.executable)


# Everything that may live in <install>/AI/models.  This is the build's asset
# list, not a hint: an update REPLACES the engine and its assets (only chains
# and workspaces survive), so sync_models_dir() deletes any other .gguf here -
# files an older build shipped, and files a previous lazy download left behind.
# Keep it equal to the paths in build_pipeline/LoOperApp.spec
# (_bundled_model_files); tests/test_models_dir_unify.py fails if they drift.
BUNDLED_MODEL_FILES = (
    "BitNet-b1.58-2B-4T/ggml-model-i2_s.gguf",
    "laya-GGUF/laya_english_ud_q4_k_m.gguf",
    "laya-GGUF/laya_english_q8_0.gguf",
    "LFM2.5-VL-450M-GGUF/LFM2.5-VL-450M-Q8_0.gguf",
    "LFM2.5-VL-450M-GGUF/mmproj-LFM2.5-VL-450m-Q8_0.gguf",
    "LocateAnything-3B-Q8_0.gguf",
    "mmproj-LocateAnything-3B-BF16.gguf",
    "embeddinggemma-300M-Q8_0.gguf",
    "llama-3.2-3b-instruct-q8_0.gguf",
    # Not models, but they live in the same folder and must not be swept.
    "needle2/needle.exe",
    "README.txt",
)


def get_models_dir() -> str:
    """Return the ONE AI/models directory for llama.cpp GGUF model files.

    In source mode this is <project>/LoOper/AI/models/.
    In a compiled build it is <install>/AI/models, beside arrow.exe - the
    folder the installer writes the bundled GGUFs to.

    _internal is NOT consulted.  PyInstaller nests data files there, so the
    old "try _internal" fallbacks made the app read a second copies tree while
    the model picker listed the first one: a model showed up and then failed
    to load.  migrate_models_dir() folds any legacy copy into this folder.
    The directory may not exist yet — callers should create it if needed.
    """
    if getattr(sys, "frozen", False):
        return os.path.join(_frozen_root(), "AI", "models")
    # Source mode: this module lives at LoOper/AI/config_loader.py,
    # so models are in the sibling 'models' directory.
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), "models")


def llamacpp_models() -> List[str]:
    """The GGUFs the built-in engine can load, as models-dir relative paths.

    One scan shared by the model pickers, the chain executors and the compute
    pool: an mmproj file is a vision PROJECTOR, not a loadable model, so it is
    never a choice (the engine rejects it as --model).
    """
    models_dir = get_models_dir()
    found: List[str] = []
    for walk_root, _dirs, files in os.walk(models_dir):
        for name in files:
            if name.endswith(".gguf") and "mmproj" not in name.lower():
                rel = os.path.relpath(os.path.join(walk_root, name), models_dir)
                found.append(rel.replace("\\", "/"))
    return sorted(found)


def sync_models_dir() -> Tuple[List[str], List[str]]:
    """Make <install>/AI/models match THIS build exactly.

    Two jobs, one pass, frozen builds only:

    1. Fold a legacy _internal/AI/models tree in - builds that shipped the
       GGUFs as PyInstaller data left them under _internal, so the picker
       listed one tree and the engine loaded the other.  Files that already
       exist at the destination are never overwritten; the stale tree is
       removed.
    2. Sweep .gguf files that this build does not ship.  An update replaces
       the engine and its assets - chains and workspaces are the only things
       that carry over - so an old model must not survive as dead weight.

    Only *.gguf is swept, and only exact paths outside BUNDLED_MODEL_FILES.
    Returns (moved, removed) relative paths.  Source mode is untouched (a dev
    tree keeps whatever GGUFs it has).
    """
    if not getattr(sys, "frozen", False):
        return [], []
    dest = get_models_dir()
    allowed = {os.path.normcase(rel.replace("/", os.sep))
               for rel in BUNDLED_MODEL_FILES}
    moved: List[str] = []
    removed: List[str] = []
    root_dir = _frozen_root()

    for legacy in (
        os.path.join(root_dir, "_internal", "AI", "models"),
        os.path.join(root_dir, "_internal", "LoOper", "AI", "models"),
    ):
        if not os.path.isdir(legacy):
            continue
        for walk_root, _dirs, files in os.walk(legacy):
            for name in files:
                src = os.path.join(walk_root, name)
                rel = os.path.relpath(src, legacy)
                dst = os.path.join(dest, rel)
                if os.path.exists(dst):
                    continue
                try:
                    os.makedirs(os.path.dirname(dst), exist_ok=True)
                    shutil.move(src, dst)
                    moved.append(rel)
                except OSError:
                    continue
        shutil.rmtree(legacy, ignore_errors=True)

    if os.path.isdir(dest):
        for walk_root, _dirs, files in os.walk(dest):
            for name in files:
                if not name.lower().endswith(".gguf"):
                    continue
                full = os.path.join(walk_root, name)
                rel = os.path.relpath(full, dest)
                if os.path.normcase(rel) in allowed:
                    continue
                try:
                    os.remove(full)
                    removed.append(rel)
                except OSError:
                    continue
        # Leave no empty folders behind for models that no longer exist.
        for walk_root, dirs, _files in os.walk(dest, topdown=False):
            for name in dirs:
                try:
                    os.rmdir(os.path.join(walk_root, name))
                except OSError:
                    pass

    return moved, removed

def load_ai_config() -> Dict[str, Any]:
    """Load AI configuration from config file and environment variables"""
    config = {
        "API_PORT": "8000",
        "OLLAMA_HOST": "localhost",
        "OLLAMA_PORT": "11434",
        "API_TIMEOUT": "30",
        "AUTO_START_API": "false",
        "OVERWATCH_API_URL": "http://localhost:8001"
    }
    
    # Try to load from config file first
    file_config_loaded = False
    file_keys = set()
    if os.path.exists(_CONFIG_PATH):
        try:
            with open(_CONFIG_PATH, 'r', encoding='utf-8') as f:
                file_config = json.load(f)
                if isinstance(file_config, dict):
                    file_keys = set(file_config.keys())
                config.update(file_config)
                file_config_loaded = True
        except Exception as e:
            print(f"Warning: Failed to load AI config file: {e}")
    
    # Override with environment variables where appropriate
    for key in config.keys():
        env_value = os.getenv(key)
        if env_value is not None:
            if file_config_loaded and key in file_keys:
                continue
            config[key] = env_value

    # Drop the legacy Tailscale bridge keys (feature removed).  They can
    # linger in older config files and must not re-seed env vars.
    for stale in [k for k in config if k.startswith("TAILSCALE_")]:
        config.pop(stale, None)
        os.environ.pop(stale, None)
    
    # Set environment variables for current session
    for key, value in config.items():
        # Only set string values as environment variables
        # Skip nested dicts like LLAMA_CPP config
        if isinstance(value, str):
            os.environ[key] = value
        elif isinstance(value, (int, float, bool)):
            os.environ[key] = str(value)
        # Skip dict, list, and other complex types
    
    return config

def get_api_url() -> str:
    """Get the current API URL based on configuration (local gateway)."""
    config = load_ai_config()
    port = config.get("API_PORT", "8000")
    return f"http://localhost:{port}"

def should_auto_start_api() -> bool:
    """Check if API should be auto-started"""
    config = load_ai_config()
    return config.get("AUTO_START_API", "false").lower() == "true"

def get_llamacpp_config() -> Dict[str, Any]:
    """Get llama.cpp specific configuration"""
    config = load_ai_config()
    llamacpp_config = config.get("LLAMA_CPP", {})
    
    # Return default config if not specified
    # CPU-first defaults: gpu_layers 0 = Auto (offload only when the llama.cpp
    # binary reports a usable GPU device), threads -1 (auto), context 0 (native).
    if not llamacpp_config:
        return {
            "enabled": False,
            "llama_cpp_path": "LoOper/utils/llama.cpp",
            "default_model_path": "",
            "embedding_model_path": "embeddinggemma-300M-Q8_0.gguf",
            "server_port": 8081,
            "gpu_layers": 0,
            "threads": -1,
            "context_size": 0,
            "batch_size": 2048
        }
    
    return llamacpp_config


def get_keep_engines_loaded() -> Optional[bool]:
    """The AI Settings toggle: keep burst engines loaded between passes.

    Returns True/False when the operator chose a value, or None when the
    setting is absent (env/RAM budget gate decides).
    """
    cfg = get_llamacpp_config() or {}
    raw = cfg.get("keep_engines_loaded", None)
    if raw is None:
        return None
    if isinstance(raw, bool):
        return raw
    s = str(raw).strip().lower()
    if s in ("true", "1", "yes", "on"):
        return True
    if s in ("false", "0", "no", "off"):
        return False
    return None


def get_consumption_profile() -> Optional[str]:
    """The AI Settings consumption profile: low/mid/high/free, else None.

    None means "not configured": the caller falls back to the legacy
    ``keep_engines_loaded`` toggle (True=free, False=low) and finally to the
    safe default ``mid``.  An unrecognised value is treated as absent - a
    typo must never silently pin a machine to the burst policy.
    """
    cfg = get_llamacpp_config() or {}
    raw = cfg.get("consumption_profile", None)
    if raw is None:
        return None
    s = str(raw).strip().lower()
    return s if s in ("low", "mid", "high", "free") else None
