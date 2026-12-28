"""engine_options.py — the shared engine lists for the node dialogs' engine
combo boxes.

One source of truth for every engine selector in the app (LLM nodes, code
nodes, conditionals, form filler, the Code Node Studio): the built-in
llama.cpp engine and Arrow Native first, then every provider from ``AI.byok``
— Ollama among them, no longer the house default (the P2P compute pool is
listed but disabled — it serves no model yet).

Selecting a provider persists as a ``"<provider>:<model>"`` prefix on the
model field, which the local gateway dispatches; the engine is therefore
DERIVABLE from the stored model on load and no new chain field is needed.

All helpers are fail-open: without ``AI.byok`` the two legacy engines remain
and models pass through unchanged.
"""

#: Legacy labels kept verbatim: existing dialogs and chain files compare
#: ``currentText() == "llama.cpp"`` — providers are matched by item data.
_LEGACY_LABELS = {"llamacpp": "llama.cpp", "ollama": "Ollama"}

#: The bundled BitNet provider: a native engine with its own default model, so
#: selecting it needs no model pick (the engine brings the model).
ARROW_NATIVE = "arrow-native"
NATIVE_MODEL = "BitNet-b1.58-2B-4T/ggml-model-i2_s.gguf"


def _norm_engine(value):
    """Lowercased engine id with the ``llama.cpp`` spellings folded."""
    e = str(value or "").strip().lower()
    if e in ("llama.cpp", "llama_cpp"):
        e = "llamacpp"
    return e


def is_local_engine(value):
    """True for the built-in local engines (llamacpp + arrow-native)."""
    return _norm_engine(value) in ("llamacpp", ARROW_NATIVE)


def _byok():
    """Import AI.byok from either layout (source or frozen); None on failure."""
    try:
        from AI import byok
        return byok
    except Exception:
        return None


def engine_items():
    """``[(id, label, enabled)]`` in pick order (pool disabled, coming soon).

    The bundled engines first — llama.cpp is the default every picker opens
    on — then every provider in the manifest's pick order, Ollama included:
    it is one provider among the others, not the principal.  Labels for the
    two legacy engines stay short so the dialogs' existing string
    comparisons keep working.
    """
    items = [("llamacpp", _LEGACY_LABELS["llamacpp"], True),
             (ARROW_NATIVE, "Arrow Native", True)]
    b = _byok()
    if b is None:
        items.append(("ollama", _LEGACY_LABELS["ollama"], True))
        return items
    try:
        for choice in b.provider_choices(include_disabled=True):
            pid = str(choice.get("id") or "")
            if not pid or pid == "llamacpp" or pid == ARROW_NATIVE:
                continue
            items.append((pid, str(choice.get("label") or pid),
                          not bool(choice.get("coming_soon"))))
    except Exception:
        pass
    return items


def fill_engine_combo(combo, current_id=""):
    """Populate an engine combo (kept in sync with the AI Settings dialog).

    Each item carries its provider id in the user data; the coming-soon pool
    entry is added disabled so it is visible but unpickable.
    """
    combo.blockSignals(True)
    try:
        combo.clear()
        for eid, label, enabled in engine_items():
            combo.addItem(label, eid)
            index = combo.count() - 1
            try:
                if not enabled:
                    combo.model().item(index).setEnabled(False)
            except Exception:
                pass
        if current_id:
            select_engine(combo, current_id)
        if combo.currentIndex() < 0 and combo.count():
            combo.setCurrentIndex(0)
    finally:
        combo.blockSignals(False)


def engine_id(combo):
    """The selected engine's runtime id (never raises)."""
    try:
        data = combo.currentData()
        if isinstance(data, str) and data:
            return data
    except Exception:
        pass
    text = ""
    try:
        text = str(combo.currentText() or "")
    except Exception:
        return "llamacpp"
    for eid, label, _enabled in engine_items():
        if text == label:
            return eid
    low = text.strip().lower()
    if low in ("", "llama.cpp", "llama_cpp", "llamacpp"):
        return "llamacpp"
    if low in ("ollama",):
        return "ollama"
    return low


