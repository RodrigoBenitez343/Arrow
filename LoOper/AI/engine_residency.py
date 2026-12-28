"""engine_residency.py — whether this machine can afford loaded burst engines.

The AI Settings dialog can also force the resident set on or off via the
``keep_engines_loaded`` toggle in the LLAMA_CPP config block; when set, the
toggle wins over the RAM budget gate.  The newer ``consumption_profile``
setting (low/mid/high/free) wins over BOTH: see :func:`consumption_profile`.

Laya (encoder) and the embedding server are burst resources: both are loaded
on first use and stopped once their burst ends, because a resident engine
starves the generation server's KV-cache allocation on a small box (measured
2026-09-23: a resident Laya collapsed the native context 262144 -> 1024 and
OOM'd the Vulkan KV slot).

That policy is right for a constrained machine and wasteful for any other: a
form pass pays one cold load per field (see the hold API in
``AI/laya_client.py`` and ``AI/embedding_server.py``).  This module answers the
one question that decides between the two policies:

    is there enough free RAM to keep the burst engines loaded?

The answer is a plain env budget so the operator can tune it per machine:

  ``LOOPER_RESIDENT_BUDGET_MB``  free MB required before an engine is pinned
                                 (default 5120; ``0`` or negative = always
                                 allow, which is how a big box forces the
                                 resident set regardless of measurements)

When psutil is missing the answer is ``False``: the burst policy is the safe
default, never a silent downgrade of anything the user asked for.
"""

import os

DEFAULT_BUDGET_MB = 5120


def budget_mb() -> int:
    """Free-MB threshold required before an engine may stay resident."""
    raw = (os.getenv("LOOPER_RESIDENT_BUDGET_MB")
           or "").strip()
    if not raw:
        return DEFAULT_BUDGET_MB
    try:
        return int(float(raw))
    except ValueError:
        return DEFAULT_BUDGET_MB


def available_mb() -> float:
    """System-wide available RAM in MB (0.0 when it cannot be read)."""
    try:
        import psutil
        return round(psutil.virtual_memory().available / (1024 * 1024), 1)
    except Exception:  # noqa: BLE001 - psutil is optional here
        return 0.0


def residents_allowed() -> bool:
    """True when the burst engines may be held loaded between requests."""
    need = budget_mb()
    if need <= 0:
        return True
    free = available_mb()
    return free > 0.0 and free >= need


# ── App-level override (AI Settings toggle) ────────────────────────────────
# None = unset (env-budget gate decides), True/False = forced.  Set at startup
# from the AI config and whenever the AI Settings dialog changes it, so the
# gate reflects the operator's choice without a restart.
_FORCED_RESIDENT = None


def set_resident_mode(force):
    """Force the resident policy: True (always hold), False (always burst),
    or None (fall back to the env/RAM budget gate)."""
    global _FORCED_RESIDENT
    _FORCED_RESIDENT = None if force is None else bool(force)


def resident_forced():
    """True when the toggle is enforced; False when the gate decides."""
    return _FORCED_RESIDENT is not None


def resident_allowed() -> bool:
    """True when the burst engines may be held loaded between requests.

    The consumption profile decides first (low = never hold, free = always
    hold); mid/high fall through to the AI Settings toggle when set, else the
    RAM-budget gate.
    """
    profile = consumption_profile()
    if profile == "low":
        return False
    if profile == "free":
        return True
    if _FORCED_RESIDENT is not None:
        return _FORCED_RESIDENT
    return residents_allowed()


# ── Consumption profiles (low / mid / high / free) ───────────────────────
# The middle ground between the two toggle poles: how eagerly the chain
# executor may keep engines loaded AHEAD of the node that needs them.  The
# ladder depth per profile lives here so the executor and the settings dialog
# agree on one vocabulary.
PROFILES = ("low", "mid", "high", "free")

#: How many ladder steps ahead mid/high prefetch; low is pure burst (0) and
#: free preloads at chain start instead (its own path, depth 0).
LOOKAHEAD_STEPS = {"low": 0, "mid": 1, "high": 3, "free": 0}

_PROFILE_OVERRIDE = None


def set_profile(profile):
    """Force the consumption profile at runtime (dialog push to a process).

    An unknown/empty value clears the override so config decides again.
    """
    global _PROFILE_OVERRIDE
    cleaned = str(profile or "").strip().lower()
    _PROFILE_OVERRIDE = cleaned if cleaned in PROFILES else None


def profile_forced() -> bool:
    """True when a runtime override is in effect (config would lose)."""
    return _PROFILE_OVERRIDE is not None


def consumption_profile() -> str:
    """The active consumption profile: always one of :data:`PROFILES`.

    Resolution order: runtime override → ``LLAMA_CPP.consumption_profile`` in
    config → the legacy ``keep_engines_loaded`` toggle (True=free, False=low)
    → ``mid`` (the safe middle: lookahead only, holds still gated by RAM).
    """
    if _PROFILE_OVERRIDE is not None:
        return _PROFILE_OVERRIDE
    try:
        try:
            from AI.config_loader import get_consumption_profile
        except ImportError:
            from config_loader import get_consumption_profile
        profile = get_consumption_profile()
        if profile in PROFILES:
            return profile
    except Exception:  # noqa: BLE001 - config is optional at this layer
        pass
    try:
        try:
            from AI.config_loader import get_keep_engines_loaded
        except ImportError:
            from config_loader import get_keep_engines_loaded
        keep = get_keep_engines_loaded()
        if keep is True:
            return "free"
        if keep is False:
            return "low"
    except Exception:  # noqa: BLE001
        pass
    return "mid"


def lookahead_steps() -> int:
    """How many ladder steps ahead the executor prefetches for this profile."""
    return LOOKAHEAD_STEPS.get(consumption_profile(), 1)
