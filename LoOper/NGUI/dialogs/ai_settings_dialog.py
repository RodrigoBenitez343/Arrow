# dialogs/ai_settings_dialog.py

import json
import logging
import os
import re
import subprocess
import sys
import threading
import time

import requests
from PyQt5.QtCore import Qt, QThread, QTimer, pyqtSignal
from PyQt5.QtGui import QFont
from PyQt5.QtWidgets import (
    QComboBox,
    QDialogButtonBox,
    QFormLayout,
    QGroupBox,
    QHeaderView,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QSpinBox,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

from ..constants import (ACCENT_COLOR, DARK_GREY, LIGHT_GREY, MEDIUM_GREY, TEXT_COLOR, TEXT_SECONDARY, TEXT_MUTED,
                         HAIRLINE, BTN_PRIMARY_TEXT)
from ..i18n import _
from .base_dialog import ModernDialog, UserGuideDialog
from .toggle_switch import ModernToggle

logger = logging.getLogger(__name__)


def _pool_api():
    """``(pool, updater)`` from either layout (source tree or frozen)."""
    try:
        import pool
        import updater
        return pool, updater
    except ImportError:
        pass
    try:
        from LoOper import pool, updater
        return pool, updater
    except Exception:
        return None, None


def _gigabytes(ram_mb):
    try:
        return f"{int(ram_mb) / 1024:.0f} GB"
    except Exception:
        return "-"


def _hardware_text(entry):
    """``32 cores · 64 GB · RTX 4090`` for one pool record."""
    gpu = entry.get("gpu") if isinstance(entry, dict) else None
    suffix = f" · {gpu.get('name') or 'GPU'}" if gpu else ""
    return (f"{int((entry or {}).get('cores') or 0)} cores · "
            f"{_gigabytes((entry or {}).get('ramMb'))}{suffix}")


def _models_text(models):
    """``6: a.gguf, b.gguf (+2 more)`` — names only, never a path list dump."""
    models = [str(m) for m in (models or [])]
    if not models:
        return _("none")
    shown = ", ".join(models[:4])
    if len(models) > 4:
        shown += _(" (+{n} more)").format(n=len(models) - 4)
    return f"{len(models)}: {shown}"


def _byok_module():
    """Import AI.byok from either layout (source or frozen); None on failure."""
    try:
        from AI import byok
        return byok
    except Exception:
        pass
    try:
        ai_dir = os.path.normpath(
            os.path.join(os.path.dirname(__file__), "..", "..", "AI"))
        root = os.path.dirname(ai_dir)
        if root not in sys.path:
            sys.path.insert(0, root)
        from AI import byok
        return byok
    except Exception:
        return None


def _registry_api():
    """``model_registry`` from either layout (source or frozen); None on
    failure - the Model Distribution tab then says so instead of raising."""
    try:
        import model_registry
        return model_registry
    except ImportError:
        pass
    try:
        from LoOper import model_registry
        return model_registry
    except Exception:
        return None


def _bundled_binaries():
    """Which embedded llama.cpp binaries this build holds, by base name.

    The same names the engine trusts (``LLAMA_BIN_NAMES``): a missing
    llama-server means the house API cannot start at all, which is what the
    status line must show - the bundled engine is the default API now, so
    its health is checked locally, not by probing a server.
    """
    roots = [os.path.normpath(os.path.join(
        os.path.dirname(os.path.abspath(__file__)), "..", "..", "AI", "bin"))]
    if getattr(sys, "frozen", False):
        exe_dir = os.path.dirname(sys.executable)
        roots.append(os.path.join(exe_dir, "AI", "bin"))
        meipass = getattr(sys, "_MEIPASS", None)
        if meipass:
            roots.append(os.path.join(meipass, "LoOper", "AI", "bin"))
            roots.append(os.path.join(meipass, "bin"))
    try:
        from AI.llama_cpp_engine import LLAMA_BIN_NAMES
    except Exception:
        LLAMA_BIN_NAMES = ("llama-server.exe", "llama-server",
                           "llama-embedding.exe", "llama-embedding")
    found = set()
    for root in roots:
        if not os.path.isdir(root):
            continue
        try:
            names = {n.lower() for n in os.listdir(root)}
        except OSError:
            continue
        for binary in LLAMA_BIN_NAMES:
            low = str(binary).lower()
            if low in names:
                found.add(low[:-4] if low.endswith(".exe") else low)
    return sorted(found)


def _local_model_names():
    """The GGUFs the bundled engine can load, "name — size" per line.

    The disk scan the engine and the pickers share (``llamacpp_models``):
    what the status box lists is what llama.cpp can actually serve, never
    another provider's tags.
    """
    try:
        from AI.config_loader import llamacpp_models, get_models_dir
        rels = llamacpp_models()
    except Exception:
        return []
    out = []
    for rel in rels:
        size = ""
        try:
            nbytes = os.path.getsize(os.path.join(get_models_dir(), rel))
            if nbytes >= 1024 ** 3:
                size = " — %.1f GB" % (nbytes / 1024 ** 3)
            else:
                size = " — %.0f MB" % (nbytes / 1024 ** 2)
        except OSError:
            pass
        out.append(rel + size)
    return out


class RegistryJob(QThread):
    """Off-thread registry work: list / seed / pull.

    A pull moves gigabytes over the peer socket and a seed hashes them -
    neither may block the dialog, and ``model_registry`` raises on every
    user-initiated failure so the tab can say why.
    """

    done = pyqtSignal(str, dict)  # (task, {ok, result|message})

    def __init__(self, task, fn):
        super().__init__()
        self._task = task
        self._fn = fn

    def run(self):
        try:
            self.done.emit(self._task, {"ok": True, "result": self._fn()})
        except Exception as exc:
            self.done.emit(self._task, {"ok": False, "message": str(exc)})


class StatusCheckJob(QThread):
    """Off-thread API status check: the dialog thread never waits on a probe.

    The gateway health is a real HTTP call and the model list walks the
    models dir; both run here and land on the dialog through queued
    signals - the local half (binaries + GGUFs) is emitted first because
    it needs no server, the probe when it answers.
    """

    local_ready = pyqtSignal(str, list)  # (engine line, model names)
    gateway_ready = pyqtSignal(str)      # gateway status line

    def __init__(self, port):
        super().__init__()
        self._port = int(port)

    def run(self):
        binaries = _bundled_binaries()
        if binaries:
            engine_line = _("llama.cpp engine: {names} found").format(
                names=", ".join(binaries))
        else:
            engine_line = _(
                "llama.cpp engine: no bundled binaries found (AI/bin) - "
                "the default API cannot start")
        self.local_ready.emit(engine_line, _local_model_names())

        gateway_line = ""
        try:
            health_url = f"http://localhost:{self._port}/health"
            health_data = requests.get(health_url, timeout=5).json()
            if health_data.get("status") == "healthy":
                gateway_line = _("Gateway: healthy (port {port})").format(
                    port=self._port)
            else:
                gateway_line = _("Gateway: status {status}").format(
                    status=health_data.get("status"))
        except Exception:
            gateway_line = _("Gateway: not running")
        self.gateway_ready.emit(gateway_line)


class ProviderJob(QThread):
    """Off-thread model listing / connection test (network must not block UI)."""

    done = pyqtSignal(str, str, dict)  # (task, provider_id, result)

    def __init__(self, task, provider_id, settings):
        super().__init__()
        self._task = task
        self._provider_id = provider_id
        self._settings = settings

    def run(self):
        byok = _byok_module()
        if byok is None:
            self.done.emit(self._task, self._provider_id,
                           {"ok": False,
                            "message": _("Provider runtime unavailable.")})
            return
        try:
            if self._task == "models":
                models = byok.list_models(self._provider_id, self._settings)
                self.done.emit(self._task, self._provider_id,
                               {"ok": True, "models": [m["id"] for m in models]})
            else:
                result = byok.test_connection(self._provider_id, self._settings)
                self.done.emit(self._task, self._provider_id, result or {})
        except Exception as e:
            self.done.emit(self._task, self._provider_id,
                           {"ok": False, "message": str(e)})


class APIServerThread(QThread):
    status_update = pyqtSignal(str)
    error_occurred = pyqtSignal(str)

    def __init__(self):
        super().__init__()
        self.running = False
        self.server = None

    def run(self):
        try:
            self.running = True
            self.status_update.emit("Starting local API server...")
            # Force module reload so code changes are picked up.
            # Python caches modules; importlib.reload() must be called explicitly
            # for each module, since it does NOT cascade to sub-imports.
            import importlib

            if "AI.llama_cpp_engine" in sys.modules:
                del sys.modules["AI.llama_cpp_engine"]
            if "AI.api" in sys.modules:
                del sys.modules["AI.api"]

            from AI.api import app

            # Local-only API gateway; remote access now happens through
            # Agent Mode (Tailscale QR) instead of a Tailscale-exposed API.
            host = "127.0.0.1"
            port = int(os.getenv("API_PORT", "8000"))
            import uvicorn

            # Safe logging configuration for frozen environments
            log_config = {
                "version": 1,
                "disable_existing_loggers": False,
                "formatters": {
                    "default": {
                        "()": "uvicorn.logging.DefaultFormatter",
                        "fmt": "%(levelprefix)s %(message)s",
                        "use_colors": False,
                    },
                    "access": {
                        "()": "uvicorn.logging.AccessFormatter",
                        "fmt": '%(levelprefix)s %(client_addr)s - "%(request_line)s" %(status_code)s',
                        "use_colors": False,
                    },
                },
                "handlers": {
                    "default": {
                        "formatter": "default",
                        "class": "logging.StreamHandler",
                        "stream": "ext://sys.stdout",
                    },
                    "access": {
                        "formatter": "access",
                        "class": "logging.StreamHandler",
                        "stream": "ext://sys.stdout",
                    },
                },
                "loggers": {
                    "uvicorn": {
                        "handlers": ["default"],
                        "level": "INFO",
                        "propagate": False,
                    },
                    "uvicorn.error": {"level": "INFO"},
                    "uvicorn.access": {
                        "handlers": ["access"],
                        "level": "INFO",
                        "propagate": False,
                    },
                },
            }

            # In some frozen environments, uvicorn formatters might fail to load via string.
            # We can try to provide the actual classes if they are importable.
            try:
                import uvicorn.logging

                log_config["formatters"]["default"]["()"] = (
                    uvicorn.logging.DefaultFormatter
                )
                log_config["formatters"]["access"]["()"] = (
                    uvicorn.logging.AccessFormatter
                )
            except Exception:
                # Fallback to standard logging formatters if uvicorn's are not found
                log_config["formatters"]["default"] = {
                    "format": "%(levelname)s: %(message)s"
                }
                log_config["formatters"]["access"] = {
                    "format": "%(levelname)s: %(message)s"
                }

            config = uvicorn.Config(
                app, host=host, port=port, log_level="info", log_config=log_config
            )
            self.server = uvicorn.Server(config)
            self.status_update.emit(f"Uvicorn starting on {host}:{port}")
            self.server.run()
            if self.running:
                self.error_occurred.emit("API server stopped")
        except Exception as e:
            self.error_occurred.emit(str(e))

    def stop(self):
        self.running = False
        try:
            if self.server:
                self.server.should_exit = True
        except Exception:
            pass


class AISettingsDialog(ModernDialog):
    """Dialog for configuring AI settings"""

    def __init__(self, parent=None):
        super().__init__(parent, title=_("AI Settings"), help_topic="general")
        self.setModal(True)

        # Style logic moved to ModernDialog

        # Server thread
        self.server_thread = None

        self.status_timer = QTimer()
        self.status_timer.timeout.connect(self.check_api_status)

        self.setup_ui()
        self.load_settings()
        self._load_byok_into_ui()
        self._load_description_settings()
        self._load_pool_ui()

        # Check API status
        QTimer.singleShot(100, self.check_api_status)

    def _open_user_guide(self, topic):
        dlg = UserGuideDialog(self, topic=topic)
        dlg.exec_()

    def _make_help_button(self, topic):
        btn = QPushButton("?")
        btn.setFixedSize(24, 24)
        btn.setCursor(Qt.PointingHandCursor)
        btn.setStyleSheet(f"""
            QPushButton {{
                color: {TEXT_COLOR};
                background: transparent;
                border: 1px solid {HAIRLINE};
                border-radius: 12px;
                font-size: 12px;
                padding: 0px;
            }}
            QPushButton:hover {{
                background-color: {ACCENT_COLOR};
                color: {BTN_PRIMARY_TEXT};
                border: 1px solid {ACCENT_COLOR};
            }}
        """)
        btn.clicked.connect(lambda: self._open_user_guide(topic))
        return btn

    def setup_ui(self):
        # Use content_layout from ModernDialog
        layout = self.content_layout

        # Create tab widget
        tab_widget = QTabWidget()
        self._tab_widget = tab_widget

        # API Configuration Tab
        api_tab = QWidget()
        api_scroll = QScrollArea()
        api_scroll.setWidgetResizable(True)
        api_scroll_widget = QWidget()
        api_layout = QVBoxLayout()

        api_help_row = QHBoxLayout()
        api_help_row.addStretch()
        api_help_row.addWidget(self._make_help_button("sandboxing"))
        api_layout.addLayout(api_help_row)

        # Local API Server
        local_group = QGroupBox(_("Local API Server"))
        local_layout = QVBoxLayout()

        info_label = QLabel(
            _("Run the API server locally if you have sufficient resources")
        )
        info_label.setWordWrap(True)
        local_layout.addWidget(info_label)

        local_form = QFormLayout()
        self.api_port_edit = QSpinBox()
        self.api_port_edit.setRange(1000, 65535)
        self.api_port_edit.setValue(8000)
        local_form.addRow(_("API Port:"), self.api_port_edit)

        # Ollama is ONE provider among the others now (Providers tab, its own
        # Server URL): there is no house Ollama host/port on this tab any more.
        local_layout.addLayout(local_form)

        server_btn_layout = QHBoxLayout()
        self.start_server_btn = QPushButton(_("Start Local Server"))
        self.start_server_btn.clicked.connect(self.start_local_server)

        self.stop_server_btn = QPushButton(_("Stop Local Server"))
        self.stop_server_btn.clicked.connect(self.stop_local_server)
        self.stop_server_btn.setEnabled(False)

        server_btn_layout.addWidget(self.start_server_btn)
        server_btn_layout.addWidget(self.stop_server_btn)
        server_btn_layout.addStretch()

        local_layout.addLayout(server_btn_layout)
        local_group.setLayout(local_layout)
        api_layout.addWidget(local_group)

        # Status Display
        status_group = QGroupBox(_("Connection Status"))
        status_layout = QVBoxLayout()

        self.status_label = QLabel(_("Checking connection..."))
        self.status_label.setWordWrap(True)
        status_layout.addWidget(self.status_label)

        self.models_text = QTextEdit()
        self.models_text.setMaximumHeight(80)  # Reduced height
        self.models_text.setReadOnly(True)
        status_layout.addWidget(QLabel(_("Available Models:")))
        status_layout.addWidget(self.models_text)

        # Test connection button
        test_btn_layout = QHBoxLayout()
        self.test_connection_btn = QPushButton(_("Test Connection"))
        self.test_connection_btn.clicked.connect(self.test_connection)
        test_btn_layout.addWidget(self.test_connection_btn)
        test_btn_layout.addStretch()
        status_layout.addLayout(test_btn_layout)

        status_group.setLayout(status_layout)
        api_layout.addWidget(status_group)

        # Set up scroll area
        api_scroll_widget.setLayout(api_layout)
        api_scroll.setWidget(api_scroll_widget)

        # Set up the main tab layout
        api_tab_layout = QVBoxLayout()
        api_tab_layout.addWidget(api_scroll)
        api_tab.setLayout(api_tab_layout)
        tab_widget.addTab(api_tab, _("API Configuration"))

        # Advanced Tab
        advanced_tab = QWidget()
        advanced_layout = QVBoxLayout()

        adv_help_row = QHBoxLayout()
        adv_help_row.addStretch()
        adv_help_row.addWidget(self._make_help_button("sandboxing"))
        advanced_layout.addLayout(adv_help_row)

        advanced_group = QGroupBox(_("Advanced Settings"))
        advanced_form = QFormLayout()

        self.auto_start_checkbox = ModernToggle()
        advanced_form.addRow(_("Auto-start local server:"), self.auto_start_checkbox)

        self.timeout_edit = QSpinBox()
        self.timeout_edit.setRange(5, 300)
        self.timeout_edit.setValue(30)
        self.timeout_edit.setSuffix(_(" seconds"))
        advanced_form.addRow(_("Connection timeout:"), self.timeout_edit)

        advanced_group.setLayout(advanced_form)
        advanced_layout.addWidget(advanced_group)

        # Engine residency: keep Laya / embedding / generation loaded.
        residency_group = QGroupBox(_("Engine Residency"))
        residency_form = QFormLayout()
        self.keep_engines_toggle = ModernToggle()
        residency_form.addRow(
            _("Keep AI engines loaded:"), self.keep_engines_toggle)
        self.consumption_combo = QComboBox()
        self.consumption_combo.addItem(
            _("Low - pure burst (unload between nodes)"), "low")
        self.consumption_combo.addItem(
            _("Mid - prefetch 1 node ahead"), "mid")
        self.consumption_combo.addItem(
            _("High - prefetch 3 nodes ahead"), "high")
        self.consumption_combo.addItem(
            _("Free - preload everything at chain start"), "free")
        self.consumption_combo.setToolTip(_(
            "How eagerly a chain keeps AI engines loaded ahead of the node "
            "that needs them. Mid/High warm the next node(s) while a "
            "non-AI node executes; Free holds every engine for the whole "
            "chain (fastest, most RAM). Low is pure burst."))
        residency_form.addRow(_("Consumption profile:"), self.consumption_combo)
        residency_help = QLabel(_(
            "When on, Laya, the embedding server and the generation server stay "
            "loaded between passes (one cold load per pass instead of per "
            "field). Use on machines with enough VRAM/RAM; the RAM budget "
            "gate is bypassed. The consumption profile refines this per chain "
            "run: Low/Free ignore the toggle, Mid/High add lookahead prefetch."))
        residency_help.setWordWrap(True)
        residency_help.setStyleSheet(f"color: {TEXT_MUTED}; font-size: 12px;")
        residency_form.addRow(residency_help)
        self._machine_label = QLabel(_("..."))
        self._machine_label.setWordWrap(True)
        self._machine_label.setStyleSheet(f"color: {TEXT_SECONDARY}; font-size: 13px;")
        residency_form.addRow(_("This machine:"), self._machine_label)
        residency_group.setLayout(residency_form)
        advanced_layout.addWidget(residency_group)
        self._refresh_gpu_status()
        self.keep_engines_toggle.stateChanged.connect(self._apply_residency_toggle)
        self.consumption_combo.currentIndexChanged.connect(
            self._apply_consumption_profile)

        advanced_layout.addStretch()

        advanced_tab.setLayout(advanced_layout)
        tab_widget.addTab(advanced_tab, _("Advanced"))

        # Providers tab: BYOK cloud keys, local servers, CLI tools + the
        # per-capability routing (chat / embeddings / vision).
        tab_widget.addTab(self._build_providers_tab(), _("Providers"))

        # Compute Pool tab: Phase 1 — peers introduce themselves and say what
        # they hold.  No inference is routed to the pool yet.
        tab_widget.addTab(self._build_pool_tab(), _("Compute Pool"))

        # Model Distribution tab: the decentralized model registry rides the
        # same sidecar socket (release_peer/lib/models.js) - peers seed the
        # GGUFs they hold and pull anyone's by checksum.
        tab_widget.addTab(self._build_models_tab(), _("Model Distribution"))

        layout.addWidget(tab_widget)

        # Dialog buttons using QDialogButtonBox for consistency
        self.button_box = QDialogButtonBox(
            QDialogButtonBox.Save | QDialogButtonBox.Cancel
        )
        self.button_box.accepted.connect(self.save_settings)
        self.button_box.rejected.connect(self.reject)
        try:
            save_btn = self.button_box.button(QDialogButtonBox.Save)
            cancel_btn = self.button_box.button(QDialogButtonBox.Cancel)
            if save_btn:
                save_btn.setText(_("Save"))
            if cancel_btn:
                cancel_btn.setText(_("Cancel"))
        except Exception:
            pass

        layout.addWidget(self.button_box)
        # self.setLayout(layout) # Removed as we use ModernDialog's layout logic

    # ── Providers tab (BYOK) ──────────────────────────────────────────

    def _build_providers_tab(self):
        """Provider keys/servers + the per-capability routing section."""
        self._byok = {}
        self._provider_jobs = []
        self.role_provider_combos = {}
        self.role_model_edits = {}
        self.provider_rows = {}

        tab = QWidget()
        outer = QVBoxLayout(tab)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        host = QWidget()
        lay = QVBoxLayout(host)

        info = QLabel(_(
            "Bring your own keys: cloud providers, local model servers or "
            "CLI tools. Toggle on every provider you want available — they "
            "work in parallel, each keeping its own key, server/command and "
            "model. Keys are stored on this machine (byok.json)."))
        info.setWordWrap(True)
        lay.addWidget(info)

        # --- one row per provider, every provider rendered at once ---
        byok = _byok_module()
        if byok is not None:
            for choice in byok.provider_choices():
                self._add_provider_row(lay, choice)

        # --- routing (fallback only; per-site pickers always win) ---
        route_group = QGroupBox(
            _("Fallback routing — used when a step doesn't pick its own model"))
        route_form = QFormLayout()
        role_labels = {
            "chat": _("Chat / generation:"),
            "embeddings": _("Embeddings:"),
            "vision": _("Vision / images:"),
        }
        if byok is not None:
            for key in ("chat", "embeddings", "vision"):
                combo = QComboBox()
                combo.addItem(_("Auto (legacy)"), "")
                for choice in byok.provider_choices():
                    combo.addItem(choice["label"], choice["id"])
                    if choice["coming_soon"]:
                        item = combo.model().item(combo.count() - 1)
                        if item is not None:
                            item.setEnabled(False)
                            item.setToolTip(_("Coming soon"))
                edit = QLineEdit()
                edit.setPlaceholderText(_("model id (optional)"))
                row = QWidget()
                row_lay = QHBoxLayout(row)
                row_lay.setContentsMargins(0, 0, 0, 0)
                row_lay.addWidget(combo, 1)
                row_lay.addWidget(edit, 1)
                route_form.addRow(QLabel(role_labels[key]), row)
                self.role_provider_combos[key] = combo
                self.role_model_edits[key] = edit

        route_note = QLabel(_(
            "Every node and picker can choose its own provider:model — the "
            "model lists now include cloud entries like \"openai:gpt-4o-mini\". "
            "This section only fills the gaps: embeddings locally while the "
            "LLM runs in the cloud → Chat = a cloud provider; everything "
            "local → leave everything on Auto. Laya and needle2 always run "
            "locally."))
        route_note.setWordWrap(True)
        route_form.addRow(route_note)
        route_group.setLayout(route_form)
        lay.addWidget(route_group)

        self._build_description_group(lay, byok)

        lay.addStretch()
        scroll.setWidget(host)
        outer.addWidget(scroll)
        return tab

    def _build_description_group(self, parent_layout, byok):
        """Provider + model that WRITE the chain descriptions.

        Describing a chain is a bounded job — the topology comes from the
        canvas, the model only writes the wording — so a small local model is
        enough, but the choice is the user's.  This edits the Builder's own
        settings file (``player/builder/settings.py``), which is the single
        place its model call reads.
        """
        group = QGroupBox(_("Descriptions — the model that writes them"))
        form = QFormLayout(group)

        self.description_provider_combo = QComboBox()
        if byok is not None:
            for choice in byok.provider_choices():
                self.description_provider_combo.addItem(choice["label"],
                                                        choice["id"])
                if choice["coming_soon"]:
                    item = self.description_provider_combo.model().item(
                        self.description_provider_combo.count() - 1)
                    if item is not None:
                        item.setEnabled(False)
                        item.setToolTip(_("Coming soon"))

        self.description_model_combo = QComboBox()
        self.description_model_combo.setEditable(True)
        self.description_model_combo.setInsertPolicy(QComboBox.NoInsert)
        refresh = QPushButton(_("Refresh Models"))
        refresh.clicked.connect(self._refresh_description_models)
        model_row = QWidget()
        model_lay = QHBoxLayout(model_row)
        model_lay.setContentsMargins(0, 0, 0, 0)
        model_lay.addWidget(self.description_model_combo, 1)
        model_lay.addWidget(refresh)

        form.addRow(_("Provider:"), self.description_provider_combo)
        form.addRow(_("Model:"), model_row)

        from NGUI.dialogs.engine_options import fill_kv_combo
        self.description_kv_combo = QComboBox()
        fill_kv_combo(self.description_kv_combo)
        self.description_kv_combo.setToolTip(_(
            "KV cache quantisation for the local llama.cpp engine. "
            "Blank = engine default."))
        form.addRow(_("KV cache:"), self.description_kv_combo)
        self.description_provider_combo.currentIndexChanged.connect(
            lambda _index: self._refill_description_models())

        note = QLabel(_(
            "The Builder reads the canvas itself and asks this model for the "
            "wording only, so a small local model is enough. A cloud model "
            "needs room for the whole prompt (a few thousand tokens) — a "
            "tiny one answers 'please reduce the length of the messages'. A "
            "blank model means the provider's default. Stored with the "
            "Builder's own settings."))
        note.setWordWrap(True)
        form.addRow(note)
        parent_layout.addWidget(group)
        return group

    def _load_description_settings(self):
        """Show the Builder's stored provider/model in the two combos."""
        from player.builder import settings as builder_settings

        try:
            saved = builder_settings.load()
        except Exception as exc:            # a broken file is shown, not hidden
            QMessageBox.critical(self, _("Builder settings"), str(exc))
            return
        engine = str(saved.get("engine") or "")
        index = self.description_provider_combo.findData(engine)
        if index < 0 and engine:
            # A provider this build does not list (a hand-edited file): show it
            # rather than pretend the stored value is something else.
            self.description_provider_combo.addItem(engine, engine)
            index = self.description_provider_combo.count() - 1
        self.description_provider_combo.setCurrentIndex(max(index, 0))

        model = str(saved.get("model") or "")
        self.description_model_combo.clear()
        if model:
            self.description_model_combo.addItem(model)
        self.description_model_combo.setCurrentText(model)

        from NGUI.dialogs.engine_options import set_kv_value
        set_kv_value(self.description_kv_combo,
                     str(saved.get("kv_type") or ""))

    def _refresh_description_models(self):
        """List the models the SELECTED provider serves (never a merged list)."""
        from player.builder import reasoning as builder_reasoning

        try:
            names = builder_reasoning.list_models()
        except Exception as exc:
            QMessageBox.critical(self, _("Builder model list"), str(exc))
            return
        self._description_models = list(names)
        self._refill_description_models()

    def _refill_description_models(self):
        """Show the chosen provider's models; a GGUF belongs to llama.cpp."""
        from NGUI.dialogs.engine_options import models_for_engine
        engine = str(self.description_provider_combo.currentData() or "")
        names = models_for_engine(
            getattr(self, "_description_models", None) or [], engine)
        current = self.description_model_combo.currentText().strip()
        if current and not models_for_engine([current], engine):
            # A model that belongs to ANOTHER provider would keep routing
            # there (its prefix wins), so the provider switch would be a no-op.
            current = ""
        self.description_model_combo.blockSignals(True)
        try:
            self.description_model_combo.clear()
            for name in names:
                self.description_model_combo.addItem(name)
            if current:
                # Never blank a chosen model: an empty box means "provider
                # default", which is not what clearing the list for a refresh
                # asked for.
                self.description_model_combo.setCurrentText(current)
        finally:
            self.description_model_combo.blockSignals(False)

    def _save_description_settings(self):
        """Persist the pickers into the Builder's settings file."""
        from player.builder import settings as builder_settings
        from NGUI.dialogs.engine_options import kv_value, store_model

        engine = str(self.description_provider_combo.currentData() or "")
        # The model is stored in the form the gateway ROUTES: a bare pick under
        # a cloud provider becomes ``provider:model``.  A stored pair that
        # disagrees (deepseek + a groq model) sent a groq model to DeepSeek.
        model = store_model(engine,
                            self.description_model_combo.currentText().strip())
        builder_settings.save({"engine": engine, "model": model,
                               "kv_type": kv_value(self.description_kv_combo)})

    def _add_provider_row(self, parent_layout, choice):
        """One provider as its own row: enable toggle + its family fields.

        Toggling several on makes them all available in parallel — every
        model picker then lists ``provider:model`` for each enabled provider.
        """
        pid = choice.get("id")
        family = choice.get("family", "cloud")
        is_engine = pid in ("llamacpp", "arrow-native")
        is_pool = family == "pool"
        is_cloud = family == "cloud"
        is_local = family == "local-server" and not is_engine
        is_cli = family == "cli"

        box = QGroupBox(choice.get("label", pid))
        form = QFormLayout(box)

        toggle = None
        if not is_engine and not is_pool:
            toggle = ModernToggle()
            form.addRow(_("Available:"), toggle)

        key_edit = saved_label = None
        if is_cloud:
            key_edit = QLineEdit()
            key_edit.setEchoMode(QLineEdit.Password)
            key_edit.setPlaceholderText(_("Paste the API key"))
            saved_label = QLabel("")
            saved_label.setStyleSheet(f"color: {ACCENT_COLOR};")
            key_row = QWidget()
            key_lay = QHBoxLayout(key_row)
            key_lay.setContentsMargins(0, 0, 0, 0)
            key_lay.addWidget(key_edit, 1)
            key_lay.addWidget(saved_label)
            form.addRow(_("API key:"), key_row)

        url_edit = None
        if is_local:
            url_edit = QLineEdit()
            url_edit.setPlaceholderText(_("e.g. http://localhost:11434"))
            form.addRow(_("Server URL:"), url_edit)

        command_edit = None
        if is_cli:
            command_edit = QLineEdit()
            command_edit.setPlaceholderText(_("e.g. claude or codex"))
            form.addRow(_("Command (CLI):"), command_edit)

        model_combo = refresh_btn = test_btn = None
        if is_pool or is_engine:
            if is_pool:
                _status_text = _("Connecting…")
            elif pid == "llamacpp":
                _status_text = _("Served by the built-in llama.cpp engine.")
            else:
                _status_text = _("Served by the Arrow Native (BitNet) engine.")
            status_label = QLabel(_status_text)
            status_label.setWordWrap(True)
            if is_pool:
                status_label.setStyleSheet(f"color: {MEDIUM_GREY};")
            form.addRow(status_label)
        else:
            model_combo = QComboBox()
            model_combo.setEditable(True)
            refresh_btn = QPushButton(_("Refresh Models"))
            refresh_btn.clicked.connect(
                lambda _c, p=pid: self._refresh_provider_models(p))
            model_row = QWidget()
            model_lay = QHBoxLayout(model_row)
            model_lay.setContentsMargins(0, 0, 0, 0)
            model_lay.addWidget(model_combo, 1)
            model_lay.addWidget(refresh_btn)
            form.addRow(_("Model:"), model_row)

            test_btn = QPushButton(_("Test Connection"))
            test_btn.clicked.connect(lambda _c, p=pid: self._test_provider(p))
            status_label = QLabel("")
            status_label.setWordWrap(True)
            status_row = QWidget()
            status_lay = QHBoxLayout(status_row)
            status_lay.setContentsMargins(0, 0, 0, 0)
            status_lay.addWidget(test_btn)
            status_lay.addWidget(status_label, 1)
            form.addRow("", status_row)

        self.provider_rows[pid] = {
            "box": box, "family": family, "toggle": toggle,
            "key": key_edit, "saved": saved_label, "url": url_edit,
            "command": command_edit, "model": model_combo,
            "refresh": refresh_btn, "test": test_btn, "status": status_label,
        }
        parent_layout.addWidget(box)

    # ── Compute Pool tab (Phase 1: introductions) ──────────────────────

    def _build_pool_tab(self):
        """Who is in the pool and what each machine says it holds.

        The pool rides the release peer's own swarm socket (see
        ``release_peer/lib/pool.js``): no second process, no second socket.
        What is shown here is read from that peer's heartbeat, so the tab is
        honest about Phase 1 - it routes no inference.
        """
        tab = QWidget()
        outer = QVBoxLayout(tab)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        host = QWidget()
        lay = QVBoxLayout(host)

        info = QLabel(_(
            "Every Arrow install already keeps a peer connection open for "
            "updates. The pool rides that same socket: peers say hello, "
            "acknowledge each other, ping for latency and announce what this "
            "machine holds (cores, memory, GPU, models). Phase 1 is "
            "introductions only - no inference is routed to another machine "
            "yet."))
        info.setWordWrap(True)
        lay.addWidget(info)

        share = QGroupBox(_("Sharing"))
        share_form = QFormLayout(share)
        self.pool_toggle = ModernToggle()
        self.pool_toggle.toggled.connect(self._on_pool_toggle)
        share_form.addRow(_("Announce this machine's capacity:"), self.pool_toggle)

        self.pool_status_label = QLabel(_("Starting the peer…"))
        self.pool_status_label.setWordWrap(True)
        self.pool_refresh_btn = QPushButton(_("Refresh now"))
        self.pool_refresh_btn.clicked.connect(self._on_pool_refresh)
        status_row = QWidget()
        status_lay = QHBoxLayout(status_row)
        status_lay.setContentsMargins(0, 0, 0, 0)
        status_lay.addWidget(self.pool_status_label, 1)
        status_lay.addWidget(self.pool_refresh_btn)
        share_form.addRow(_("Status:"), status_row)
        lay.addWidget(share)

        machine = QGroupBox(_("This machine"))
        machine_form = QFormLayout(machine)
        self.pool_self_key = QLabel("-")
        self.pool_self_hardware = QLabel("-")
        self.pool_self_models = QLabel("-")
        self.pool_self_models.setWordWrap(True)
        machine_form.addRow(_("Peer key:"), self.pool_self_key)
        machine_form.addRow(_("Cores / memory / GPU:"), self.pool_self_hardware)
        machine_form.addRow(_("Models held:"), self.pool_self_models)
        lay.addWidget(machine)

        totals = QGroupBox(_("Pool totals"))
        totals_form = QFormLayout(totals)
        self.pool_totals_machines = QLabel("-")
        self.pool_totals_compute = QLabel("-")
        self.pool_totals_gpu = QLabel("-")
        self.pool_totals_models = QLabel("-")
        totals_form.addRow(_("Machines:"), self.pool_totals_machines)
        totals_form.addRow(_("Total cores / memory:"), self.pool_totals_compute)
        totals_form.addRow(_("GPUs:"), self.pool_totals_gpu)
        totals_form.addRow(_("Distinct models:"), self.pool_totals_models)
        lay.addWidget(totals)

        self.pool_peers_table = QTableWidget(0, 8)
        self.pool_peers_table.setHorizontalHeaderLabels([
            _("Peer"), _("Platform"), _("Cores"), _("Memory"), _("GPU"),
            _("Models"), _("RTT"), _("Seen")])
        self.pool_peers_table.verticalHeader().setVisible(False)
        self.pool_peers_table.setEditTriggers(QTableWidget.NoEditTriggers)
        self.pool_peers_table.setSelectionBehavior(QTableWidget.SelectRows)
        self.pool_peers_table.setAlternatingRowColors(True)
        self.pool_peers_table.setMinimumHeight(150)
        try:
            header = self.pool_peers_table.horizontalHeader()
            header.setSectionResizeMode(1, QHeaderView.Stretch)
            header.setSectionResizeMode(7, QHeaderView.Stretch)
        except Exception:
            pass
        lay.addWidget(self.pool_peers_table)

        lay.addStretch()
        scroll.setWidget(host)
        outer.addWidget(scroll)

        # A dict read every 2 s: the peer broadcasts on its own 10 s beat, so
        # this only re-renders what it last said.
        self._pool_timer = QTimer(self)
        self._pool_timer.timeout.connect(self._render_pool)
        self._pool_timer.start(2000)
        return tab

    def _load_pool_ui(self):
        """The sharing toggle reflects the SAVED setting, not the peer state."""
        pool_api, _updater = _pool_api()
        if pool_api is not None:
            try:
                self.pool_toggle.blockSignals(True)
                self.pool_toggle.setChecked(bool(pool_api.enabled()))
            finally:
                self.pool_toggle.blockSignals(False)
        self._render_pool()

    def _on_pool_toggle(self, checked):
        """Persist the toggle, then (re)announce off the UI thread."""
        pool_api, updater = _pool_api()
        if pool_api is None or updater is None:
            return
        pool_api.set_enabled(bool(checked))
        self.pool_status_label.setText(_("Updating the peer…"))
        threading.Thread(target=lambda: updater.configure_pool(bool(checked)),
                         daemon=True).start()

    def _on_pool_refresh(self):
        """Re-send the announcement with fresh capacity (models may be new)."""
        _api, updater = _pool_api()
        if updater is None:
            return
        self.pool_status_label.setText(_("Refreshing…"))
        threading.Thread(target=lambda: updater.configure_pool(),
                         daemon=True).start()

    def _render_pool(self):
        """Draw the last broadcast: this machine, the pool totals, the peers."""
        pool_api, updater = _pool_api()
        if updater is None:
            self.pool_status_label.setText(
                _("Pool runtime unavailable in this build."))
            return
        try:
            # The cached state the peer last broadcast - one dict read, which
            # is what makes a 2 s timer safe.
            state = (pool_api.snapshot() if pool_api is not None
                     else updater.pool_state()) or {}
        except Exception:
            state = {}
        mine = state.get("self")
        peers = list(state.get("peers") or [])
        totals = state.get("totals") or {}
        machines = int(totals.get("machines") or 0)

        if not self.pool_toggle.isChecked():
            text = _("Sharing is off - this machine announces nothing.")
        elif not state.get("alive"):
            text = _("Host offline - the background updater is not running.")
        elif mine is None:
            text = _("Connecting…")
        elif machines <= 1:
            text = _("Announced - no other machine in the pool right now.")
        else:
            text = _("{n} machine(s) in the pool.").format(n=machines)
        self.pool_status_label.setText(text)

        self.pool_self_key.setText(str((mine or {}).get("key") or "-"))
        self.pool_self_hardware.setText(_hardware_text(mine) if mine else "-")
        self.pool_self_models.setText(
            _models_text((mine or {}).get("models")) if mine else "-")

        self.pool_totals_machines.setText(
            str(machines) if machines else "-")
        self.pool_totals_compute.setText(
            (f"{int(totals.get('cores') or 0)} cores · "
             f"{_gigabytes(totals.get('ramMb'))}") if machines else "-")
        self.pool_totals_gpu.setText(
            str(int(totals.get("gpu") or 0)) if machines else "-")
        self.pool_totals_models.setText(
            str(int(totals.get("models") or 0)) if machines else "-")

        table = self.pool_peers_table
        table.setRowCount(len(peers))
        now_ms = time.time() * 1000.0
        for row, peer in enumerate(peers):
            gpu = peer.get("gpu") or {}
            rtt = peer.get("rtt")
            try:
                age = max(0, int((now_ms - float(peer.get("seen") or 0)) / 1000))
                seen = _("{n} s ago").format(n=age)
            except Exception:
                seen = "-"
            cells = [
                str(peer.get("key") or "-"),
                f"{peer.get('platform') or '-'}/{peer.get('arch') or '-'}",
                str(int(peer.get("cores") or 0)),
                _gigabytes(peer.get("ramMb")),
                str(gpu.get("name") or "-") if gpu else "-",
                str(len(peer.get("models") or [])),
                f"{int(rtt)} ms" if rtt is not None else "-",
                seen,
            ]
            for column, value in enumerate(cells):
                table.setItem(row, column, QTableWidgetItem(value))

        # The Providers tab's pool row says the same thing, in one line.
        provider_row = self.provider_rows.get("pool") or {}
        if provider_row.get("status") is not None:
            if not self.pool_toggle.isChecked():
                provider_row["status"].setText(
                    _("Sharing off - this machine is not announced."))
            else:
                provider_row["status"].setText(
                    _("{n} peer(s) online - routing not available yet.")
                    .format(n=machines))

    # ── Model Distribution tab (decentralized registry) ────────────────

    def _build_models_tab(self):
        """Who seeds which model, and how to pull anyone's.

        The registry rides the release peer's own socket (see
        ``release_peer/lib/models.js``): signed model records gossip between
        installs, the GGUF bytes travel by checksum over the blob channel,
        and a machine that pulls a model keeps seeding it - "seed the ones
        we have, pull the ones we miss" with no central server.
        """
        tab = QWidget()
        outer = QVBoxLayout(tab)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        host = QWidget()
        lay = QVBoxLayout(host)

        info = QLabel(_(
            "Every install seeds the models it holds. Publishing registers "
            "a local GGUF with the peer registry - records gossip over the "
            "same socket the updates ride, and the bytes travel by "
            "checksum, so any machine that pulled a model serves the next "
            "one. Pulling never overwrites a file you already have."))
        info.setWordWrap(True)
        lay.addWidget(info)

        # --- this machine: what we hold and what of it is seeded ---
        machine = QGroupBox(_("This machine"))
        machine_lay = QVBoxLayout(machine)
        self.models_local_table = QTableWidget(0, 3)
        self.models_local_table.setHorizontalHeaderLabels([
            _("Model"), _("Size"), _("Status")])
        self._init_models_table(self.models_local_table, stretch=0)
        machine_lay.addWidget(self.models_local_table)

        self.models_seed_btn = QPushButton(_("Seed my models"))
        self.models_seed_btn.setToolTip(_(
            "Register every local GGUF the registry does not already have "
            "this machine serving (files are hashed in place - never "
            "copied)."))
        self.models_seed_btn.clicked.connect(self._on_models_seed)
        self.models_withdraw_btn = QPushButton(_("Withdraw"))
        self.models_withdraw_btn.setToolTip(_(
            "Stop distributing the selected registry record (only one this "
            "machine published; the local file stays)."))
        self.models_withdraw_btn.clicked.connect(self._on_models_withdraw)
        btn_row = QWidget()
        btn_lay = QHBoxLayout(btn_row)
        btn_lay.setContentsMargins(0, 0, 0, 0)
        btn_lay.addWidget(self.models_seed_btn)
        btn_lay.addWidget(self.models_withdraw_btn)
        btn_lay.addStretch()
        machine_lay.addWidget(btn_row)

        self.models_self_status = QLabel("")
        self.models_self_status.setWordWrap(True)
        self.models_self_status.setStyleSheet(f"color: {TEXT_SECONDARY};")
        machine_lay.addWidget(self.models_self_status)
        lay.addWidget(machine)

        # --- the peer registry: everything the swarm knows ---
        registry = QGroupBox(_("Peer registry"))
        registry_lay = QVBoxLayout(registry)

        search_row = QWidget()
        search_lay = QHBoxLayout(search_row)
        search_lay.setContentsMargins(0, 0, 0, 0)
        self.models_search_edit = QLineEdit()
        self.models_search_edit.setPlaceholderText(_("Search models…"))
        self.models_search_edit.textChanged.connect(self._render_models)
        self.models_refresh_btn = QPushButton(_("Refresh"))
        self.models_refresh_btn.clicked.connect(self._on_models_refresh)
        search_lay.addWidget(self.models_search_edit, 1)
        search_lay.addWidget(self.models_refresh_btn)
        registry_lay.addWidget(search_row)

        self.models_table = QTableWidget(0, 6)
        self.models_table.setHorizontalHeaderLabels([
            _("Model"), _("Size"), _("Quant"), _("Family"),
            _("Published"), _("Source")])
        self._init_models_table(self.models_table, stretch=0)
        registry_lay.addWidget(self.models_table)

        self.models_pull_btn = QPushButton(_("Pull selected model"))
        self.models_pull_btn.setToolTip(_(
            "Download the selected model from any peer that seeds it, into "
            "AI/models. Gigabytes ride the peer socket - minutes to hours."))
        self.models_pull_btn.clicked.connect(self._on_models_pull)
        pull_row = QWidget()
        pull_lay = QHBoxLayout(pull_row)
        pull_lay.setContentsMargins(0, 0, 0, 0)
        pull_lay.addWidget(self.models_pull_btn)
        pull_lay.addStretch()
        registry_lay.addWidget(pull_row)

        self.models_status = QLabel("")
        self.models_status.setWordWrap(True)
        self.models_status.setStyleSheet(f"color: {TEXT_SECONDARY};")
        registry_lay.addWidget(self.models_status)
        lay.addWidget(registry)

        lay.addStretch()
        scroll.setWidget(host)
        outer.addWidget(scroll)

        # Row data lives beside the tables: the search filter re-renders
        # from the index without re-reading the daemon.
        self._models_local = []
        self._models_records = []
        self._models_visible = []
        self._models_jobs = []
        self._models_busy = False

        # A registry list is one local IPC call: poll it like the pool's
        # broadcast, off the UI thread.
        self._models_timer = QTimer(self)
        self._models_timer.timeout.connect(self._models_tick)
        self._models_timer.start(5000)
        self._render_models()
        return tab

    def _init_models_table(self, table, stretch):
        table.verticalHeader().setVisible(False)
        table.setEditTriggers(QTableWidget.NoEditTriggers)
        table.setSelectionBehavior(QTableWidget.SelectRows)
        table.setSelectionMode(QTableWidget.SingleSelection)
        table.setAlternatingRowColors(True)
        table.setMinimumHeight(140)
        try:
            header = table.horizontalHeader()
            header.setSectionResizeMode(stretch, QHeaderView.Stretch)
        except Exception:
            pass

    def _models_tick(self):
        """Background refresh of the registry list; render when it lands.

        Only against a peer that is ALREADY alive (the app's updater keeps
        one running): this timer must never spawn the daemon - a settings
        test opening this dialog must not start a swarm process.  The
        Refresh button and the actions go through ``_peer()``, which may.
        """
        if self._models_busy:
            return
        reg = _registry_api()
        if reg is None:
            return
        try:
            import updater
        except ImportError:
            try:
                from LoOper import updater
            except Exception:
                return
        try:
            if updater._seeder_if_alive() is None:
                return
        except Exception:
            return
        self._start_models_job("refresh", reg.refresh)

    def _start_models_job(self, task, fn):
        job = RegistryJob(task, fn)
        job.done.connect(self._on_models_job_done)
        job.finished.connect(job.deleteLater)
        self._models_jobs.append(job)
        self._models_busy = True
        for btn in (self.models_seed_btn, self.models_pull_btn,
                    self.models_withdraw_btn, self.models_refresh_btn):
            btn.setEnabled(False)
        job.start()

    def _models_job_done_ui(self):
        self._models_busy = False
        for btn in (self.models_seed_btn, self.models_pull_btn,
                    self.models_withdraw_btn, self.models_refresh_btn):
            btn.setEnabled(True)

    def _on_models_job_done(self, task, result):
        self._models_job_done_ui()
        if task == "refresh":
            # refresh() never raises; a failed poll simply shows the last
            # index it could read.
            self._render_models()
            return
        if not result.get("ok"):
            self.models_status.setText(str(result.get("message") or ""))
            return
        out = result.get("result") or {}
        if task == "seed":
            published = out.get("published") or []
            skipped = out.get("skipped") or []
            text = _("Seeded {n} model(s).").format(n=len(published))
            if skipped:
                text += " " + _("{n} skipped.").format(n=len(skipped))
            self.models_self_status.setText(text)
        elif task == "pull":
            self.models_status.setText(_(
                "Pulled {name} → {path}").format(
                    name=out.get("name") or "",
                    path=out.get("path") or ""))
        elif task == "withdraw":
            self.models_status.setText(_("Record withdrawn."))
        self._render_models()

    def _on_models_seed(self):
        reg = _registry_api()
        if reg is None or self._models_busy:
            return
        self.models_self_status.setText(_("Hashing local models…"))
        self._start_models_job("seed", reg.publish_all)

    def _on_models_refresh(self):
        reg = _registry_api()
        if reg is None or self._models_busy:
            return
        self._start_models_job("refresh", reg.refresh)

    def _on_models_pull(self):
        reg = _registry_api()
        if reg is None or self._models_busy:
            return
        row = self.models_table.currentRow()
        if row < 0 or row >= len(self._models_visible):
            self.models_status.setText(_("Select a model to pull first."))
            return
        record = self._models_visible[row]
        self.models_status.setText(_(
            "Pulling {name} — gigabytes ride the peer socket, this can "
            "take minutes…").format(name=record.get("name") or ""))
        self._start_models_job(
            "pull", lambda sha=record["sha256"]: reg.fetch(sha))

    def _on_models_withdraw(self):
        reg = _registry_api()
        if reg is None or self._models_busy:
            return
        row = self.models_table.currentRow()
        if row < 0 or row >= len(self._models_visible):
            self.models_status.setText(_("Select a record to withdraw "
                                         "first."))
            return
        record = self._models_visible[row]
        if not record.get("mine"):
            self.models_status.setText(_(
                "Only records this machine published can be withdrawn."))
            return
        self._start_models_job(
            "withdraw", lambda sha=record["sha256"]: reg.remove(sha))

    @staticmethod
    def _model_size_text(nbytes):
        try:
            nbytes = int(nbytes)
        except (TypeError, ValueError):
            return "-"
        if nbytes >= 1024 ** 3:
            return "%.1f GB" % (nbytes / 1024 ** 3)
        return "%.0f MB" % (nbytes / 1024 ** 2)

    def _render_models(self, _changed=None):
        """Draw the local holdings and the (search-filtered) registry.

        Reads only the local index and the models dir - the daemon list
        arrives through the background refresh job.
        """
        reg = _registry_api()
        self._models_records = reg.records() if reg is not None else []
        self._models_local = reg.local_models() if reg is not None else []

        seeded = {r["name"] for r in self._models_records if r.get("mine")}
        local_table = self.models_local_table
        local_table.setRowCount(len(self._models_local))
        for row, model in enumerate(self._models_local):
            cells = [
                model["name"],
                self._model_size_text(model["size"]),
                _("seeded") if model["name"] in seeded else _("local"),
            ]
            for column, value in enumerate(cells):
                local_table.setItem(row, column, QTableWidgetItem(value))
        if reg is None:
            self.models_self_status.setText(_(
                "Model registry unavailable in this build."))

        query = ""
        try:
            query = self.models_search_edit.text().strip().lower()
        except Exception:
            pass
        visible = self._models_records
        if query:
            tokens = [t for t in re.split(r"[^a-z0-9_]+", query) if t]

            def _matches(record):
                text = " ".join((record.get("name") or "",
                                 record.get("description") or "",
                                 record.get("quant") or "",
                                 record.get("family") or "")).lower()
                return all(t in text for t in tokens)

            visible = [r for r in visible if _matches(r)]
        self._models_visible = visible

        table = self.models_table
        table.setRowCount(len(visible))
        for row, record in enumerate(visible):
            published = "-"
            try:
                at = float(record.get("published_at") or 0)
                if at > 0:
                    published = time.strftime("%Y-%m-%d",
                                              time.localtime(at))
            except Exception:
                pass
            author = str(record.get("author") or "")
            source = _("mine") if record.get("mine") else (
                author[:8] if author else "-")
            cells = [
                record.get("name") or "-",
                self._model_size_text(record.get("size")),
                record.get("quant") or "-",
                record.get("family") or "-",
                published,
                source,
            ]
            for column, value in enumerate(cells):
                table.setItem(row, column, QTableWidgetItem(value))
        if not visible:
            self.models_status.setText(_(
                "No models in the registry yet — seed yours, or refresh."))

    def _load_byok_into_ui(self):
        """Populate every provider row from byok.json (never raises)."""
        byok = _byok_module()
        if byok is None:
            return
        try:
            self._byok = byok.load_settings()
            for pid, row in self.provider_rows.items():
                stored = byok.get_provider_settings(self._byok, pid)
                if row["key"] is not None:
                    row["key"].setText(str(stored.get("api_key") or ""))
                if row["saved"] is not None:
                    row["saved"].setText(
                        _("saved") if stored.get("credential_saved") else "")
                if row["url"] is not None:
                    stored_url = str(stored.get("url") or "")
                    if pid == "ollama" and not stored_url:
                        # The host/port pair that used to live on the API tab
                        # is this row's Server URL now: show the saved value so
                        # the first Save does not reset a custom port.
                        stored_url = self._saved_ollama_url()
                    row["url"].setText(stored_url)
                if row["command"] is not None:
                    row["command"].setText(str(stored.get("command") or ""))
                if row["model"] is not None:
                    row["model"].clear()
                    for model_id in stored.get("available_models") or []:
                        row["model"].addItem(str(model_id))
                    if stored.get("model"):
                        row["model"].setCurrentText(str(stored["model"]))
                if row["toggle"] is not None:
                    row["toggle"].setChecked(bool(stored.get("enabled")))
                if row["refresh"] is not None:
                    row["status"].setText(
                        str(stored.get("model_refresh_message") or ""))
            roles = self._byok.get("roles") or {}
            for key, combo in self.role_provider_combos.items():
                stored = str((roles.get(key) or {}).get("provider") or "")
                idx = combo.findData(stored)
                combo.setCurrentIndex(idx if idx >= 0 else 0)
                self.role_model_edits[key].setText(
                    str((roles.get(key) or {}).get("model") or ""))
        except Exception:
            logger.warning("Failed to load BYOK settings into the UI",
                           exc_info=True)

    def _collect_byok_settings(self):
        """Every provider row + routing combos → the working settings dict."""
        providers = self._byok.setdefault("providers", {})
        for pid, row in self.provider_rows.items():
            family = row["family"]
            if pid == "llamacpp" or family == "pool":
                continue
            key = row["key"].text().strip() if row["key"] is not None else ""
            url = row["url"].text().strip() if row["url"] is not None else ""
            command = (row["command"].text().strip()
                       if row["command"] is not None else "")
            model = (row["model"].currentText().strip()
                     if row["model"] is not None else "")
            toggle_on = bool(row["toggle"] is not None
                             and row["toggle"].isChecked())
            # Skip rows the user never touched — no empty-provider bloat.
            if not (providers.get(pid) or key or url or command or model
                    or toggle_on):
                continue
            prov = providers.setdefault(pid, {})
            if key:
                prov["api_key"] = key
                prov["credential_saved"] = True
            prov["url"] = url
            prov["command"] = command
            prov["model"] = model
            if row["model"] is not None:
                models = [row["model"].itemText(i)
                          for i in range(row["model"].count())]
                if models:
                    prov["available_models"] = models
            if row["toggle"] is not None:
                prov["enabled"] = toggle_on
        roles = self._byok.setdefault("roles", {})
        for key, combo in self.role_provider_combos.items():
            roles[key] = {
                "provider": combo.currentData() or "",
                "model": self.role_model_edits[key].text().strip(),
            }
        return self._byok

    def _save_byok(self):
        """Persist providers + routing into byok.json (never raises)."""
        byok = _byok_module()
        if byok is None:
            return
        try:
            byok.save_settings(self._collect_byok_settings())
        except Exception:
            logger.warning("Failed to save BYOK settings", exc_info=True)

    def _refresh_provider_models(self, provider_id):
        if provider_id:
            self._start_provider_job("models", provider_id)

    def _test_provider(self, provider_id):
        if provider_id:
            self._start_provider_job("test", provider_id)

    def _start_provider_job(self, task, provider_id):
        """Run list/test on a worker so the dialog never blocks."""
        row = self.provider_rows.get(provider_id)
        try:
            settings = self._collect_byok_settings()
        except Exception:
            settings = self._byok
        if row is not None:
            row["status"].setText(_("Working…"))
            if row["refresh"] is not None:
                row["refresh"].setEnabled(False)
            if row["test"] is not None:
                row["test"].setEnabled(False)
        job = ProviderJob(task, provider_id, settings)
        job.done.connect(self._on_provider_job_done)
        job.finished.connect(job.deleteLater)
        job.finished.connect(
            lambda p=provider_id: self._provider_job_finished(p))
        self._provider_jobs.append(job)
        job.start()

    def _provider_job_finished(self, provider_id):
        row = self.provider_rows.get(provider_id)
        if row is None:
            return
        if row["refresh"] is not None:
            row["refresh"].setEnabled(True)
        if row["test"] is not None:
            row["test"].setEnabled(True)

    def _on_provider_job_done(self, task, provider_id, result):
        row = self.provider_rows.get(provider_id)
        if row is None:
            return
        if task == "models":
            models = [str(m) for m in (result.get("models") or [])]
            if models and row["model"] is not None:
                current = row["model"].currentText()
                row["model"].clear()
                row["model"].addItems(models)
                if current:
                    row["model"].setCurrentText(current)
                message = _("{n} model(s) found.").format(n=len(models))
                row["status"].setText(message)
                prov = self._byok.setdefault("providers", {}).setdefault(
                    provider_id, {})
                prov["available_models"] = models
                prov["has_fetched_models"] = True
                prov["model_refresh_message"] = message
            else:
                row["status"].setText(
                    str(result.get("message") or _("No models returned.")))
            return
        ok = bool(result.get("ok"))
        message = str(result.get("message") or "")
        row["status"].setText(("OK — " if ok else "") + message)
        try:
            import time as _time
            self._byok.setdefault("verification", {})[provider_id] = {
                "ok": ok,
                "message": message,
                "model_id": (row["model"].currentText().strip()
                             if row["model"] is not None else ""),
                "tested_at": _time.strftime("%Y-%m-%dT%H:%M:%S"),
            }
        except Exception:
            pass

    def _refresh_gpu_status(self):
        """Show this machine's cores / RAM / GPU / llama.cpp devices.

        Mirrors the Compute Pool tab's detection (pool.capacity() +
        nvidia-smi + the engine's own --list-devices probe) but renders
        everything locally, without a peer round-trip.
        """
        try:
            import pool as pool_mod
            capacity = pool_mod.capacity()
        except Exception:
            try:
                from LoOper import pool as pool_mod  # type: ignore
                capacity = pool_mod.capacity()
            except Exception:
                capacity = {}

        cores = int((capacity or {}).get("cores") or 0)
        ram_mb = int((capacity or {}).get("ramMb") or 0)
        gpu = (capacity or {}).get("gpu") or {}
        gpu_name = gpu.get("name") or "-"
        gpu_mb = int(gpu.get("mb") or 0)

        # llama.cpp-visible devices, exactly what the engine probes.
        devices_text = ""
        try:
            from AI.gpu_probe import devices as _probe_devices
            from AI.llama_cpp_engine import LlamaCppEngine
            from AI.config_loader import get_llamacpp_config
            cfg = get_llamacpp_config() or {}
            engine = LlamaCppEngine(cfg)
            exe = engine._find_server_executable() if hasattr(engine, "_find_server_executable") else None
            if exe:
                devs = _probe_devices(exe)
                if devs:
                    parts = []
                    for d in devs:
                        parts.append(
                            f"{d.get('name') or '?'} {d.get('desc') or ''} "
                            f"({(d.get('free_mib') or 0) // 1024} GiB free of "
                            f"{(d.get('total_mib') or 0) // 1024} GiB)")
                    devices_text = "  |  ".join(parts)
        except Exception:
            devices_text = ""

        lines = [
            _("Cores: {n}").format(n=cores),
            _("RAM: {gb}").format(gb=_gigabytes(ram_mb)),
            _("GPU: {name} · {gb}").format(name=gpu_name, gb=_gigabytes(gpu_mb)),
        ]
        if devices_text:
            lines.append(_("llama.cpp devices: {d}").format(d=devices_text))
        elif not gpu_name or gpu_name == "-":
            lines.append(_("llama.cpp: CPU only (no usable GPU device)"))
        self._machine_label.setText(chr(10).join(lines))

    def _apply_residency_toggle(self, state):
        """Apply the toggle immediately, not on next app start.

        The gateway (AI/api.py) is a SEPARATE process with its own
        ``_FORCED_RESIDENT``, so the choice is pushed there too -- without
        the push the gateway keeps falling back to the RAM budget gate and
        refuses generation holds even when the operator forced them on.
        Best effort: a gateway that is not running reads the toggle from
        config at its own startup (api.py ``_apply_residency_toggle_from_config``).
        """
        keep = state == Qt.Checked
        try:
            from AI.engine_residency import set_resident_mode
            set_resident_mode(keep)
        except Exception:
            pass
        try:
            requests.post(
                "http://127.0.0.1:%d/llamacpp/residency" % self.api_port_edit.value(),
                json={"keep": keep},
                timeout=2,
            )
        except Exception:
            pass

    def _apply_consumption_profile(self, _index):
        """Push the profile choice immediately (local + running gateway).

        Mirrors ``_apply_residency_toggle``: the gateway is a separate
        process, and the consumption profile decides holds THERE too.  The
        config file is re-read by both processes on every decision, so the
        push is an immediacy measure, not the source of truth.
        """
        profile = self.consumption_combo.currentData() or "mid"
        try:
            from AI.engine_residency import set_profile
            set_profile(profile)
        except Exception:
            pass
        try:
            requests.post(
                "http://127.0.0.1:%d/llamacpp/residency" % self.api_port_edit.value(),
                json={"keep": self.keep_engines_toggle.isChecked(),
                      "profile": profile},
                timeout=2,
            )
        except Exception:
            pass

    def load_settings(self):
        """Load settings from config file via config_loader"""
        try:
            # Defer to shared config loader to ensure consistent precedence
            ai_dir = os.path.normpath(
                os.path.join(os.path.dirname(__file__), "..", "..", "AI")
            )
            if ai_dir not in sys.path:
                sys.path.insert(0, ai_dir)
            from config_loader import load_ai_config

            cfg = load_ai_config()

            self.api_port_edit.setValue(int(cfg.get("API_PORT", "8000")))
            self.timeout_edit.setValue(int(cfg.get("API_TIMEOUT", "30")))
            self.auto_start_checkbox.setChecked(
                cfg.get("AUTO_START_API", "false").lower() == "true"
            )
            llamacpp = cfg.get("LLAMA_CPP", {}) or {}
            keep = llamacpp.get("keep_engines_loaded", None)
            if keep is not None:
                self.keep_engines_toggle.blockSignals(True)
                self.keep_engines_toggle.setChecked(str(keep).strip().lower() in ("true","1","yes","on"))
                self.keep_engines_toggle.blockSignals(False)
            profile = str(llamacpp.get("consumption_profile", "") or "").strip().lower()
            if profile in ("low", "mid", "high", "free"):
                idx = self.consumption_combo.findData(profile)
                if idx >= 0:
                    self.consumption_combo.blockSignals(True)
                    self.consumption_combo.setCurrentIndex(idx)
                    self.consumption_combo.blockSignals(False)
        except Exception:
            # Fallback to environment variables
            self.api_port_edit.setValue(int(os.getenv("API_PORT", "8000")))
            self.timeout_edit.setValue(int(os.getenv("API_TIMEOUT", "30")))
            self.auto_start_checkbox.setChecked(
                os.getenv("AUTO_START_API", "false").lower() == "true"
            )

    def _saved_ollama_url(self):
        """The endpoint the gateway would use right now (config, else default)."""
        host, port = "127.0.0.1", "11434"
        try:
            from config_loader import load_ai_config
            cfg = load_ai_config()
            host = str(cfg.get("OLLAMA_HOST") or "").strip() or host
            port = str(cfg.get("OLLAMA_PORT") or "").strip() or port
        except Exception:
            pass
        return f"http://{host}:{port}"

    def _ollama_endpoint(self):
        """``(host, port)`` from the Ollama provider row's Server URL.

        The gateway (``AI/api.py:get_ollama_base_url``) still reads
        OLLAMA_HOST/OLLAMA_PORT, so the one URL the user edits on the
        Providers tab is split back into that pair on save.
        """
        url = ""
        row = self.provider_rows.get("ollama") or {}
        if row.get("url") is not None:
            url = str(row["url"].text() or "").strip()
        host, port = "127.0.0.1", 11434
        if url:
            try:
                from urllib.parse import urlsplit
                parts = urlsplit(url if "//" in url else "//" + url)
                host = parts.hostname or host
                port = int(parts.port or port)
            except Exception:
                pass
        return host, port

    def save_settings(self):
        """Save settings to environment variables and config file"""
        ollama_host, ollama_port = self._ollama_endpoint()
        try:
            # Create a config file to persist settings
            config_path = os.path.join(
                os.path.dirname(__file__), "..", "..", "AI", "config.json"
            )
            config_dir = os.path.dirname(config_path)

            if not os.path.exists(config_dir):
                os.makedirs(config_dir)

            # Merge into the existing file so unrelated keys (LLAMA_CPP,
            # AGENT_TAILSCALE_IP) survive a save from this dialog.
            try:
                with open(config_path, encoding="utf-8") as f:
                    config = json.load(f)
            except Exception:
                config = {}
            # Preserve and update the LLAMA_CPP block with the residency toggle.
            _llamacpp = dict(config.get("LLAMA_CPP") or {})
            _llamacpp["keep_engines_loaded"] = self.keep_engines_toggle.isChecked()
            _llamacpp["consumption_profile"] = (
                self.consumption_combo.currentData() or "mid")
            config["LLAMA_CPP"] = _llamacpp

            config.update({
                "API_PORT": str(self.api_port_edit.value()),
                "OLLAMA_HOST": ollama_host,
                "OLLAMA_PORT": str(ollama_port),
                "API_TIMEOUT": str(self.timeout_edit.value()),
                "AUTO_START_API": str(self.auto_start_checkbox.isChecked()).lower(),
            })
            # Re-apply the LLAMA_CPP block (update() would wipe it otherwise).
            config["LLAMA_CPP"] = _llamacpp

            with open(config_path, "w") as f:
                json.dump(config, f, indent=2)

            # Set environment variables for current session (flat string keys)
            for key, value in config.items():
                if isinstance(value, str):
                    os.environ[key] = value

            # After saving, refresh and cache models once using the configured API URL
            try:
                # Import lazily to avoid circular imports
                ai_dir = os.path.normpath(
                    os.path.join(os.path.dirname(__file__), "..", "..", "AI")
                )
                if ai_dir not in sys.path:
                    sys.path.insert(0, ai_dir)
                from config_loader import get_api_url
                from model_cache import get_model_cache

                api_url = get_api_url()
                cache = get_model_cache()
                cache.refresh_models(api_url)
            except Exception as cache_err:
                # Do not block saving if caching fails
                print(
                    f"Warning: failed to refresh model cache after saving settings: {cache_err}"
                )

            # Persist BYOK providers + routing into byok.json.
            self._save_byok()

            # ...and the model that writes the descriptions (the Builder reads
            # its own settings file, not this dialog's).
            self._save_description_settings()

            QMessageBox.information(
                self, _("Success"), _("Settings saved successfully!")
            )
            self.accept()

        except Exception as e:
            QMessageBox.critical(
                self,
                _("Error"),
                _("Failed to save settings: {error}").format(error=str(e)),
            )

    def test_connection(self):
        """Test connection to the local API server"""
        try:
            port = self.api_port_edit.value()
            url = f"http://localhost:{port}/health"

            response = requests.get(url, timeout=10)
            response.raise_for_status()

            result = response.json()
            if result.get("status") == "healthy":
                QMessageBox.information(self, _("Success"), _("Connection successful!"))
                self.check_api_status()  # Refresh status
            else:
                QMessageBox.warning(
                    self,
                    _("Warning"),
                    _("API responded but status is: {status}").format(
                        status=result.get("status")
                    ),
                )

        except Exception as e:
            QMessageBox.critical(
                self,
                _("Connection Failed"),
                _("Failed to connect: {error}").format(error=str(e)),
            )

    def check_api_status(self):
        """Refresh the status line and the model list (OFF the UI thread).

        The engine half is LOCAL: the embedded llama.cpp binaries and the
        GGUFs on disk are the house API now.  The gateway half is a real
        HTTP probe.  Neither may block the dialog - the whole check runs in
        a worker and lands here through queued signals (see
        ``StatusCheckJob``).  One check at a time: a probe still in flight
        answers for the state it saw, and the next tick/check re-reads.
        """
        job = getattr(self, "_status_job", None)
        if job is not None and job.isRunning():
            return
        try:
            port = int(self.api_port_edit.value())
        except Exception:
            port = 8000
        self._status_engine_line = ""
        self.status_label.setText(_("Checking…"))
        job = StatusCheckJob(port)
        self._status_job = job
        job.local_ready.connect(self._on_status_local)
        job.gateway_ready.connect(self._on_status_gateway)
        job.finished.connect(self._on_status_job_finished)
        job.start()

    def _on_status_local(self, engine_line, models):
        """The instant half landed: engine health + the GGUF list."""
        self._status_engine_line = engine_line
        self.models_text.setText(
            "\n".join(models) if models else _("No models available"))
        self._render_status_line(_("Gateway: checking…"))

    def _on_status_gateway(self, gateway_line):
        """The probe answered: complete the status line."""
        self._render_status_line(gateway_line)

    def _render_status_line(self, gateway_line):
        parts = [p for p in (getattr(self, "_status_engine_line", ""),
                             gateway_line) if p]
        self.status_label.setText("  ·  ".join(parts))

    def _on_status_job_finished(self):
        # Sender-guarded: a check started AFTER this one finished must not
        # lose its reference to the newer job (that thread would then be
        # collectable while running).
        job = self.sender()
        if job is not None and job is getattr(self, "_status_job", None):
            self._status_job = None
        if job is not None:
            job.deleteLater()

    def start_local_server(self):
        """Start the local API server"""
        try:
            if self.server_thread and self.server_thread.isRunning():
                self.stop_local_server()
                import time

                time.sleep(1)

            self.server_thread = APIServerThread()
            self.server_thread.status_update.connect(self.on_server_status_update)
            self.server_thread.error_occurred.connect(self.on_server_error)
            self.server_thread.start()

            self.start_server_btn.setEnabled(False)
            self.stop_server_btn.setEnabled(True)
            self.status_label.setText(_("🔄 Starting local API server..."))

        except Exception as e:
            QMessageBox.critical(self, _("Error"), str(e))
            self.start_server_btn.setEnabled(True)
            self.stop_server_btn.setEnabled(False)

    def stop_local_server(self):
        """Stop the local API server"""
        if self.server_thread:
            self.server_thread.stop()
            self.server_thread.wait(5000)  # Wait up to 5 seconds for thread to finish
            if self.server_thread.isRunning():
                self.server_thread.terminate()  # Force terminate if still running
                self.server_thread.wait()
            self.server_thread = None

        self.start_server_btn.setEnabled(True)
        self.stop_server_btn.setEnabled(False)
        self.status_label.setText(_("🛑 Local server stopped"))

    def on_server_status_update(self, message):
        """Handle server status updates"""
        self.status_label.setText(message)
        if (
            ("✅ Local API server started successfully" in message)
            or ("Uvicorn running" in message)
            or ("Application startup complete" in message)
        ):
            QTimer.singleShot(500, self.check_api_status)

    def on_server_error(self, error_message):
        """Handle server errors"""
        QMessageBox.critical(self, _("Server Error"), error_message)
        self.start_server_btn.setEnabled(True)
        self.stop_server_btn.setEnabled(False)

    def closeEvent(self, event):
        """Clean up when dialog is closed"""
        self.status_timer.stop()
        if getattr(self, "_models_timer", None) is not None:
            self._models_timer.stop()
        # A status probe still in flight must not be collected mid-run:
        # localhost answers (or refuses) in milliseconds, so a bounded
        # wait is all it takes.
        job = getattr(self, "_status_job", None)
        if job is not None:
            try:
                if job.isRunning():
                    job.wait(2000)
            except RuntimeError:
                pass
        if self.server_thread:
            self.stop_local_server()
        super().closeEvent(event)