def select_engine(combo, engine_id_value):
    """Select an engine by id (falls back to llama.cpp when unknown)."""
    target = str(engine_id_value or "").strip().lower()
    if target in ("llama.cpp", "llama_cpp"):
        target = "llamacpp"
    combo.blockSignals(True)
    try:
        for i in range(combo.count()):
            if combo.itemData(i) == target:
                combo.setCurrentIndex(i)
                return
        combo.setCurrentIndex(0)
    finally:
        combo.blockSignals(False)


# ponytail: one resolution order for the dialog AND the executor, so a
# reopened node can never disagree with what the run actually does.
def engine_from_config(engine_hint="", use_llamacpp=False, model=""):
    """The engine a stored config means (never raises).

    Order: a provider prefix on the model wins (it IS the routing), then an
    explicit provider engine hint, then the legacy ``use_llamacpp`` flag.
    """
    hint = str(engine_hint or "").strip().lower()
    if hint in ("llama.cpp", "llama_cpp"):
        hint = "llamacpp"
    if hint == ARROW_NATIVE:
        return ARROW_NATIVE
    # Ollama is a provider now, so an explicit hint still wins - without this
    # it would fall through to the llama.cpp default below.
    if hint == "ollama":
        return "ollama"
    b = _byok()
    if b is not None:
        try:
            prefix, _bare = b.split_model_ref(model)
            if prefix:
                return prefix
        except Exception:
            pass
        if hint and hint not in ("", "llamacpp"):
            try:
                if b.is_provider_id(hint):
                    return hint
            except Exception:
                pass
    # The house default: the bundled engines, never a server the user has to
    # install first.  An Ollama install keeps working through its own hint or
    # an ``ollama:`` model prefix.
    return "llamacpp"


def _is_gguf(text):
    """A local engine model: the gateway lists GGUFs as bare file names."""
    return str(text or "").strip().lower().endswith(".gguf")


def models_for_engine(models, engine_id_value):
    """Filter a merged model list to the models the selected engine serves.

    The gateway's ``/models`` merges the llama.cpp GGUFs on disk, the Ollama
    tags and every configured provider's ``provider:model`` entries; a picker
    must not mix them.  So:

    * ``llamacpp`` keeps the ``.gguf`` file names and nothing else;
    * Ollama keeps the bare tags (never a GGUF, never a provider entry) and
      shows an ``ollama:`` prefix without it;
    * a provider keeps only its own ``provider:model`` entries.

    Anything else passes through unchanged.  Used by every model Refresh and
    engine switch in the app.
    """
    engine = str(engine_id_value or "").strip().lower()
    if engine in ("llama.cpp", "llama_cpp"):
        engine = "llamacpp"
    if engine == ARROW_NATIVE:
        # Native: no user model to pick — the engine carries its own.
        return [NATIVE_MODEL]
    if not engine:
        return [str(m) for m in (models or [])]
    b = _byok()
    out = []
    for m in models or ():
        text = str(m)
        prefix, bare = "", text
        if b is not None:
            try:
                prefix, bare = b.split_model_ref(text)
            except Exception:
                prefix, bare = "", text
        if engine == "llamacpp":
            if not prefix and _is_gguf(text) and text not in out:
                out.append(text)
        elif engine == "ollama":
            if not prefix and not _is_gguf(text):
                if text not in out:
                    out.append(text)
            elif prefix == "ollama" and bare and bare not in out:
                out.append(bare)
        elif prefix == engine and text not in out:
            out.append(text)
    return out


# ── KV cache quantization (every LLM picker shares these) ────────────
#: KV cache quant choices as (label, value).  "" = Auto (the global default,
#: i.e. the ``LOOPER_LLAMACPP_KV_TYPE`` env value the engine falls back to).
#: Quantises the cache, never the model weights.  ``-ctk``/``-ctv`` accept
#: exactly f32/f16/bf16/q8_0/q5_1/q5_0/q4_1/q4_0.
KV_CHOICES = (
    ("Auto (default)", ""),
    ("q8_0 — 1 B/elem", "q8_0"),
    ("f16 — 2 B/elem", "f16"),
    ("bf16 — 2 B/elem", "bf16"),
    ("q5_1 — 0.75 B/elem", "q5_1"),
    ("q5_0 — 0.69 B/elem", "q5_0"),
    ("q4_1 — 0.63 B/elem", "q4_1"),
    ("q4_0 — 0.56 B/elem", "q4_0"),
    ("f32 — 4 B/elem", "f32"),
)


def fill_kv_combo(combo, current=""):
    """Populate a KV-quantization combo and select *current* ("" = auto)."""
    combo.blockSignals(True)
    try:
        combo.clear()
        for label, value in KV_CHOICES:
            combo.addItem(label, value)
        set_kv_value(combo, current)
    finally:
        combo.blockSignals(False)


def set_kv_value(combo, value):
    """Select a KV value by id (falls back to Auto when unknown)."""
    target = str(value or "").strip().lower()
    combo.blockSignals(True)
    try:
        for i in range(combo.count()):
            if str(combo.itemData(i) or "").strip().lower() == target:
                combo.setCurrentIndex(i)
                return
        combo.setCurrentIndex(0)
    finally:
        combo.blockSignals(False)


def kv_value(combo):
    """The selected KV value ("" = auto); never raises."""
    try:
        data = combo.currentData()
        return str(data) if data is not None else ""
    except Exception:
        return ""


def kv_fit_text(model_path, level):
    """One-line RAM-fit estimate for a GGUF at a KV level, or ""."""
    try:
        import os
        from AI.config_loader import get_models_dir
        from AI.gguf_model_info import (
            fit_context_to_ram, read_model_context_size, read_model_kv_params)
        from AI.engine_metrics import kv_elem_bytes
        import psutil
        path = str(model_path or "").strip()
        if not path:
            return ""
        if not os.path.isabs(path):
            path = os.path.normpath(os.path.join(get_models_dir(), path))
        native = read_model_context_size(path) or 0
        kv = read_model_kv_params(path)
        if kv is None:
            return ""
        resolved = level or os.getenv("LOOPER_LLAMACPP_KV_TYPE", "q8_0") or "q8_0"
        effective, _capped = fit_context_to_ram(
            native or 1_000_000, path, kv,
            bytes_per_elem=kv_elem_bytes(resolved))
        shown = level or ("auto → " + resolved)
        return f"≈ {effective:,} tokens fit at {shown} ({native:,} native)"
    except Exception:
        return ""


def store_model(engine_id_value, model):
    """The model string to persist for an engine choice (never raises).

    A provider engine prefixes the model (``openai:gpt-4o-mini``) so the
    gateway routes it; a legacy engine DROPS a provider prefix (switching
    back to Ollama must actually stop routing to groq), while a model that
    already names the selected provider passes through unchanged.
    """
    engine = str(engine_id_value or "").strip().lower()
    if engine in ("llama.cpp", "llama_cpp"):
        engine = "llamacpp"
    if engine == ARROW_NATIVE:
        # Native: the model is the bundled BitNet GGUF, never a user pick.
        return NATIVE_MODEL
    b = _byok()
    if engine in ("", "ollama", "llamacpp"):
        if b is None:
            return model
        try:
            prefix, bare = b.split_model_ref(model)
        except Exception:
            return model
        if prefix and bare:
            return bare
        return model
    if b is None:
        return model
    try:
        return b.join_model_ref(engine, model)
    except Exception:
        return model


__all__ = [
    "engine_items", "fill_engine_combo", "engine_id", "select_engine",
    "engine_from_config", "store_model", "models_for_engine",
    "is_local_engine", "ARROW_NATIVE", "NATIVE_MODEL",
    "KV_CHOICES", "fill_kv_combo", "set_kv_value", "kv_value", "kv_fit_text",
]
