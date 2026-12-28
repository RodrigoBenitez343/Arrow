# graphui/main_window.py

import sys
import json
import os
import time
import base64
import threading
import logging
import traceback
import subprocess
import ctypes
from pynput import keyboard as pynput_keyboard

# Ensure torch DLLs are loadable on Windows
# Fix for Intel OpenMP runtime duplicate error
os.environ["KMP_DUPLICATE_LIB_OK"] = "TRUE"

# Ensure DLL load path on Windows
if os.name == 'nt' and hasattr(os, 'add_dll_directory'):
    try:
        import site
        packages = []
        try:
            packages.extend(site.getsitepackages())
        except Exception:
            pass
        try:
            if hasattr(site, 'getusersitepackages'):
                packages.append(site.getusersitepackages())
        except Exception:
            pass
        # Also check current venv specifically
        try:
            venv_path = os.path.dirname(os.path.dirname(sys.executable)) 
            site_pkg = os.path.join(venv_path, 'Lib', 'site-packages')
            if os.path.isdir(site_pkg):
                packages.append(site_pkg)
        except Exception:
            pass
            
        for p in packages:
            torch_lib = os.path.join(p, 'torch', 'lib')
            if os.path.isdir(torch_lib):
                try:
                    os.add_dll_directory(torch_lib)
                    # Also prepend to PATH as a fallback for some DLL loaders
                    os.environ['PATH'] = torch_lib + os.pathsep + os.environ['PATH']
                except Exception:
                    pass
    except Exception:
        pass

from datetime import datetime
from PyQt5.QtWidgets import QApplication, QMainWindow, QWidget, QVBoxLayout, QMenuBar, QAction, QInputDialog, QMessageBox, QLineEdit, QLabel
from PyQt5.QtCore import QObject, pyqtSignal, QTimer, QThread, QSize, Qt, QEvent
from PyQt5.QtGui import QIcon, QKeySequence, QCursor, QPixmap
from .constants import DARK_GREY, MEDIUM_GREY, TEXT_COLOR, GRAPH_PLANE
from .i18n import _
from pynput import mouse, keyboard
from .graph_view import GraphViewWidget
from recorder.element_recorder import ElementRecorder
from recorder.input_shield import LeftClickShield
from .scheduler_service import SchedulerService
from .dialogs.scheduler_dialogs import SchedulerManagerDialog
from .dialogs import AISettingsDialog
from .dialogs.base_dialog import UserGuideDialog
from .widgets.agent_overlay import AgentOverlay, BG_RGBA, HEADER_RGBA
from .widgets.agent_dot import AgentDot
from .widgets.agent_notch import AgentNotch
from .widgets.code_node_panel import CodeNodePanel
from .widgets import ui_motion

# Unified telemetry (see logging_setup.py): records propagate to the root
# dispatch — colorized console + logs/automation.log + per-session md log.
logger = logging.getLogger('LoOper.NGUI')
logger.setLevel(logging.DEBUG)


# Tabler outline icon -> QIcon (shared helper; PyQt5-safe conversion).
from .icons import tabler_qicon as _tabler_qicon


# ── Dialog helper: marshals QInputDialog to the main thread from a bg thread ──
# QTimer.singleShot(0, ...) from a background thread creates the timer in that
# thread's event loop (which doesn't run), so it never fires.  Instead we use a
# QObject signal connected with BlockingQueuedConnection, which guarantees the
# slot executes on the receiver's thread (the main Qt thread).
class _BgInputDialogHelper(QObject):
    _sig = pyqtSignal(str)
    _sig_rich = pyqtSignal(str)
    _sig_output = pyqtSignal(str)

    def __init__(self, owner=None):
        super().__init__()
        self._owner = owner
        self._result_container = []
        self._sig.connect(self._show, Qt.BlockingQueuedConnection)
        self._sig_rich.connect(self._show_rich, Qt.BlockingQueuedConnection)
        self._sig_output.connect(self._show_output, Qt.BlockingQueuedConnection)
        self.moveToThread(QApplication.instance().thread())

    def ask(self, question):
        self._result_container.clear()
        self._sig.emit(question)
        if self._result_container:
            _r, _ok = self._result_container[0]
            return _r if _ok else ''
        return ''

    def ask_rich(self, request):
        """Rich ask (v2 protocol): JSON payload in, (value, attachments) out."""
        self._result_container.clear()
        self._sig_rich.emit(json.dumps(request, ensure_ascii=False))
        if self._result_container:
            return self._result_container[0]
        return (None, [])

    def _show(self, question):
        # Always-on-top: the main window is minimized during playback, so a
        # plain QInputDialog (no owner, no top-most flag) can open behind a
        # browser window opened by the chain and swallow the user's Enter/OK.
        from player.qt_input import ask_text
        self._result_container.append(ask_text(question))

    def _show_rich(self, payload):
        from player.qt_input import ask_question
        try:
            request = json.loads(payload) if isinstance(payload, str) else payload
        except Exception:
            request = {'question': str(payload)}
        self._result_container.append(ask_question(request))

    def show_output(self, label, content, mode='text', asset=None):
        """Show an Output node's result popup and block until it is closed.

        Manual playback pauses here — same contract as ``ask`` — so the user
        reads the result before the chain moves on.
        """
        if self._owner is None:
            return
        payload = json.dumps({
            'label': label or '', 'content': content or '',
            'mode': mode or 'text', 'asset': asset,
        }, ensure_ascii=False)
        app = QApplication.instance()
        if app is not None and QThread.currentThread() is app.thread():
            self._show_output(payload)
            return
        self._sig_output.emit(payload)

    def _show_output(self, payload):
        try:
            data = json.loads(payload)
        except Exception:
            data = {'content': str(payload)}
        self._owner._show_chain_output_popup(
            data.get('label') or '', data.get('content') or '',
            mode=data.get('mode') or 'text', asset=data.get('asset'),
        )


class _ScaledImageLabel(QLabel):
    """Pixmap label that rescales to the room it is given (no fixed 720px cap)."""

    def __init__(self, pixmap, parent=None):
        super().__init__(parent)
        self._source = pixmap
        self.setAlignment(Qt.AlignCenter)
        self.setMinimumSize(1, 1)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if not self._source.isNull():
            self.setPixmap(self._source.scaled(
                self.size(), Qt.KeepAspectRatio, Qt.SmoothTransformation))


class MainWindow(QMainWindow):
    """Main application window"""

    # Screen access happens on the runtime's worker thread; these marshal the
    # hide/restore onto the GUI thread (see _screen_access_begin).
    _screenHideRequested = pyqtSignal()
    _screenShowRequested = pyqtSignal()
    # A recording ended (sequence name) on the recorder's worker thread: queued
    # to the GUI thread so the window comes back AND the canvas can insert the
    # sequence node it asked for.
    _recordingFinished = pyqtSignal(str)
    
    def __init__(self):
        logger.info("Initializing MainWindow")
        try:
            super().__init__()
            self.setWindowTitle(_("Arrow"))
            self.setGeometry(100, 100, 1200, 800)
            # Frameless "standalone" window: no native title bar. The menu bar
            # doubles as the draggable top bar and hosts our own window controls.
            self.setWindowFlag(Qt.FramelessWindowHint, True)
            # Per-pixel alpha, so agent mode can show the desktop through its
            # own card (the same translucency as the notch).  Build mode is
            # untouched: the chrome paints the opaque canvas plane over it.
            self.setAttribute(Qt.WA_TranslucentBackground, True)
            self.setMinimumSize(860, 560)
            self._drag_offset = None
            
            # Set window icon — search exe dir first in frozen builds
            if getattr(sys, 'frozen', False):
                exe_dir = os.path.dirname(sys.executable)
                icon_path = os.path.join(exe_dir, "LoOper.ico")
                if not os.path.exists(icon_path):
                    icon_path = os.path.join(exe_dir, "_internal", "LoOper.ico")
            else:
                icon_path = os.path.join(os.path.dirname(os.path.dirname(__file__)), "LoOper.ico")
            if os.path.exists(icon_path):
                self.setWindowIcon(QIcon(icon_path))
                logger.debug(f"Window icon set from: {icon_path}")
            else:
                logger.warning(f"Icon file not found at: {icon_path}")
            
            logger.debug("MainWindow basic setup complete, calling setup_ui")
            self.setup_ui()
            
            # Initialize Scheduler Service
            try:
                project_root = os.path.abspath(os.path.join(os.path.dirname(__file__), '..'))
                self.scheduler_service = SchedulerService(project_root=project_root)
                self.scheduler_service.start()
                # Hand the live scheduler to the agent chat's Scheduler panel
                try:
                    self._agent_overlay.set_scheduler_service(self.scheduler_service)
                except Exception as _se:
                    logger.warning(f"Could not attach scheduler to agent overlay: {_se}")
                # Scheduled runs carry no caller callbacks: give the scheduler
                # the agent surface so their questions and Output-node content
                # reach the desktop overlay and every web/mobile client.
                try:
                    self.scheduler_service.set_agent_surface(self._agent_overlay)
                except Exception as _se:
                    logger.warning(f"Could not attach agent surface to scheduler: {_se}")
                logger.info("SchedulerService started successfully")
            except Exception as se:
                logger.error(f"Failed to start SchedulerService: {se}")
            
            # Snapshot of the most recent chain run — Code Node Studio replays
            # a selected code node against its real runtime data.
            self._last_player = None
            # Resume where the last session stopped (chain, Builder panel,
            # canvas view) once the window is actually on screen.
            try:
                from . import app_state
                # The frame is restored BEFORE the first show, so the window
                # never appears at the default size and then jumps.
                app_state.apply_geometry(self)
                QTimer.singleShot(400, lambda: self._resume_app_state(app_state))
            except Exception:
                logger.exception('could not schedule the app-state restore')
            logger.info("MainWindow initialization completed successfully")
        except Exception as e:
            logger.error(f"Error initializing MainWindow: {str(e)}")
            logger.error(f"Traceback: {traceback.format_exc()}")
            raise
    
    def setup_ui(self):
        """Setup the UI for the main window"""
        logger.debug("Setting up UI components")
        try:
            self.central_widget = QWidget()
            # Named so the backdrop can be repainted per mode (agent mode makes
            # it the semi-transparent card) without the unscoped rule below
            # also filling every child widget.
            self.central_widget.setObjectName("appChrome")
            self.setCentralWidget(self.central_widget)
            self._paint_chrome(False)
            
            self.layout = QVBoxLayout(self.central_widget)
            self.layout.setContentsMargins(0, 0, 0, 0)
            self.layout.setSpacing(0)
            
            logger.debug("Creating GraphViewWidget")
            self.graph_view = GraphViewWidget(self)
            self.layout.addWidget(self.graph_view, 1)

            # Corner grip so the frameless window can still be resized.
            try:
                from PyQt5.QtWidgets import QSizeGrip
                self._size_grip = QSizeGrip(self.central_widget)
                self._size_grip.setFixedSize(16, 16)
                self._size_grip.raise_()
            except Exception:
                self._size_grip = None

            # Agent overlay — the system-chain-driven agent UI. Embedded in the
            # window as a switch: it REPLACES the builder (the graph is hidden)
            # while agent mode is active; its GUI/back button returns.
            self._agent_overlay = AgentOverlay()
            self._agent_overlay.embed(self.central_widget)
            self._agent_overlay.closed.connect(self._on_overlay_closed)
            self._agent_overlay.collapsed.connect(self._on_overlay_collapsed)
            self.layout.addWidget(self._agent_overlay, 1)
            self._agent_overlay.hide()
            self._agent_inwindow = True
            logger.debug("AgentOverlay embedded (in-window agent mode)")

            # Agent dot (minimal floating indicator, hidden by default)
            self._agent_dot = AgentDot()
            self._agent_dot.hide()
            self._agent_dot.clicked.connect(self._on_dot_clicked)
            self._agent_overlay.execution_state_changed.connect(self._on_execution_state)
            logger.debug("AgentDot created")

            # Agent notch — the summonable compact agent state: a small
            # semi-transparent tab at the top-center of the screen. The agent
            # hotkey raises it (instead of forcing the fullscreen panel);
            # clicking it opens the in-window agent panel.
            self._agent_notch = AgentNotch()
            self._agent_notch.hide()
            # The compact ball trails the cursor arrow's tail: it orbits the
            # pointer on the arrow's own heading.
            self._agent_notch.set_heading_source(self._agent_dot.heading)
            self._agent_notch.clicked.connect(self._on_notch_clicked)
            self._agent_notch.submitted.connect(self._on_notch_submitted)
            self._agent_notch.voice_submitted.connect(self._on_notch_submitted)
            # The notch stays on screen while a chain runs, so it must leave the
            # screen for EVERY screen read - the agent only ever sees captures.
            # Register it on the same hook the execution overlay uses.
            try:
                from player.execution_overlay_bus import bus as _exec_bus
                _exec_bus.extra_capture_hooks.append(
                    self._agent_notch.hide_for_capture)
                # The cursor arrow rides the click point, so it must also leave
                # the screen for every read (replay matching, agent captures).
                _exec_bus.extra_capture_hooks.append(
                    self._agent_dot.hide_for_capture)
            except Exception:
                logger.exception("Could not register the agent capture hooks")
            logger.debug("AgentNotch created")

            # ── Screen-access guard ──
            # The runtime takes this window off screen ONLY while a node needs
            # the real desktop (desktop sequence, handle, desktop form fill,
            # visual conditional).  LLM / orchestrator / code / web nodes run
            # with the window - and the agent chat - up, so progress stays
            # visible instead of the app vanishing for the whole run.
            self._screen_hidden = False
            self._screen_was_shown = False
            self._screen_was_max = False
            self._screen_restore_timer = QTimer(self)
            self._screen_restore_timer.setSingleShot(True)
            # Linger: back-to-back reads/actions stay one hidden block, and the
            # window cannot pop up between two steps of one sequence.
            self._screen_restore_timer.setInterval(700)
            self._screen_restore_timer.timeout.connect(self._screen_restore_now)
            self._screenHideRequested.connect(
                self._screen_hide_now, Qt.BlockingQueuedConnection)
            self._screenShowRequested.connect(
                lambda: self._screen_restore_timer.start(), Qt.QueuedConnection)
            self._recordingFinished.connect(self._on_recording_finished,
                                            Qt.QueuedConnection)
            try:
                from player.execution_overlay_bus import bus as _exec_bus
                _exec_bus.set_screen_hooks(
                    self._screen_access_begin, self._screen_access_end)
            except Exception:
                logger.exception("Could not register the screen-access guard")

            # One poll owns the cursor arrow's visibility: shown while the app is
            # recording, replaying, or showing an agent surface (overlay/notch).
            # Polling is deliberate - the run-end hooks fire on worker threads
            # where QTimer.singleShot never lands, so a one-shot hide would leak.
            self._agent_dot_timer = QTimer(self)
            self._agent_dot_timer.setInterval(150)
            self._agent_dot_timer.timeout.connect(self._poll_agent_dot)
            self._agent_dot_timer.start()

            self._agent_mode_active = False
            self._notch_active = False   # the compact notch is the active agent UI
            self._agent_executing = False  # a chain run started from the agent
            self._manual_run_live = False  # a chain run started from the player
            self._overlay_was_visible = False
            self._dot_was_visible = False
            self._notch_was_visible = False
            self._toggle_throttle = 0.0  # debounce toggle_agent_mode calls

            # Connect toolbar scheduler button to open manager
            try:
                toolbar = getattr(self.graph_view, '_toolbar_widget', None)
                if toolbar:
                    toolbar.scheduler_requested.connect(self.open_scheduler_manager)
                    toolbar.ai_settings_requested.connect(self.open_ai_settings)
                    toolbar.agent_mode_requested.connect(self.toggle_agent_mode)
            except Exception as e:
                logger.error(f"Failed to connect toolbar scheduler: {e}")
            
            logger.debug("Creating menu bar")
            self.create_menu_bar()

            # pynput global hotkey (works even when app is minimized/not focused)
            self._ensure_global_hotkey()

            # ── Code Node Studio (non-modal code editor + AI chat) ──
            # Hosted in the graph's CENTER column as a full-canvas takeover:
            # while open it hides the graph row (canvas + builder chat) and the
            # studio fills the column, so its width adapts to the window.
            try:
                self.code_panel = CodeNodePanel(self)
                self.code_panel.hide()
                cl = getattr(self.graph_view, '_center_layout', None)
                if cl is not None:
                    cl.addWidget(self.code_panel)
                    try:
                        target = getattr(self.graph_view, '_graph_row', None) or \
                            self.graph_view.node_graph_widget
                        cl.setStretch(cl.indexOf(target), 1)
                    except Exception:
                        pass
                self.graph_view.code_node_selected.connect(self._on_code_node_selected)
            except Exception as e:
                logger.error(f"Failed to initialize Code Node Studio: {e}")

            # ── Builder chat (scaffolds system chains into the canvas) ──
            try:
                from .widgets.builder_panel import BuilderPanel, PANEL_WIDTH
                self.builder_panel = BuilderPanel(self)
                self.builder_panel.hide()
                self._builder_width = PANEL_WIDTH
                # The chat is a FLOATING overlay on the canvas' right side
                # (like the dock/panels): the canvas stays full-bleed, so no
                # empty band is painted and the canvas-side button above the
                # chat never moves.
                ui = getattr(self.graph_view, 'ui_components', None)
                if ui is not None:
                    ui.set_builder_panel(self.builder_panel)
                else:
                    cl = getattr(self.graph_view, '_center_layout', None)
                    if cl is not None:
                        cl.addWidget(self.builder_panel)
                # The canvas-side Builder button opens/closes the same chat.
                canvas_btn = getattr(self.graph_view, '_builder_toggle_btn', None)
                if canvas_btn is not None:
                    canvas_btn.clicked.connect(self._on_builder_btn)
            except Exception as e:
                logger.error(f"Failed to initialize Builder panel: {e}")

            logger.debug("UI setup completed successfully")
        except Exception as e:
            logger.error(f"Error setting up UI: {str(e)}")
            logger.error(f"Traceback: {traceback.format_exc()}")
            raise
    
    # Backdrop rules the window chrome swaps between modes: the plain canvas
    # plane in build mode, the panel's own semi-transparent card in agent mode.
    _CHROME_QSS = (
        "QWidget {{ background-color: {bg}; color: {color}; border: none; }}\n"
        "QWidget#appChrome {{ background-color: {card}; }}"
    )

    def _paint_chrome(self, agent: bool):
        """Repaint what the window paints behind whichever mode is on screen.

        Build mode: the canvas plane (unchanged).  Agent mode: the panel's own
        semi-transparent card, with the rest of the window left see-through
        (the window carries WA_TranslucentBackground), so the desktop shows
        through the panel exactly like it does the notch that rides the mouse.
        """
        card = BG_RGBA if agent else GRAPH_PLANE
        try:
            self.central_widget.setStyleSheet(self._CHROME_QSS.format(
                bg="transparent" if agent else GRAPH_PLANE,
                color=TEXT_COLOR,
                card=card,
            ))
        except Exception:
            logger.exception("could not repaint the window chrome")
        try:
            self.menuBar().setStyleSheet(
                self._menu_bar_qss(HEADER_RGBA if agent else DARK_GREY))
        except Exception:
            logger.exception("could not repaint the top bar")

    @staticmethod
    def _menu_bar_qss(bar_bg):
        """Top-bar style; *bar_bg* is the only part the mode switch changes."""
        from .constants import (BLOCK_HOVER, HAIRLINE, ACCENT_SOFT,
                                RADIUS_SM, RADIUS_MD)
        return f"""
                QMenuBar {{
                    background-color: {bar_bg};
                    color: {TEXT_COLOR};
                }}
                /* The corner clusters (mode switch, graph + agent controls,
                   window controls) are plain QWidgets, so the app-wide dark
                   rule paints them opaque on top of the bar - and in agent
                   mode that read as two solid blocks on a see-through bar.
                   They carry no colour of their own: the bar supplies it. */
                QMenuBar QWidget {{
                    background: transparent;
                }}
                QMenuBar::item {{
                    background: transparent;
                    padding: 5px 12px;
                    border-radius: {RADIUS_SM}px;
                }}
                QMenuBar::item:selected {{
                    background: {BLOCK_HOVER};
                }}
                QMenuBar::item:pressed {{
                    background: {BLOCK_HOVER};
                }}
                QMenu {{
                    background-color: {MEDIUM_GREY};
                    color: {TEXT_COLOR};
                    border: 1px solid {HAIRLINE};
                    border-radius: {RADIUS_MD}px;
                }}
                QMenu::item {{
                    padding: 6px 14px;
                    border-radius: {RADIUS_SM}px;
                }}
                QMenu::item:selected {{
                    background-color: {ACCENT_SOFT};
                }}
            """

    def create_menu_bar(self):
        """Create the application menu bar"""
        menu_bar = self.menuBar()
        try:
            menu_bar.setStyleSheet(self._menu_bar_qss(DARK_GREY))
        except Exception:
            pass
        
        # The Exit / Documentation / View menu items are gone — their space now
        # hosts the agent-mode controls and the graph's auxiliary controls (the
        # top-bar clusters built below). The two QActions are kept, attached to
        # the window, so the Ctrl+Shift+A shortcut and the Code Node Studio
        # toggle keep working.
        toggle_agent_action = QAction(_("&Agent Mode"), self)
        toggle_agent_action.setIcon(_tabler_qicon("MESSAGE_2", 16))
        toggle_agent_action.setShortcut(QKeySequence("Ctrl+Shift+A"))
        toggle_agent_action.setShortcutContext(Qt.ApplicationShortcut)
        toggle_agent_action.setCheckable(True)
        toggle_agent_action.triggered.connect(self.toggle_agent_mode)
        self.addAction(toggle_agent_action)
        self._toggle_agent_action = toggle_agent_action

        code_studio_action = QAction(_("Code Node Studio"), self)
        code_studio_action.setCheckable(True)
        code_studio_action.triggered.connect(self._toggle_code_studio)
        self.addAction(code_studio_action)
        self._code_studio_action = code_studio_action

        builder_action = QAction(_("Builder"), self)
        builder_action.setCheckable(True)
        builder_action.setShortcut(QKeySequence("Ctrl+Shift+B"))
        builder_action.setShortcutContext(Qt.ApplicationShortcut)
        builder_action.triggered.connect(self._toggle_builder)
        self.addAction(builder_action)
        self._builder_action = builder_action

        # Modern top bar: our own controls at both ends (the native title bar is
        # gone): mode switch + graph/agent controls on the left, window controls
        # on the right.
        try:
            menu_bar.setFixedHeight(40)
            menu_bar.setCornerWidget(self._build_top_bar_left(), Qt.TopLeftCorner)
            menu_bar.setCornerWidget(self._build_window_controls(), Qt.TopRightCorner)
            menu_bar.installEventFilter(self)
        except Exception:
            pass

    def _make_top_button(self, parent, icon_name, tip, slot, danger=False):
        """One icon button for the window's top bar (same scheme everywhere)."""
        from PyQt5.QtWidgets import QToolButton
        from PyQt5.QtCore import QSize
        from .constants import RADIUS_SM, DANGER_COLOR

        btn = QToolButton(parent)
        btn.setToolTip(tip)
        btn.setCursor(Qt.PointingHandCursor)
        btn.setFixedSize(30, 24)
        try:
            btn.setIcon(_tabler_qicon(icon_name, 16))
            btn.setIconSize(QSize(16, 16))
        except Exception:
            pass
        hover = DANGER_COLOR if danger else "rgba(255,255,255,0.10)"
        btn.setStyleSheet(
            f"QToolButton {{ background: transparent; border: none;"
            f" border-radius: {RADIUS_SM}px; }}"
            f"QToolButton:hover {{ background-color: {hover}; }}"
        )
        btn.clicked.connect(slot)
        return btn

    def _build_window_controls(self):
        """Minimize / maximize-restore / close (top-right corner)."""
        from PyQt5.QtWidgets import QHBoxLayout, QWidget, QLabel
        from .constants import RED_PRIMARY

        bar = QWidget()
        lay = QHBoxLayout(bar)
        # A little padding from the top so the buttons never hug the window /
        # screen top border when the window is maximized.
        lay.setContentsMargins(2, 5, 8, 5)
        lay.setSpacing(2)
        # Stretch spacer: pushes the buttons (and the EXPERIMENTAL badge) to
        # the right edge regardless of window width — at any resolution/DPI.
        lay.addStretch(1)
        # "EXPERIMENTAL" badge — shown only while agent mode is active.
        self._experimental_badge = QLabel(bar)
        self._experimental_badge.setText("EXPERIMENTAL")
        self._experimental_badge.setStyleSheet(
            f"QLabel {{ color: {RED_PRIMARY}; font-weight: bold; font-size: 12px; }}"
        )
        self._experimental_badge.setVisible(False)
        lay.addWidget(self._experimental_badge)
        lay.addWidget(self._make_top_button(
            bar, "MINUS", _("Minimize"), self.showMinimized))
        lay.addWidget(self._make_top_button(
            bar, "SQUARE", _("Maximize / Restore"), self._toggle_maximize))
        lay.addWidget(self._make_top_button(
            bar, "X", _("Close"), self.close, danger=True))
        return bar

    def _build_top_bar_left(self):
        """Top-bar cluster on the LEFT — where the menus used to be.

        Holds the mode switch, the graph's auxiliary controls (scheduler, AI
        settings) and the agent-mode controls (the panel's own action buttons,
        lifted out of the panel header).
        """
        from PyQt5.QtWidgets import QHBoxLayout, QWidget

        bar = QWidget()
        lay = QHBoxLayout(bar)
        lay.setContentsMargins(8, 5, 2, 5)
        lay.setSpacing(2)

        # Mode switch — always visible; icon and action flip with the mode.
        self._agent_mode_btn = self._make_top_button(
            bar, "MESSAGE_2", _("Agent mode"), self._on_agent_mode_btn)
        lay.addWidget(self._agent_mode_btn)

        # Graph auxiliary controls (shown only in build/graph mode).
        self._graph_aux = QWidget(bar)
        gal = QHBoxLayout(self._graph_aux)
        gal.setContentsMargins(0, 0, 0, 0)
        gal.setSpacing(2)
        gal.addWidget(self._make_top_button(
            self._graph_aux, "CALENDAR", _("Scheduler"),
            self.open_scheduler_manager))
        gal.addWidget(self._make_top_button(
            self._graph_aux, "SETTINGS", _("AI Settings"), self.open_ai_settings))
        gal.addWidget(self._make_top_button(
            self._graph_aux, "FILE_TEXT", _("Logs"), self.open_logs))
        gal.addWidget(self._make_top_button(
            self._graph_aux, "REFRESH", _("Check for updates"), self.open_update_check))
        # No Builder button here: its canvas-side floating toggle already
        # opens/closes the chat, so a second one in the top bar is redundant.
        lay.addWidget(self._graph_aux)

        # Agent-mode controls (shown only while the panel is open).
        # No collapse-to-notch button here: the overlay header already carries
        # its own collapse button at the top-right, so a second one in the top
        # bar was redundant.
        self._agent_nav = QWidget(bar)
        nav_lay = QHBoxLayout(self._agent_nav)
        nav_lay.setContentsMargins(0, 0, 0, 0)
        nav_lay.setSpacing(2)
        try:
            overlay = getattr(self, '_agent_overlay', None)
            actions = overlay.detach_header_actions() if overlay else None
            if actions is not None:
                nav_lay.addWidget(actions)
        except Exception:
            logger.exception("Relocating agent header actions failed")
        self._agent_nav.hide()
        lay.addWidget(self._agent_nav)
        return bar

    def _relayout_top_bar(self):
        """Re-run the top bar's corner layouts after toggling agent controls.

        A corner widget's size hint changes with the agent controls, which the
        menu bar does not pick up by itself — so a cluster would otherwise be
        squeezed into the old (hidden) width.
        """
        try:
            menu = self.menuBar()
            for corner in (Qt.TopLeftCorner, Qt.TopRightCorner):
                bar = menu.cornerWidget(corner)
                if bar is not None:
                    bar.adjustSize()
                    bar.updateGeometry()
        except Exception:
            pass

    def _on_agent_mode_btn(self):
        """Top-bar mode switch: graph <-> agent."""
        if self._agent_mode_active:
            self.exit_agent_mode()
        else:
            self.enter_agent_mode()

    def _sync_agent_mode_button(self):
        """Reflect the current mode in the mode switch and the top-bar clusters."""
        aux = getattr(self, '_graph_aux', None)
        if aux is not None:
            aux.setVisible(not self._agent_mode_active)
        btn = getattr(self, '_agent_mode_btn', None)
        if btn is not None:
            if self._agent_mode_active:
                btn.setIcon(_tabler_qicon("LAYOUT_GRID", 16))
                btn.setToolTip(_("Back to build mode"))
            else:
                btn.setIcon(_tabler_qicon("MESSAGE_2", 16))
                btn.setToolTip(_("Agent mode"))
        badge = getattr(self, '_experimental_badge', None)
        if badge is not None:
            badge.setVisible(self._agent_mode_active)
        self._relayout_top_bar()

    def _agent_dot_live(self) -> bool:
        """True while the Arrow pointer should replace the OS cursor.

        The custom cursor IS the app's pointer, so it is on by default while
        the window is up - not only during a run or an agent surface.  A
        recording, a replay or an agent surface keeps it on even when the
        window itself is minimised (those branches come after the default).
        """
        try:
            if self.isVisible() and not self.isMinimized():
                return True
        except Exception:
            logger.debug("main window state unavailable for the cursor arrow",
                         exc_info=True)
        if getattr(self, '_agent_mode_active', False):
            return True
        rec = getattr(self, '_recording_overlay', None)
        if rec is not None and not rec._stop.is_set():
            return True
        ex = getattr(self, '_execution_overlay', None)
        if ex is not None and not ex._stop.is_set():
            return True
        # A web replay walks the REAL pointer but never starts an execution
        # overlay, so it announces itself on the bus instead: without this the
        # browser showed the bare OS cursor while our arrow was somewhere else.
        # A web RECORDING announces itself the same way (no desktop recording
        # overlay exists there either), so the arrow rides the pointer exactly
        # as it does while a desktop sequence is recorded.
        try:
            from player.execution_overlay_bus import bus as _exec_bus
            return (_exec_bus.web_cursor_active()
                    or _exec_bus.web_recording_active())
        except Exception:
            return False

    def _agent_seed(self) -> str:
        """The agent the user has selected: the coworker, else the workspace.

        The coworker (system chain) is the AGENT the user picks in the panel, so
        it owns the identity colour and the noise recipe; the workspace is only
        the fallback while no coworker has been selected.  (The other way round
        made every agent in one workspace look identical: the workspace slug
        never changes as you switch coworker.)
        """
        overlay = getattr(self, '_agent_overlay', None)
        if overlay is not None:
            try:
                seed = overlay.current_chain_seed()
            except Exception:
                seed = ""
            if seed:
                return seed
        try:
            return str(self.graph_view.workspace_slug() or "")
        except Exception:
            logger.debug("no workspace slug for the agent surfaces",
                         exc_info=True)
            return ""

    def _sync_agent_identity(self):
        """Keep the arrow, the bar and the ball on the SELECTED agent.

        Picking another coworker or workspace changes the agent's colour and its
        noise pattern.  The surfaces read the selection here (a cheap poll, and
        only when it actually changed) instead of every place that can select
        one having to remember to push it out - which is how the bar and the
        ball could keep showing the previous agent.
        """
        seed = self._agent_seed()
        if seed == getattr(self, '_agent_identity', None):
            return
        self._agent_identity = seed
        try:
            from .widgets.chain_avatar import chain_avatar_color
            accent = chain_avatar_color(seed or "agent")
        except Exception:
            accent = None
            logger.debug("no accent for the agent surfaces", exc_info=True)
        notch = getattr(self, '_agent_notch', None)
        if notch is not None:
            try:
                notch.set_chain_avatar(seed)
            except Exception:
                logger.exception("Could not theme the agent bar")
        dot = getattr(self, '_agent_dot', None)
        if dot is not None and accent is not None:
            try:
                dot.set_accent(accent)
            except Exception:
                logger.exception("Could not theme the cursor arrow")

    def _poll_agent_dot(self):
        """Keep the cursor arrow shown iff the app is recording, replaying, or
        showing an agent surface (overlay / notch)."""
        dot = getattr(self, '_agent_dot', None)
        if dot is None:
            return
        self._sync_agent_identity()
        from player.execution_overlay_bus import bus as _exec_bus
        if not self._agent_dot_live():
            _exec_bus.set_thinking(False)
            if dot.isVisible():
                dot.hide()
            return
        ex = getattr(self, '_execution_overlay', None)
        # A web replay drives the pointer too, so the arrow is in its executing
        # state even though it owns no execution overlay.
        web_cursor = _exec_bus.web_cursor_active()
        playing = (ex is not None and not ex._stop.is_set()) or web_cursor
        dot.set_execute_mode(bool(getattr(self, '_agent_executing', False) or playing))
        # Manual run: between actions the execution bubble's own row says
        # "thinking ..." while a node reasons.  The arrow never changes.  A web
        # replay is ACTING (its pointer is walking), never thinking.
        thinking = bool(playing and getattr(self, '_manual_run_live', False)
                        and not web_cursor)
        _exec_bus.set_thinking(thinking and not _exec_bus.screen_busy)
        if not dot.isVisible():
            dot.show()

    def open_logs(self):
        """Open the session-log browser (search + level filters)."""
        try:
            from .dialogs.logs_dialog import LogsDialog
            self._logs_dialog = LogsDialog(self)
            self._logs_dialog.show()
        except Exception:
            logger.exception("Failed to open the logs dialog")

    def open_update_check(self):
        """Open the manual peer check-for-updates dialog."""
        try:
            # One instance: the dialog polls the peer every 400 ms, so stacking
            # a new window per click would stack timers over one funnel log.
            existing = getattr(self, "_update_dialog", None)
            try:
                if existing is not None:
                    existing.show()
                    existing.raise_()
                    existing.activateWindow()
                    return
            except Exception:
                self._update_dialog = None
            from .dialogs.update_dialog import UpdateDialog
            self._update_dialog = UpdateDialog(self)
            self._update_dialog.show()
        except Exception:
            logger.exception("Failed to open the update dialog")

    def _toggle_maximize(self):
        if self.isMaximized():
            self.showNormal()
        else:
            self.showMaximized()

    def eventFilter(self, obj, event):
        """Drag the frameless window by its top bar; double-click to maximize."""
        try:
            if obj is self.menuBar():
                et = event.type()
                if et == QEvent.MouseButtonDblClick and event.button() == Qt.LeftButton:
                    if self.menuBar().actionAt(event.pos()) is None:
                        self._toggle_maximize()
                        return True
                elif et == QEvent.MouseButtonPress and event.button() == Qt.LeftButton:
                    if self.menuBar().actionAt(event.pos()) is None:
                        handle = self.windowHandle()
                        if handle is not None and hasattr(handle, "startSystemMove"):
                            handle.startSystemMove()
                        else:
                            self._drag_offset = event.globalPos() - self.frameGeometry().topLeft()
                elif et == QEvent.MouseMove and self._drag_offset is not None:
                    if event.buttons() & Qt.LeftButton:
                        self.move(event.globalPos() - self._drag_offset)
                elif et == QEvent.MouseButtonRelease:
                    self._drag_offset = None
        except Exception:
            pass
        return super().eventFilter(obj, event)
    
    def _on_code_node_selected(self, node):
        """Load the selected Code node into the Code Node Studio."""
        try:
            if hasattr(self, 'code_panel') and self.code_panel is not None:
                self.code_panel.load_node(node)
            self._show_code_studio()
        except Exception as e:
            logger.error(f"Code Node Studio load failed: {e}")

    def _on_builder_btn(self):
        """Top-bar Builder toggle: open/close the builder chat panel."""
        panel = getattr(self, 'builder_panel', None)
        if panel is None:
            return
        if panel.isVisible():
            self._toggle_builder(False)
        else:
            self._toggle_builder(True)

    def _toggle_builder(self, checked=None):
        """Show/hide the Builder chat panel."""
        panel = getattr(self, 'builder_panel', None)
        if panel is None:
            return
        if checked:
            self._show_builder()
        else:
            self._hide_builder()
            return
        action = getattr(self, '_builder_action', None)
        if action is not None:
            action.setChecked(bool(checked))

    def _show_builder(self):
        """Slide the Builder chat in on the RIGHT; the chain canvas stays
        visible and editable on the left (side-by-side, agent-mode look)."""
        panel = getattr(self, 'builder_panel', None)
        if panel is None:
            return
        try:
            self.graph_view._builder_panel_visible = True
            self.graph_view._builder_reserved_width = 536
            self.graph_view.ui_components.set_builder_width(0)
            self.graph_view.ui_components.layout_floating_bars()
        except Exception:
            pass
        self._animate_builder(0, self._builder_target_width())
        action = getattr(self, '_builder_action', None)
        if action is not None:
            action.setChecked(True)
        btn = getattr(self.graph_view, '_builder_toggle_btn', None)
        if btn is not None:
            btn.setChecked(True)

    def _hide_builder(self):
        """Slide the Builder chat out; the canvas reclaims the full width."""
        panel = getattr(self, 'builder_panel', None)
        if panel is None:
            return
        try:
            self.graph_view._builder_panel_visible = False
            self.graph_view._builder_reserved_width = 0
            self.graph_view.ui_components.layout_floating_bars()
        except Exception:
            pass
        self._animate_builder(max(0, panel.width()), 0, then_hide=True)
        action = getattr(self, '_builder_action', None)
        if action is not None:
            action.setChecked(False)
        btn = getattr(self.graph_view, '_builder_toggle_btn', None)
        if btn is not None:
            btn.setChecked(False)

    def _builder_target_width(self):
        """The chat's resting width (its fixed PANEL_WIDTH)."""
        return int(getattr(self, '_builder_width', 0) or 500)

    def _animate_builder(self, start, end, then_hide=False):
        """Slide the chat overlay in/out by animating its width.

        The chat is geometry-positioned (not layout-managed), so the width is
        fed to ``UIComponents.set_builder_width``: the panel slides in from
        the right edge with the canvas untouched behind it.
        """
        ui = getattr(self.graph_view, 'ui_components', None)
        if ui is None:
            return
        try:
            from PyQt5.QtCore import QEasingCurve, QVariantAnimation
            anim = QVariantAnimation(self)
            anim.setDuration(190)
            anim.setStartValue(max(0, int(start)))
            anim.setEndValue(max(0, int(end)))
            anim.setEasingCurve(QEasingCurve.OutCubic)
            anim.valueChanged.connect(
                lambda v: ui.set_builder_width(int(v)))
            anim.finished.connect(
                self._on_builder_hidden if then_hide else self._on_builder_shown)
            anim.start()
            self._builder_anim = anim  # keep the ref alive while it runs
        except Exception:
            try:
                ui.set_builder_width(int(end))
            except Exception:
                pass

    def _on_builder_shown(self):
        """Settle the chat at its resting width once the slide finishes."""
        try:
            self.graph_view.ui_components.set_builder_width(
                self._builder_target_width())
        except Exception:
            pass

    def _on_builder_hidden(self):
        """Close the chat overlay once the slide-out finishes."""
        try:
            self.graph_view.ui_components.set_builder_width(0)
        except Exception:
            pass

    def _toggle_code_studio(self, checked=None):
        """Show/hide the Code Node Studio (View menu)."""
        panel = getattr(self, 'code_panel', None)
        if panel is None:
            return
        if checked:
            self._show_code_studio()
        else:
            self._hide_code_studio()
            return
        action = getattr(self, '_code_studio_action', None)
        if action is not None:
            action.setChecked(bool(checked))
        if checked:
            try:
                sel = self.graph_view.node_graph.selected_nodes() or []
            except Exception:
                sel = []
            code_sel = [n for n in sel
                        if str(getattr(n, '__identifier__', '') or '').lower().endswith('codencode')]
            if code_sel and hasattr(self, 'code_panel'):
                self._on_code_node_selected(code_sel[0])

    def _show_code_studio(self):
        """Open the Code Node Studio as a full-canvas takeover: the node graph
        hides and the studio fills the whole center column (top to bottom,
        below the actions toolbar), so the coding panel gets real space."""
        panel = getattr(self, 'code_panel', None)
        if panel is None:
            return
        try:
            cl = getattr(self.graph_view, '_center_layout', None)
            gw = getattr(self.graph_view, '_graph_row', None) or \
                getattr(self.graph_view, 'node_graph_widget', None)
            if cl is not None:
                gi = cl.indexOf(gw) if gw is not None else -1
                pi = cl.indexOf(panel)
                if gw is not None:
                    try:
                        gw.hide()
                    except Exception:
                        pass
                if gi != -1:
                    cl.setStretch(gi, 0)
                if pi != -1:
                    cl.setStretch(pi, 1)
            panel.setMaximumHeight(16777215)  # no 55% cap — reach the top
        except Exception:
            pass
        # Collapse the floating bars while the studio owns the canvas: they
        # otherwise float over it and cover the studio's own header buttons.
        try:
            self.graph_view.ui_components.set_floating_bars_visible(False)
        except Exception:
            pass
        panel.show()
        panel.raise_()
        # The studio used to fade in; it now unfolds across the canvas instead
        # (one movement, and the graph it replaces never shows through).
        ui_motion.unfold(panel, start_px=8, axis="x")
        action = getattr(self, '_code_studio_action', None)
        if action is not None:
            action.setChecked(True)

    def _hide_code_studio(self):
        """Fold the studio back to the graph (restores the canvas)."""
        panel = getattr(self, 'code_panel', None)
        if panel is not None and panel.isVisible():
            ui_motion.fold_away(panel, end_px=8, axis="x",
                                on_done=self._restore_graph_after_studio)
        else:
            self._restore_graph_after_studio()

    def _restore_graph_after_studio(self):
        """Bring the canvas back — runs once the studio has folded away."""
        panel = getattr(self, 'code_panel', None)
        if panel is not None:
            panel.hide()
        try:
            cl = getattr(self.graph_view, '_center_layout', None)
            gw = getattr(self.graph_view, '_graph_row', None) or \
                getattr(self.graph_view, 'node_graph_widget', None)
            if cl is not None:
                gi = cl.indexOf(gw) if gw is not None else -1
                pi = cl.indexOf(panel) if panel is not None else -1
                if gi != -1:
                    cl.setStretch(gi, 1)
                if pi != -1:
                    cl.setStretch(pi, 0)
                if gw is not None:
                    gw.show()
        except Exception:
            pass
        # Bring the floating bars back now that the canvas is visible again.
        try:
            self.graph_view.ui_components.set_floating_bars_visible(True)
        except Exception:
            pass
        action = getattr(self, '_code_studio_action', None)
        if action is not None:
            action.setChecked(False)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        # Keep the frameless window's corner grip pinned to the bottom-right.
        grip = getattr(self, '_size_grip', None)
        if grip is not None:
            try:
                grip.move(self.central_widget.width() - grip.width() - 2,
                          self.central_widget.height() - grip.height() - 2)
                grip.raise_()
            except Exception:
                pass
        # The Code Node Studio takes over the whole canvas — no height cap
        # needed (it spans top to bottom while open).

    def enter_agent_mode(self):
        """Show the system-chain agent overlay in place of the builder (one window)."""
        overlay = getattr(self, '_agent_overlay', None)
        if overlay is None:
            return
        # Opening the panel replaces the compact notch.
        notch = getattr(self, '_agent_notch', None)
        if notch is not None:
            notch.hide()
        # The base frame's top bar carries agent navigation while the panel is
        # open (the overlay no longer draws its own nav buttons).
        nav = getattr(self, '_agent_nav', None)
        if nav is not None:
            nav.show()
            self._relayout_top_bar()
        if overlay._chat_controller is None:
            self._init_overlay_chat_controller()
        try:
            self.graph_view.hide()
        except Exception:
            pass
        # The window itself turns into the semi-transparent card now (same
        # material as the notch), so the desktop shows through the panel.
        self._paint_chrome(True)
        overlay._set_compact_mode(False)
        overlay.show()
        overlay.raise_()
        overlay._animate_entry()
        self._notch_active = False   # the maximized panel is the agent UI now
        try:
            overlay._input_field.setFocus()
        except Exception:
            pass
        self._agent_mode_active = True
        self._sync_agent_mode_button()
        self._overlay_was_visible = False
        self._dot_was_visible = False
        # The cursor arrow stays on screen in agent mode (overlay included).
        self._poll_agent_dot()
        if hasattr(self, '_toggle_agent_action'):
            self._toggle_agent_action.setChecked(True)
        logger.info("Agent mode entered (in-window overlay)")

    def exit_agent_mode(self):
        """Hide the agent overlay/notch and show the builder again."""
        overlay = getattr(self, '_agent_overlay', None)
        if overlay is not None:
            overlay._keep_web_server = False
            overlay.hide()
        # Back to the opaque canvas plane: the builder must never be see-through.
        self._paint_chrome(False)
        # The graph UI and the agent UI are never shown at the same time.
        notch = getattr(self, '_agent_notch', None)
        if notch is not None:
            notch.retreat()
        nav = getattr(self, '_agent_nav', None)
        if nav is not None:
            nav.hide()
            self._relayout_top_bar()
        try:
            self.graph_view.show()
        except Exception:
            pass
        try:
            if self.isMinimized():
                self.showNormal()
            self.raise_()
        except Exception:
            pass
        self._agent_mode_active = False
        self._notch_active = False
        self._sync_agent_mode_button()
        # Leaving agent mode drops the cursor arrow (unless a run is still live).
        self._poll_agent_dot()
        if hasattr(self, '_toggle_agent_action'):
            self._toggle_agent_action.setChecked(False)
        logger.info("Agent mode exited (back to builder)")

    def toggle_agent_mode(self, checked=None):
        """Toggle agent mode (Ctrl+Shift+A).

        Not active → enter agent mode (show dot, minimize GUI).
        Active, main GUI focused → exit agent mode (restore GUI).
        Active, main GUI NOT focused → toggle dot ↔ overlay.
        """
        # Debounce: both QAction and pynput can fire for the same press
        now = time.time()
        if now - self._toggle_throttle < 0.3:
            return
        self._toggle_throttle = now

        # In-window switch: on the canvas the hotkey summons the bar that
        # follows the pointer; once in agent mode the SAME hotkey never leaves
        # agent mode - it toggles bar ↔ avatar bubble.  The way back to the
        # builder is the chat panel's own back button.
        if getattr(self, '_agent_inwindow', False):
            self.toggle_agent_notch()
            return

        try:
            overlay = getattr(self, '_agent_overlay', None)
            dot = getattr(self, '_agent_dot', None)
            if overlay is None:
                return

            if self._agent_mode_active:
                # Agent mode is active
                if self.isActiveWindow():
                    # Main GUI was restored by user → exit agent mode
                    self._agent_mode_active = False
                    if dot:
                        dot.hide()
                    overlay.hide()
                    overlay._stop_event.set()
                    self._restore_window()
                    if hasattr(self, '_toggle_agent_action'):
                        self._toggle_agent_action.setChecked(False)
                    logger.info("Agent mode deactivated")
                    return

                # Toggle between dot and overlay
                if overlay.isVisible():
                    overlay._collapse_to_dot()
                elif dot and dot.isVisible():
                    dot.hide()
                    if overlay._chat_controller is None:
                        self._init_overlay_chat_controller()
                    cursor = QCursor.pos()
                    overlay.show_overlay(
                        cursor.x() - overlay.width() // 2,
                        cursor.y() - 20,
                    )
            else:
                # Enter agent mode
                if overlay._chat_controller is None:
                    self._init_overlay_chat_controller()
                self.showMinimized()
                if dot:
                    dot.set_execute_mode(False)
                    dot.show()
                self._agent_mode_active = True
                if hasattr(self, '_toggle_agent_action'):
                    self._toggle_agent_action.setChecked(True)
                logger.info("Agent mode activated")
        except Exception:
            logger.exception("toggle_agent_mode: error")

    def _ensure_global_hotkey(self):
        """Start a pynput listener for Ctrl+Shift+A when app is not focused.

        QAction shortcuts only fire when the Qt app has focus.
        pynput hooks into the OS input stack and works globally.
        Uses the gate's live key state (not modifier tracking) so key-repeat
        races can't desync the modifier state from the physical keyboard.
        """
        if getattr(self, '_hotkey_listener', None) is not None:
            return

        _vk_ctrl = 0x11
        _vk_shift = 0x10
        try:  # LoOper/ on sys.path: the app and the test suite both run that way
            from platform_gate import async_key_state
        except ImportError:  # imported as LoOper.*
            from ..platform_gate import async_key_state

        def on_press(key):
            # Escape dismisses the summoned bar into its bubble, wherever it is:
            # the bar rides the pointer over any app, so it usually owns no
            # keyboard focus to receive the key itself.
            if getattr(key, 'vk', None) == 0x1B:
                notch = getattr(self, '_agent_notch', None)
                if (notch is not None and notch.isVisible()
                        and not notch.is_compact()):
                    QTimer.singleShot(0, notch.compact)
                return
            # Match 'A' via char or virtual-key code (0x41)
            ch = getattr(key, 'char', None)
            vk = getattr(key, 'vk', None)
            if not ((ch and (ch.lower() == 'a' or ch == '\x01')) or vk == 0x41):
                return
            try:
                if async_key_state(_vk_ctrl) and async_key_state(_vk_shift):
                    logger.info("Global hotkey Ctrl+Shift+A detected via pynput")
                    from PyQt5.QtCore import QTimer
                    QTimer.singleShot(0, self.toggle_agent_mode)
            except Exception:
                logger.exception("pynput on_press error")

        self._hotkey_listener = pynput_keyboard.Listener(on_press=on_press)
        self._hotkey_thread = threading.Thread(
            target=self._hotkey_listener.start, daemon=True
        )
        self._hotkey_thread.start()
        logger.debug("Global hotkey listener (Ctrl+Shift+A) started via pynput")

    def _init_overlay_chat_controller(self):
        """Create the SimpleChainRouter and inject it into the overlay."""
        try:
            overlay = self._agent_overlay
            # Resolve chains dir — chains/ is sibling of LoOper/ dir.
            # main_window.py lives at LoOper/NGUI/, so two dirname calls
            # reach LoOper/ (one fewer than agent_mode.py at NGUI/widgets/).
            import sys as _sys
            if getattr(_sys, "frozen", False):
                exe_dir = os.path.dirname(_sys.executable)
                chains_dir = os.path.join(exe_dir, "chains")
                if not os.path.isdir(chains_dir):
                    chains_dir = os.path.join(exe_dir, "_internal", "chains")
            else:
                project_root = os.path.dirname(
                    os.path.dirname(os.path.abspath(__file__))
                )
                chains_dir = os.path.join(project_root, "chains")

            from player import workspace as wsmod
            from player.agentic_ops import SimpleChainRouter
            # Agent mode is scoped by WORKSPACE now: one agent per workspace,
            # and its chains are that workspace's folder.
            workspaces_root = wsmod.root_for_chains(chains_dir)
            active_slug = ''
            try:
                active_slug = str(self.graph_view.workspace_slug() or '')
            except Exception:
                logger.debug('no workspace on the canvas yet', exc_info=True)
            controller = SimpleChainRouter(
                chains_dir=chains_dir,
                workspaces_root=workspaces_root,
                workspace_slug=active_slug,
            )

            overlay.set_chat_controller(controller)
            logger.debug("Overlay chat controller initialized")
        except Exception as e:
            logger.error(f"Failed to init overlay chat controller: {e}")

    def _on_overlay_closed(self):
        """Overlay closed — in-window that means 'back to the builder'."""
        if getattr(self, '_agent_inwindow', False):
            self.exit_agent_mode()
            return
        # Legacy floating-overlay close: exit agent mode and restore the window.
        self._agent_mode_active = False
        if hasattr(self, '_toggle_agent_action'):
            self._toggle_agent_action.setChecked(False)
        if hasattr(self, '_agent_dot'):
            self._agent_dot.hide()
        self._overlay_was_visible = False
        self._dot_was_visible = False
        self._restore_window()

    def _on_dot_clicked(self):
        """Expand the minimal dot into the full agent overlay."""
        try:
            dot = getattr(self, '_agent_dot', None)
            overlay = self._agent_overlay
            if dot:
                dot.hide()
            if overlay._chat_controller is None:
                self._init_overlay_chat_controller()
            cursor = QCursor.pos()
            overlay.show_overlay(
                cursor.x() - overlay.width() // 2,
                cursor.y() - 20,
            )
        except Exception:
            logger.exception("_on_dot_clicked: error")

    def toggle_agent_notch(self):
        """Hotkey: summon the agent bar, or toggle bar ↔ bubble.

        On the canvas it summons the bar that follows the pointer (the builder
        is hidden while it is up: the graph UI and the agent UI are never shown
        at the same time).  Once in agent mode the SAME hotkey never leaves
        agent mode - it shrinks the bar into its avatar bubble and back; the
        builder comes back from the chat panel's back button.
        """
        notch = getattr(self, '_agent_notch', None)
        if notch is None:
            return
        # An open panel gives way to the bar again (stay in agent mode).
        overlay = getattr(self, '_agent_overlay', None)
        if overlay is not None and overlay.isVisible():
            self.collapse_agent_to_notch()
            return
        if self._agent_mode_active:
            notch.toggle_compact()
            return
        self._show_agent_notch()

    def _show_agent_notch(self):
        """Show the compact agent notch: graph hidden, app tucked away."""
        notch = getattr(self, '_agent_notch', None)
        if notch is None:
            return
        overlay = getattr(self, '_agent_overlay', None)
        if overlay is not None and overlay._chat_controller is None:
            self._init_overlay_chat_controller()
        # The base frame's agent nav belongs to the maximized panel only.
        nav = getattr(self, '_agent_nav', None)
        if nav is not None:
            nav.hide()
            self._relayout_top_bar()
        try:
            self.graph_view.hide()
        except Exception:
            pass
        # Only the notch stays on screen: the builder is tucked away so the
        # graph UI and the agent UI are never visible together.
        try:
            self.showMinimized()
        except Exception:
            pass
        # Left slot of the bubble: the SELECTED agent's procedural avatar (and
        # its colour for the bar and the arrow) - see _sync_agent_identity.
        self._sync_agent_identity()
        notch.summon()   # repositions and drops in from the screen edge
        self._agent_mode_active = True
        self._notch_active = True
        self._sync_agent_mode_button()
        if hasattr(self, '_toggle_agent_action'):
            self._toggle_agent_action.setChecked(True)
        logger.info("Agent notch shown (compact agent mode)")

    def collapse_agent_to_notch(self):
        """Collapse the maximized agent panel back to the compact notch.

        One-click counterpart to the hotkey workaround: takes the panel down
        to the notch (still agent mode; the web server is kept alive).
        """
        overlay = getattr(self, '_agent_overlay', None)
        if overlay is not None:
            overlay._keep_web_server = True
        # Notch up first: the panel leaves with the window minimize, so hiding
        # it before the notch was ready is what showed a blank frame.
        self._show_agent_notch()
        if overlay is not None:
            overlay.hide()

    def _on_notch_clicked(self):
        """Notch clicked — open the full in-window agent panel."""
        notch = getattr(self, '_agent_notch', None)
        if notch is not None:
            notch.retreat()
        # The in-window panel needs the main window on screen (the notch floats
        # even while the app is minimized), so restore it first.
        try:
            if self.isMinimized():
                self.showNormal()
            else:
                self.show()
            self.raise_()
            self.activateWindow()
        except Exception:
            logger.exception("_on_notch_clicked: window restore failed")
        self.enter_agent_mode()

    def _on_notch_submitted(self, text):
        """Send the bar's query, then fold the bar into its avatar bubble.

        The bubble stays on screen and keeps following the pointer while the
        run processes (it turns red, and only leaves for each screen read).
        Clicking it opens the maximized panel, to read the reply.
        """
        overlay = getattr(self, '_agent_overlay', None)
        if overlay is None:
            return
        if overlay._chat_controller is None:
            self._init_overlay_chat_controller()
        if text:
            try:
                overlay._submit_text(text)
            except Exception:
                logger.exception("_on_notch_submitted: dispatch failed")
            # The query is in flight: the bar folds into its bubble, which
            # keeps following the pointer and turns red while the run lasts.
            notch = getattr(self, '_agent_notch', None)
            if notch is not None:
                notch.compact()

    def _on_execution_state(self, executing: bool):
        """Reflect agent execution on the notch; the cursor arrow follows suit."""
        self._agent_executing = bool(executing)
        notch = getattr(self, '_agent_notch', None)
        if notch is not None:
            notch.set_execute(executing)
            # The compact notch is the agent UI in use: keep IT on screen during
            # the run.  _notch_active is set while the notch is the active agent
            # UI (it survives the per-capture hide); _notch_was_visible covers a
            # graph run started while the notch was up.
            if executing and (self._notch_active or self._notch_was_visible):
                if not notch.isVisible():
                    notch.reposition()
                    notch.show()
                notch.raise_()
        # The arrow itself is owned by the visibility poll (_poll_agent_dot).
        self._poll_agent_dot()

    def _on_overlay_collapsed(self):
        """Overlay collapsed by its header button."""
        if getattr(self, '_agent_inwindow', False):
            # In-window: collapse to the compact notch (one clear state) instead
            # of leaving the maximized window open but empty.
            self.collapse_agent_to_notch()
            return
        if self._agent_mode_active:
            dot = getattr(self, '_agent_dot', None)
            if dot:
                dot.set_execute_mode(False)
                dot.show()

    def _hide_agent_overlay(self):
        """Hide the agent overlay before chain execution (record what was visible).

        The cursor arrow is deliberately NOT hidden: the visibility poll keeps
        it on screen through recording and replay (it is the "app is working"
        cue), and it blanks itself for every screen read instead.
        """
        overlay = getattr(self, '_agent_overlay', None)
        notch = getattr(self, '_agent_notch', None)
        self._overlay_was_visible = False
        self._dot_was_visible = False
        # The COMPACT NOTCH is deliberate user-only UI and stays on screen while
        # a run processes (it is hidden for each screen read instead, so the
        # agent never sees it).  Taking it down only hid who the user talks to.
        self._notch_was_visible = bool(notch is not None and notch.isVisible())
        if overlay and overlay.isVisible():
            self._overlay_was_visible = True
            overlay.hide()

    # ── Screen-access guard ───────────────────────────────────────────

    def _screen_access_begin(self):
        """Take the app off screen for a screen read/action (any thread).

        Blocks until the window is really hidden, so the capture can never
        contain it and a click can never land on it.
        """
        if QThread.currentThread() == self.thread():
            self._screen_hide_now()
        else:
            self._screenHideRequested.emit()

    def _screen_access_end(self):
        """Let the app come back once no screen access is left (any thread)."""
        if QThread.currentThread() == self.thread():
            self._screen_restore_timer.start()
        else:
            self._screenShowRequested.emit()

    def _screen_hide_now(self):
        """GUI thread: hide the window for a screen read/action."""
        self._screen_restore_timer.stop()
        # Re-check visibility instead of trusting the flag: another path may
        # have re-shown the window mid-run, and a capture must never see it.
        if not self.isVisible() or self.isMinimized():
            return
        if not self._screen_hidden:
            self._screen_was_max = self.isMaximized()
        self._screen_hidden = True
        self._screen_was_shown = True
        self.hide()

    def _screen_restore_now(self):
        """GUI thread: bring the window back after the linger, focus untouched.

        Restoring WITHOUT activation keeps the keyboard focus on the app the
        automation is driving, so a sequence that resumes right after still
        types into the right window.  The attribute alone is not enough on
        Windows - a window that comes back under the cursor can still end up
        holding the foreground (and a maximized restore re-activates it), which
        is what made a following desktop write land in Arrow while the target
        element received nothing - so the pre-show foreground is put back.
        """
        if not self._screen_hidden:
            return
        self._screen_hidden = False
        was_shown, was_max = self._screen_was_shown, self._screen_was_max
        self._screen_was_shown = False
        if not was_shown:
            return
        # Who owns the keyboard right now - the app the chain is driving.
        target = self._foreign_foreground()
        self.setAttribute(Qt.WA_ShowWithoutActivating, True)
        try:
            if was_max:
                self.showMaximized()
            else:
                self.showNormal()
        finally:
            self.setAttribute(Qt.WA_ShowWithoutActivating, False)
        self._hand_back_foreground(target)

    def _foreign_foreground(self):
        """HWND of the foreground window when it is NOT this app (else 0)."""
        try:  # LoOper/ on sys.path: the app and the test suite both run that way
            from player.desktop_focus import current_foreign_window
        except ImportError:  # imported as LoOper.*
            from ..player.desktop_focus import current_foreign_window
        return current_foreign_window()

    def _hand_back_foreground(self, hwnd):
        """Give the keyboard back to *hwnd* after this window came back."""
        try:  # LoOper/ on sys.path: the app and the test suite both run that way
            from player.desktop_focus import hand_back_foreground
        except ImportError:  # imported as LoOper.*
            from ..player.desktop_focus import hand_back_foreground
        hand_back_foreground(hwnd)
    
    def new_chain(self):
        """Clears the graph to start a new chain."""
        self.graph_view.clear_graph()
        # A new chain is a different chain: give it its own fresh web browser
        # scope so its recordings never reuse the previous chain's story.
        try:
            cfg_mgr = getattr(self.graph_view, 'config_manager', None)
            if cfg_mgr is not None and hasattr(cfg_mgr, 'reset_chain_scope'):
                cfg_mgr.reset_chain_scope()
            # Workspaces: a chain created on this canvas belongs to the
            # workspace the canvas is scoped to (the workspace bar).
            if cfg_mgr is not None:
                cfg_mgr._current_chain_workspace = str(
                    getattr(self.graph_view, 'workspace_slug', lambda: '')()
                    or '')
        except Exception:
            pass

    def record_sequence(self):
        """Starts the recording process with user input for sequence name.

        Returns True only when recording actually started (False when the name
        prompt was cancelled): the canvas asks for this so a pending "insert
        the recorded sequence node here" request is dropped instead of firing
        on the next recording started from anywhere else.
        """
        logger.info("Record sequence requested")
        try:
            # Get sequence name from user
            logger.debug("Showing sequence name input dialog")
            sequence_name, ok = QInputDialog.getText(
                self,
                _("Record New Sequence"),
                _("Enter sequence name:"),
                text=_("new_sequence")
            )
            
            if ok and sequence_name.strip():
                logger.info(f"Starting recording for sequence: {sequence_name.strip()}")
                self.start_recording(sequence_name.strip())
                return True
            elif ok:
                logger.warning("User provided empty sequence name")
                QMessageBox.warning(self, _("Invalid Input"), _("Please enter a valid sequence name."))
            else:
                logger.info("User cancelled sequence recording")
        except Exception as e:
            logger.error(f"Error in record_sequence: {str(e)}")
            logger.error(f"Traceback: {traceback.format_exc()}")
            QMessageBox.critical(self, _("Recording Error"), f"Failed to start recording: {str(e)}")
        return False

    def execute_chain_config(self, chain_config):
        """Execute a specific chain configuration."""
        try:
            # A new run invalidates the previous run's snapshot used by the
            # Code Node Studio run-replay.
            self._last_player = None
            # Create a deterministic temporary file name based on chain_config md5 hash
            # so that the same chain always gets the same chain_id for context persistence.
            import hashlib
            config_json = json.dumps(chain_config, sort_keys=True, ensure_ascii=False)
            config_hash = hashlib.md5(config_json.encode('utf-8')).hexdigest()[:12]
            
            import tempfile
            temp_dir = tempfile.gettempdir()
            temp_filename = os.path.join(temp_dir, f"temp_chain_{config_hash}.json")
            
            logger.info(f"Saving chain configuration to temporary file: {temp_filename}")
            with open(temp_filename, 'w') as f:
                json.dump(chain_config, f, indent=4)
            logger.debug("Chain configuration saved successfully")
            
            # Store temp file path for context node dialog chain_id derivation
            # (only when no real chain file is open - a real file keeps its
            # own identity, so web browser scopes stay durable).
            try:
                cfg_mgr = getattr(self.graph_view, 'config_manager', None)
                if cfg_mgr:
                    if not getattr(cfg_mgr, '_current_chain_file', ''):
                        cfg_mgr._current_chain_file = temp_filename
            except Exception:
                pass

            # Shared web browser scope for playback: the chain runs on the
            # app-wide durable browser (the same one recordings use), so
            # cookies/history recorded once - e.g. a Google login - are
            # present in every run mode and survive app restarts.  While a
            # web recording is actively capturing on that browser, playback
            # must NOT drive it (its actions would be recorded as the
            # user's): it runs on an isolated browser instead.
            web_chain_key = None
            web_isolated = False
            try:
                cfg_mgr = getattr(self.graph_view, 'config_manager', None)
                if cfg_mgr:
                    web_chain_key = getattr(cfg_mgr, '_chain_scope_key', None) or None
                node_ops = getattr(self.graph_view, 'node_operations', None)
                if web_chain_key and getattr(node_ops, '_web_recording_active', False):
                    logger.info(
                        "Web recording in progress - chain playback uses an "
                        "isolated browser instead of the shared browser"
                    )
                    web_chain_key = None
                    web_isolated = True
            except Exception:
                web_chain_key = None
                web_isolated = False
            
            # Hide the floating agent overlay so it doesn't block automation
            self._hide_agent_overlay()

            # Minimizing is NOT needed: the runtime hides the window itself, per
            # node, while a node actually reads or drives the screen (see the
            # screen-access guard in setup_ui), so thinking nodes keep it up
            # with their progress visible.
            logger.debug("Starting playback (screen-access guard manages the window)")

            # Use QTimer to delay chain execution start, allowing window to minimize properly
            def start_playback_delayed():
                # From here on the cursor reports thinking vs acting.
                self._manual_run_live = True
                # Execute the chain directly using MultiSequencePlayer
                logger.info(f"Starting direct chain execution with config: {temp_filename}")

                # Orange replay overlay: element boxes, cursor trail + click
                # rings, and a banner naming the action about to run.  Created
                # here (GUI thread, this is a QTimer callback) and torn down in
                # _restore_window when the run ends.
                self._execution_overlay = None
                self._exec_stop = threading.Event()
                try:
                    from .widgets.execution_overlay import ExecutionOverlay
                    from player.execution_overlay_bus import bus as _exec_bus
                    _exec_bus.reset()
                    _ov = ExecutionOverlay(self._exec_stop)
                    _ov.start()
                    self._execution_overlay = _ov
                except Exception as _ov_err:
                    logger.warning(f"Execution overlay unavailable: {_ov_err}")
                try:
                    # Import MultiSequencePlayer for direct execution
                    from player.multi_sequence_player import MultiSequencePlayer
                    from PyQt5.QtWidgets import QInputDialog, QLineEdit

                    # ── Helper: determine if an Input node is a true starting node ──
                    # Scan all nodes' connections in the raw config to see if any
                    # other node connects TO this input (making it mid-chain).
                    def _is_entry_input(node_id):
                        for _list_key in (
                            'sequences', 'conditional_nodes', 'llm_nodes',
                            'input_nodes', 'code_nodes', 'context_nodes',
                            'chain_import_nodes', 'container_nodes', 'handle_nodes', 'mcp_nodes',
                            'form_filler_nodes', 'web_sequences',
                        ):
                            for _node in chain_config.get(_list_key, []):
                                for _conn in _node.get('connections', []):
                                    if _conn.get('target_node_id') == node_id:
                                        return False
                        return True

                    # ── Pre-collect input for Input nodes (main thread safe) ──
                    # QInputDialog must NOT be called from background threads (Qt crash).
                    # We scan chain_config for Input nodes with user_prompt set
                    # and collect their values HERE on the main thread before the
                    # background execution thread starts.
                    # Only collect from TRULY starting nodes — Input nodes that sit
                    # mid-chain (targeted by another node's connection) will prompt
                    # at runtime via ask_user_callback.
                    # Entry carry nodes (no prompt, no default, not agent-modifiable)
                    # cannot resolve in a manual run — there is no agent query to
                    # carry and no upstream — so their value is asked here too;
                    # cancelling keeps the old hard-fail behavior.
                    _collected_inputs = {}
                    try:
                        _input_nodes = chain_config.get('input_nodes', [])
                        if _input_nodes:
                            for _inp in _input_nodes:
                                _node_id = _inp.get('node_id') or _inp.get('id')
                                if _node_id and not _is_entry_input(_node_id):
                                    logger.info(
                                        '[INPUT] Skipping pre-collect for mid-chain '
                                        'Input node %s (will prompt at runtime)',
                                        _node_id,
                                    )
                                    continue
                                _user_prompt = _inp.get('user_prompt', '') or ''
                                _label = _inp.get('label', '') or ''
                                _default = _inp.get('default_value', '') or ''
                                if not _user_prompt:
                                    # Value-holder node (agent query passthrough).
                                    # Defaults and agent-modifiable nodes resolve
                                    # without help — only true carry nodes ask.
                                    if _default or bool(_inp.get('agent_modifiable', False)):
                                        continue
                                    _prompt = (
                                        f"Enter value for '{_label}':"
                                        if _label else 'Enter input value:'
                                    )
                                else:
                                    _prompt = _user_prompt or _label or 'Enter input value:'
                                from player.qt_input import ask_text
                                _result, _ok = ask_text(
                                    _prompt, default=_default,
                                )
                                if _ok and _result is not None:
                                    if _node_id:
                                        _collected_inputs[_node_id] = _result
                                        logger.info(
                                            '[INPUT] Pre-collected input for node %s (%d chars)',
                                            _node_id, len(_result),
                                        )
                    except Exception as _e:
                        logger.warning('[INPUT] Failed to pre-collect input: %s', _e)

                    # ── Ask-user callback (marshals QInputDialog to main thread) ──
                    # Used at runtime when mid-chain Input nodes are reached.
                    # Uses _BgInputDialogHelper with BlockingQueuedConnection to route
                    # the dialog to the main thread (QTimer.singleShot won't work from
                    # a bg thread because there's no Qt event loop on that thread).
                    _bg_dialog_helper = _BgInputDialogHelper(self)
                    def _ask_user_from_bg_thread(question):
                        return _bg_dialog_helper.ask(question)
                    def _ask_user_v2_from_bg_thread(request):
                        return _bg_dialog_helper.ask_rich(request)
                    
                    # Execute the chain in a separate thread to avoid blocking the
                    # UI.  Module-level `threading` is used: a nested import here
                    # would make `threading` LOCAL to this whole function and break
                    # the overlay's threading.Event() above (UnboundLocalError).
                    
                    def execute_chain(collected=_collected_inputs):
                        try:
                            logger.info("Starting chain execution in background thread")
                            
                            # Load the chain configuration from the temporary file inside the thread
                            logger.debug(f"Reading chain configuration from {temp_filename}")
                            with open(temp_filename, 'r') as f:
                                thread_chain_config = json.load(f)
                            
                            # Import and start keyboard monitoring for ESC key abort
                            from player.keyboard_monitor import start_global_monitoring, stop_global_monitoring, create_stop_flag
                            from player.multi_sequence_player import play_chain_with_tailcalls
                            
                            # Start ESC key monitoring
                            logger.info("Starting keyboard monitoring...")
                            start_global_monitoring()
                            stop_flag = create_stop_flag()
                            
                            # Create callback for visual error reporting when a node fails
                            def _on_node_failed(node_id, node_type, node_data):
                                """Called from background thread when a node fails"""
                                QTimer.singleShot(0, lambda: self._highlight_failed_node(node_id, node_type))

                            # Output nodes with 'show popup on finish' block here:
                            # the chain thread waits on the main thread until the user
                            # closes the dialog (QTimer.singleShot cannot be used from
                            # this event-loop-less worker thread).
                            def _on_output_ready(label, content, **kwargs):
                                """Called from background thread when an output node fires with popup_on_finish.
                                Renders the node's render_mode (text/audio/markdown/html/image) and
                                pauses execution until the popup is closed."""
                                logger.info('[OUTPUT] on_output_ready from bg thread (label="%s", %d chars, mode=%s)',
                                            label, len(content or ''), kwargs.get('mode'))
                                _bg_dialog_helper.show_output(
                                    label, content,
                                    mode=str(kwargs.get('mode') or 'text'),
                                    asset=kwargs.get('asset'),
                                )
                            
                            try:
                                # Execute the chain with stop flag for ESC key abort.
                                # Self-callback handoffs (a chain importing itself)
                                # are followed in a flat loop — each handoff
                                # releases the previous execution and starts a
                                # fresh run of the same chain.
                                logger.info("Executing chain...")
                                result, player = play_chain_with_tailcalls(
                                    temp_filename,
                                    ask_user_callback=_ask_user_from_bg_thread,
                                    ask_user_v2_callback=_ask_user_v2_from_bg_thread,
                                    pre_collected_inputs=collected,
                                    on_node_failed=_on_node_failed,
                                    on_output_ready=_on_output_ready,
                                    stop_flag=stop_flag,
                                    web_chain_key=web_chain_key,
                                    web_isolated=web_isolated,
                                )
                                logger.info(f"Chain execution completed with result: {result}")
                                try:
                                    # Retain the finished player (workflow_executor +
                                    # port_store + llm_executor) for the Code Node
                                    # Studio to replay a node against real data.
                                    self._last_player = player
                                except Exception:
                                    pass
                                
                                # Output-node popups fire mid-execution (the callback
                                # above blocks until closed), so there is nothing left to
                                # show once the chain finishes.
                                thread_output_nodes = thread_chain_config.get("output_nodes", [])
                                if thread_output_nodes:
                                    logger.debug(
                                        '[OUTPUT] %d output node(s) handled by the mid-execution popup',
                                        len(thread_output_nodes),
                                    )
                            finally:
                                # Always stop monitoring when done
                                logger.info("Stopping keyboard monitoring...")
                                stop_global_monitoring()
                            
                            # Clean up temporary file
                            try:
                                if os.path.exists(temp_filename):
                                    os.remove(temp_filename)
                                    logger.debug(f"Temporary file {temp_filename} cleaned up")
                            except OSError as cleanup_error:
                                logger.warning(f"Failed to clean up temporary file: {cleanup_error}")
                            
                            # Restore window after playback completes
                            QTimer.singleShot(0, lambda: self._restore_window())
                            
                        except Exception as e:
                            logger.error(f"Error during chain execution: {e}")
                            import traceback
                            logger.error(f"Chain execution traceback: {traceback.format_exc()}")
                            
                            # Stop monitoring on error
                            try:
                                from player.keyboard_monitor import stop_global_monitoring
                                stop_global_monitoring()
                            except:
                                pass
                            
                            # Restore window and show error
                            error_msg = str(e)
                            QTimer.singleShot(0, lambda: self._handle_playback_error(error_msg))
                            
                            # Clean up temporary file even on error
                            try:
                                if os.path.exists(temp_filename):
                                    os.remove(temp_filename)
                            except OSError:
                                pass
                        finally:
                            # Tear the execution overlay down from THIS thread.
                            # QTimer.singleShot(0, _restore_window) is created in
                            # this event-loop-less worker thread, so it NEVER
                            # fires (recording_overlay.py documents the same
                            # trap) - the overlay reads this thread-safe stop
                            # event on its own GUI timer instead.
                            _es = getattr(self, "_exec_stop", None)
                            if _es is not None:
                                try:
                                    _es.set()
                                except Exception:
                                    pass
                    
                    # Start execution in background thread
                    execution_thread = threading.Thread(target=execute_chain, daemon=True)
                    execution_thread.start()
                    logger.info("Chain execution thread started")
                            
                except Exception as e:
                    logger.error(f"Error initializing chain execution: {e}")
                    import traceback
                    logger.error(f"Chain initialization traceback: {traceback.format_exc()}")
                    
                    # Restore window and show error
                    error_msg = str(e)
                    QTimer.singleShot(0, lambda: self._handle_playback_error(error_msg))
                    
                    # Clean up temporary file even on error
                    try:
                        if os.path.exists(temp_filename):
                            os.remove(temp_filename)
                    except OSError:
                        pass
            
            # Use QTimer to start playback after window minimizes
            QTimer.singleShot(500, start_playback_delayed)  # 500ms delay
                    
        except Exception as e:
            logger.error(f"Error in execute_chain_config: {str(e)}")
            logger.error(f"Traceback: {traceback.format_exc()}")
            QMessageBox.critical(self, _("Chain Error"), f"Failed to run chain: {str(e)}")

    def run_chain(self):
        """Runs the current automation chain by saving it to a temporary file and passing it to the player."""
        logger.info("Run chain requested")
        try:
            # Clear the JSON cache to ensure we have the most updated version of all chains
            logger.info("Clearing JSON cache before chain execution")
            try:
                from player.json_cache import clear_cache
                clear_cache()
                logger.info("JSON cache cleared successfully")
            except ImportError as e:
                logger.warning(f"Failed to import cache clearing function: {e}")
            except Exception as e:
                logger.warning(f"Failed to clear cache: {e}")
            
            logger.debug("Getting chain configuration from graph view")
            chain_config = self.graph_view.get_chain_config()
            if not chain_config:
                logger.warning("No chain configuration available")
                QMessageBox.warning(self, _("No Chain"), _("No chain configuration available to run."))
                return

            # Check if there are any nodes to run (sequences, conditionals, LLM, or chain imports)
            sequences = chain_config.get('sequences', [])
            conditional_nodes = chain_config.get('conditional_nodes', [])
            llm_nodes = chain_config.get('llm_nodes', [])
            chain_import_nodes = chain_config.get('chain_import_nodes', [])
            code_nodes = chain_config.get('code_nodes', [])
            container_nodes = chain_config.get('container_nodes', [])
            context_nodes = chain_config.get('context_nodes', [])
            input_nodes = chain_config.get('input_nodes', [])
            handle_nodes = chain_config.get('handle_nodes', [])
            mcp_nodes = chain_config.get('mcp_nodes', [])
            output_nodes = chain_config.get('output_nodes', [])
            web_sequences = chain_config.get('web_sequences', [])
            form_filler_nodes = chain_config.get('form_filler_nodes', [])
            
            total_nodes = len(sequences) + len(conditional_nodes) + len(llm_nodes) + len(chain_import_nodes) + len(code_nodes) + len(container_nodes) + len(context_nodes) + len(input_nodes) + len(handle_nodes) + len(mcp_nodes) + len(output_nodes) + len(web_sequences) + len(form_filler_nodes)
            if total_nodes == 0:
                logger.warning("No nodes in chain configuration")
                QMessageBox.warning(self, _("Empty Chain"), _("No nodes found in the current chain."))
                return

            self.execute_chain_config(chain_config)

        except Exception as e:
            logger.error(f"Error in run_chain: {str(e)}")
            logger.error(f"Traceback: {traceback.format_exc()}")
            QMessageBox.critical(self, _("Chain Error"), f"Failed to run chain: {str(e)}")

    def open_chain(self):
        """Open a chain: the app's own picker, not the OS file dialog."""
        # Asked BEFORE the picker: offering a list and then refusing the pick
        # because the graph is still coming up is the worst of both.
        if not self.graph_view.is_ready():
            QMessageBox.warning(
                self,
                _("Graph Not Ready"),
                _("The graph view is not fully initialized yet. Please wait a moment and try again.")
            )
            return
        from .dialogs.chain_files_dialog import ask_open_chain

        fileName = ask_open_chain(self, self.graph_view)
        if not fileName:
            return
        try:
            self.graph_view.load_chain(fileName)
        except RuntimeError as e:
            QMessageBox.critical(self, _("Error"), f"Graph not ready: {str(e)}")
        except Exception as e:
            QMessageBox.critical(self, _("Error"), f"Failed to load chain: {str(e)}")

    def save_chain(self):
        """Save the current chain: the app's own picker, not the OS dialog."""
        from .dialogs.chain_files_dialog import ask_save_chain

        current = str(getattr(
            getattr(self.graph_view, 'config_manager', None),
            '_current_chain_file', '') or '')
        fileName = ask_save_chain(self, self.graph_view,
                                  current=os.path.basename(current)[:-5])
        if not fileName:
            return
        try:
            self.graph_view.save_chain(fileName)
            QMessageBox.information(self, _("Success"), _("Chain saved successfully!"))
        except Exception as e:
            QMessageBox.critical(self, _("Save Error"), f"Failed to save chain: {str(e)}")
    
    def start_recording(self, sequence_name, title=''):
        """Start recording a sequence using ElementRecorder with full capabilities"""
        logger.info(f"Starting recording process for sequence: {sequence_name}")
        
        # Minimize window BEFORE starting the thread (on main thread)
        logger.debug("Minimizing main window on main thread")
        self.showMinimized()
        
        # Use QTimer to delay thread start, allowing window to minimize properly
        def start_recording_delayed():
            # Shared state for the cosmetic recording overlay, read on the GUI
            # thread by its timer (the overlay is a QWidget - GUI thread only).
            #   rec_stop       - set when recording ends, so the overlay tears
            #                    itself down.  It must NOT rely on
            #                    _restore_window: that is scheduled via
            #                    QTimer.singleShot(0, lambda) from the worker
            #                    thread below, and PyQt creates that timer in the
            #                    event-loop-less worker thread, so it never fires.
            #   rec_mouse_down - set while a button is held, so the overlay hides
            #                    its marks and never bakes into the click
            #                    template the replayer matches on (the right-Ctrl
            #                    drag-crop box is the one exception: it IS the
            #                    template).
            rec_stop = threading.Event()
            rec_mouse_down = threading.Event()
            # The cursor arrow sits on the click point, so it must stay blank
            # while a button is held (the click template is cropped on release).
            _dot = getattr(self, '_agent_dot', None)
            if _dot is not None:
                _dot.set_suppress_event(rec_mouse_down)

            element_provider = None
            overlay = None
            try:
                from .widgets.recording_overlay import RecordingOverlay
                overlay = RecordingOverlay(rec_stop, rec_mouse_down,
                                           title=title)
                overlay.start()
                # Hit-test at the exact click/drag point (not the last hovered
                # element) so a drag's FROM row is captured correctly.  It MUST
                # go through the overlay: the recorder calls this from pynput's
                # low-level mouse-hook thread, where a direct UIA/COM call is
                # illegal (RPC_E_CANTCALLOUT_ININPUTSYNCCALL) and hard-killed the
                # app mid-recording.  The overlay answers on its own UIA-owning
                # worker thread (see RecordingOverlay.element_descriptor).
                element_provider = overlay.element_descriptor
            except Exception as overlay_err:
                logger.warning(f"Recording overlay unavailable: {overlay_err}")
                overlay = None
            self._recording_overlay = overlay

            def record_thread():
                thread_logger = logging.getLogger(f"{__name__}.record_thread")
                thread_logger.info(f"Recording thread started for sequence: {sequence_name}")
                
                try:
                    target_dir = getattr(self.graph_view, 'sequences_folder', os.path.join(os.getcwd(), 'sequences'))
                    thread_logger.debug(f"Creating sequences directory: {target_dir}")
                    os.makedirs(target_dir, exist_ok=True)
                    original_cwd = os.getcwd()
                    os.chdir(target_dir)
                    
                    # Test pynput import first
                    thread_logger.info("Testing pynput import before ElementRecorder initialization")
                    try:
                        from pynput import mouse, keyboard
                        thread_logger.info("pynput imported successfully")
                    except Exception as e:
                        thread_logger.error(f"Failed to import pynput: {str(e)}")
                        thread_logger.error(f"pynput import traceback: {traceback.format_exc()}")
                        raise
                    
                    # Initialize ElementRecorder with sequence name
                    thread_logger.info(f"Initializing ElementRecorder with sequence name: {sequence_name}")
                    screenshots_dir = os.path.join(target_dir, 'screenshots')
                    recorder = ElementRecorder(
                        sequence_name,
                        screenshots_dir=screenshots_dir,
                        # Size each click's replay template to the element it was
                        # on (UIA bbox from the overlay), not a 35px patch.
                        element_rect_provider=(overlay.element_rect if overlay is not None else None),
                        # Store the element's UIA identity on the action too, so
                        # replay re-finds it directly instead of template matching.
                        element_provider=element_provider,
                        # Mirror each saved action to the pointer-side bubble.
                        action_callback=(overlay.record_action if overlay is not None else None),
                    )
                    thread_logger.info("ElementRecorder initialized successfully")

                    # The overlay previews each click's template-crop region
                    # (dashed box) and captions it while the right-Ctrl
                    # visual-match marker is held; the marker state lives in
                    # the recorder.
                    if overlay is not None:
                        try:
                            overlay.set_visual_provider(recorder.visual_marker_active)
                        except Exception:
                            pass
                        try:
                            # The live hand-drawn visual-search box (right Ctrl
                            # + drag), drawn while the button is held.
                            overlay.set_crop_provider(recorder.visual_crop_rect)
                        except Exception:
                            pass
                    
                    print(f"\n🟢 Recording '{sequence_name}'. Try all actions now!")
                    print("🖱 Drag >10px to trigger drag, else click")
                    print("🡅 Scroll actions are grouped for accurate replay")
                    print("⌨ Any key combo works (Ctrl+Alt+Shift+X, Win+R, F-keys...)")
                    print("⏹ ESC to save and exit")
                    
                    # Set up event listeners with proper callbacks
                    thread_logger.debug("Setting up event listener callbacks")
                    def on_click(x, y, button, pressed):
                        try:
                            if pressed:
                                rec_mouse_down.set()
                                recorder.on_mouse_press(x, y, button, pressed)
                            else:
                                # The template crop is captured inside
                                # on_mouse_release; clear the flag only AFTER it,
                                # so the overlay stays hidden across the whole
                                # press -> capture window.
                                recorder.on_mouse_release(x, y, button)
                                rec_mouse_down.clear()
                        except Exception as e:
                            thread_logger.error(f"Error in on_click callback: {str(e)}")
                    
                    def on_scroll(x, y, dx, dy):
                        try:
                            recorder.record_scroll(x, y, dx, dy)
                        except Exception as e:
                            thread_logger.error(f"Error in on_scroll callback: {str(e)}")

                    def on_move(x, y):
                        try:
                            recorder.on_mouse_move(x, y)
                        except Exception as e:
                            thread_logger.error(f"Error in on_move callback: {str(e)}")
                    
                    def on_press(key):
                        try:
                            if key == keyboard.Key.esc:
                                thread_logger.info("ESC key pressed, saving sequence")
                                recorder.save_sequence()
                                count = recorder.sequence_manager.get_action_count()
                                if overlay is not None:
                                    suffix = "action" if count == 1 else "actions"
                                    overlay.finish(f"Recording finished - {count} {suffix} saved")
                                else:
                                    rec_stop.set()
                                return False  # Stop listener
                            recorder.handle_keypress(key)
                        except Exception as e:
                            thread_logger.error(f"Error in on_press callback: {str(e)}")
                    
                    def on_release(key):
                        try:
                            recorder.handle_keyrelease(key)
                        except Exception as e:
                            thread_logger.error(f"Error in on_release callback: {str(e)}")
                    
                    # Start listeners
                    thread_logger.debug("Creating mouse and keyboard listeners")
                    # A right-Ctrl visual-search box TELLS the recorder what to
                    # search for, so its press must never reach the app under
                    # the cursor (that is what turns the box into a real file
                    # drag / canvas stroke).  Same for an Insert-marked repeating
                    # set: the mark only teaches replay what the set looks like,
                    # so marking a row must not open / select it.  The shield
                    # swallows both at the hook and hands them to on_click by
                    # hand - suppressing aborts pynput's own dispatch, so the
                    # recording still sees them.
                    shield = LeftClickShield(recorder.mark_active, on_click)
                    try:
                        mouse_listener = mouse.Listener(
                            on_move=on_move, on_click=on_click, on_scroll=on_scroll,
                            **shield.listener_options())
                        shield.bind(mouse_listener)
                        keyboard_listener = keyboard.Listener(on_press=on_press, on_release=on_release)
                        thread_logger.info("Listeners created successfully")
                    except Exception as e:
                        thread_logger.error(f"Failed to create listeners: {str(e)}")
                        thread_logger.error(f"Listener creation traceback: {traceback.format_exc()}")
                        raise
                    
                    thread_logger.info("Starting mouse and keyboard listeners")
                    try:
                        mouse_listener.start()
                        keyboard_listener.start()
                        thread_logger.info("Listeners started, waiting for ESC key")
                        keyboard_listener.join()  # Will block until ESC
                        mouse_listener.stop()
                        thread_logger.info("Listeners stopped successfully")
                        
                        try:
                            # Clear JSON cache to ensure new recording is picked up
                            from player.json_cache import clear_cache
                            clear_cache()
                            logger.info("Cleared JSON cache after recording")
                        except Exception as cache_err:
                            logger.warning(f"Failed to clear cache after recording: {cache_err}")

                        # Refresh sequences list in toolbar on the main thread
                        try:
                            QTimer.singleShot(0, lambda: self.graph_view.refresh_sequences_toolbar())
                            QTimer.singleShot(300, lambda: self.graph_view.refresh_sequences_toolbar())
                        except Exception as refresh_err:
                            thread_logger.error(f"Failed to request sequences refresh: {refresh_err}")
                    except Exception as e:
                        thread_logger.error(f"Error during listener operation: {str(e)}")
                        thread_logger.error(f"Listener operation traceback: {traceback.format_exc()}")
                        raise
                    
                    print(f"\n✅ Recording '{sequence_name}' saved successfully!")
                    thread_logger.info(f"Recording completed successfully for sequence: {sequence_name}")
                    
                    # Restore window using Qt's thread-safe mechanism.  NOT a
                    # QTimer.singleShot: this runs on the recorder's
                    # event-loop-less worker thread, where the timer would never
                    # fire (see recording_overlay.py).  The queued signal lands
                    # on the GUI thread, which restores the window and lets the
                    # canvas insert this recording where it was asked for.
                    thread_logger.debug("Requesting window restoration on main thread")
                    self._recordingFinished.emit(sequence_name)
                except Exception as e:
                    thread_logger.error(f"Failed to initialize recording: {str(e)}")
                    thread_logger.error(f"Recording initialization traceback: {traceback.format_exc()}")
                    # Show error dialog and restore window using Qt's thread-safe mechanism
                    QTimer.singleShot(0, lambda: self._handle_recording_error(str(e)))
                    raise
                finally:
                    if not getattr(overlay, "finishing", False):
                        rec_stop.set()  # overlay teardown on every exit path
                    try:
                        os.chdir(original_cwd)
                    except Exception:
                        pass
            
            # Start recording in a separate thread
            logger.debug("Creating recording thread")
            try:
                recording_thread = threading.Thread(target=record_thread, daemon=True)
                recording_thread.start()
                logger.info("Recording thread started successfully")
            except Exception as e:
                logger.error(f"Failed to start recording thread: {str(e)}")
                logger.error(f"Thread creation traceback: {traceback.format_exc()}")
        
        # Use QTimer to start recording after window minimizes
        QTimer.singleShot(500, start_recording_delayed)  # 500ms delay
    
    def test_conditional_node(self, node):
        """Test a conditional node by evaluating it and showing the result"""
        logger.info(f"Testing conditional node: {node.name()}")
        
        try:
            # Extract configuration
            conditional_data = {
                "condition_type": node.get_property('condition_type') or 'presence',
                "image_path": node.get_property('image_path') or '',
                "threshold": float(node.get_property('threshold') or 0.8),
                "wait_time": float(node.get_property('wait_time') or 5),
                "max_loops": int(node.get_property('max_loops') or 10),
                "ocr_text": node.get_property('ocr_text') or '',
                "region": node.get_property('region') or '',
                "timeout": float(node.get_property('timeout') or 5.0),
                "max_attempts": int(node.get_property('max_attempts') or 3),
                "delay_between_attempts": float(node.get_property('delay_between_attempts') or 1.0),
                "case_sensitive": node.get_property('case_sensitive') or 'true',
                "node_id": node.id
            }

            # Web-mode conditionals route on the shared browser, so the web_*
            # properties must travel with the node (see node_executor).
            for _k, _v in (node.properties().get('custom') or {}).items():
                if _k.startswith('web_') and _v not in (None, ''):
                    conditional_data[_k] = _v
            
            # Minimize window to allow seeing the screen
            self.showMinimized()
            QApplication.processEvents()
            time.sleep(0.5)  # Wait for minimize animation
            
            # Evaluate
            from player.multi_sequence.conditional_fallback_handler import ConditionalFallbackHandler
            handler = ConditionalFallbackHandler()
            
            # Use chain configuration global override to support testing inside sandbox if applicable
            sandbox_agent_url = None
            try:
                chain_config = self.graph_view.get_chain_config()
                if chain_config and chain_config.get("sequences"):
                    for seq in chain_config.get("sequences", []):
                        app_ctx = seq.get("app_context")
                        if isinstance(app_ctx, dict) and app_ctx.get("sandboxed"):
                            # The node testing uses the global URL so we must set it
                            from player.computer_vision import set_sandbox_agent_url
                            
                            # Determine the correct URL based on context or running session
                            url = app_ctx.get("sandbox_agent_url") or app_ctx.get("rdp_agent_url")
                            if url:
                                set_sandbox_agent_url(url)
                                break
                            
                            # Fallback check if agent is running and we have URL file
                            import os
                            import json
                            agent_info_path = "C:\\TempShared\\agent_info.json"
                            if os.path.exists(agent_info_path):
                                try:
                                    with open(agent_info_path, "r", encoding="utf-8") as f:
                                        info = json.load(f) or {}
                                    port = info.get("port")
                                    if port:
                                        url = f"http://127.0.0.1:{int(port)}"
                                        set_sandbox_agent_url(url)
                                        break
                                except Exception:
                                    pass
            except Exception:
                pass
                
            try:
                result = handler.evaluate_conditional_from_node(conditional_data)
            finally:
                # Always restore window even if evaluation fails
                self._restore_window()
                QApplication.processEvents()
                time.sleep(0.2)
            
            # Show result
            msg = "TRUE" if result else "FALSE"
            QMessageBox.information(self, _("Condition Result"), _("Evaluation Result: {msg}").format(msg=msg))
            
        except Exception as e:
            logger.error(f"Error testing conditional node: {e}", exc_info=True)
            self._restore_window()
            QMessageBox.critical(self, _("Error"), _("Failed to test condition: {error}").format(error=str(e)))

    def _restore_window(self):
        """Restore the UI that was visible before chain execution.

        Respects one-UI-at-a-time: restores overlay, dot, or main window
        depending on what was visible before the chain ran.
        """
        # The run is over: the cursor goes back to its arrow (hidden if idle).
        self._manual_run_live = False
        # Tear down the recording overlay first (created in start_recording).
        ov = getattr(self, '_recording_overlay', None)
        if ov is not None:
            try:
                ov.stop()
            except Exception:
                pass
            self._recording_overlay = None
        # And the execution overlay (created in execute_chain_config).
        ex = getattr(self, '_execution_overlay', None)
        if ex is not None:
            try:
                ex.stop()
            except Exception:
                pass
            self._execution_overlay = None
        _ex_stop = getattr(self, '_exec_stop', None)
        if _ex_stop is not None:
            try:
                _ex_stop.set()
            except Exception:
                pass
            self._exec_stop = None
        if self._notch_was_visible:
            # Compact agent mode was on screen (kept up through the run): keep the
            # notch on top instead of restoring the builder.  The cursor arrow
            # stays too - the visibility poll keeps it while agent UI is up.
            self._notch_was_visible = False
            notch = getattr(self, '_agent_notch', None)
            if notch is not None:
                if not notch.isVisible():
                    notch.reposition()
                    notch.show()
                notch.raise_()
            self._poll_agent_dot()
            return

        if self._overlay_was_visible:
            # Agent overlay was active — restore overlay, keep main window minimized
            self._overlay_was_visible = False
            overlay = getattr(self, '_agent_overlay', None)
            if overlay and not overlay.isVisible():
                overlay._position_top_right()
                overlay.show()
                overlay.raise_()
                try:
                    overlay._input_field.setFocus()
                    QTimer.singleShot(50, overlay._input_field.setFocus)
                except Exception:
                    pass
            self._poll_agent_dot()
            return

        if self._dot_was_visible:
            # Legacy collapsed-dot state: the arrow is owned by the poll.
            self._dot_was_visible = False
            self._poll_agent_dot()
            return

        # Main graph mode — restore the main window, but only if something
        # actually took it down (recording, notch mode).  A playback that only
        # used the screen-access guard must not make the window jump in front.
        if not self.isVisible() or self.isMinimized():
            self.showNormal()
            self.raise_()
            self.activateWindow()

            # Force re-application of stylesheet to fix a known Qt-on-Windows bug
            # where minimized windows restored via showNormal() lose their
            # QApplication-level dark theme and render in the default boxy style.
            app = QApplication.instance()
            if app:
                ss = app.styleSheet()
                app.setStyleSheet("")
                app.setStyleSheet(ss)
        self._poll_agent_dot()
        self.update()
    
    def _on_recording_finished(self, sequence_name=''):
        """GUI thread: a recording just ended (ESC).

        Bring the app back, then let the canvas insert the recorded sequence
        node — a recording that was never asked to land on the canvas (toolbar
        Record) has no pending spot there and inserts nothing.
        """
        try:
            self._restore_window()
        except Exception as e:
            logger.error(f"Restoring the window after recording failed: {e}")
        try:
            self.graph_view.finish_recorded_sequence(sequence_name)
        except Exception as e:
            logger.error(f"Inserting the recorded sequence failed: {e}")

    def _handle_recording_error(self, error_msg):
        """Handle recording error and restore window (thread-safe)"""
        try:
            # Nothing was recorded, so a 'place it on the canvas' request from
            # the radial Record card must not fire on the NEXT recording.
            self.graph_view.cancel_pending_sequence_insert()
        except Exception:
            pass
        self._restore_window()
        QMessageBox.critical(self, _("Recording Error"), _("Recording failed: {error}").format(error=error_msg))

    def _show_chain_output_popup(self, label, content, mode='text', asset=None):
        """Show an Output node's result and wait for the user to close it.

        Manual playback pauses here (the chain thread blocks on this modal),
        matching the Input-node prompt.  The body follows the node's
        render_mode: text/audio as plain text, markdown rendered, html in a live
        web view, image as a pixmap.
        """
        body = str(content or '')
        if not body.strip() and not asset:
            return
        from .dialogs.base_dialog import ModernDialog
        from PyQt5.QtWidgets import (
            QGroupBox, QHBoxLayout, QLabel, QPushButton, QSizeGrip, QTextEdit,
            QVBoxLayout,
        )
        # No Qt parent: playback minimizes the main window and the chain's
        # browser sits in front, so the popup must be top-most and modal.
        dlg = ModernDialog(None, title=label or _("Chain Output"),
                           show_help_button=False)
        dlg.setWindowFlags(dlg.windowFlags() | Qt.WindowStaysOnTopHint)
        dlg.setModal(True)
        # A result is a reader: open large, and let the user fill the screen.
        # Keep that size — the default fit-to-content would shrink it back to
        # the text's sizeHint before the first paint.
        dlg._auto_fit = False
        screen = QApplication.primaryScreen()
        avail = screen.availableGeometry() if screen is not None else None
        if avail is not None:
            dlg.resize(min(avail.width(), max(900, int(avail.width() * 0.85))),
                       min(avail.height(), max(640, int(avail.height() * 0.85))))
        else:
            dlg.resize(1100, 760)
        dlg.setMinimumSize(480, 360)
        saved_geo = {'geo': None}
        max_btn = QPushButton()
        max_btn.setIcon(_tabler_qicon("MAXIMIZE", 16))
        max_btn.setIconSize(QSize(16, 16))
        max_btn.setFixedSize(30, 30)
        max_btn.setCursor(Qt.PointingHandCursor)
        max_btn.setAutoDefault(False)
        max_btn.setFocusPolicy(Qt.NoFocus)
        max_btn.setToolTip(_("Maximize"))
        max_btn.setStyleSheet(dlg.close_btn.styleSheet())

        def _toggle_max():
            if saved_geo['geo'] is None:
                saved_geo['geo'] = dlg.geometry()
                target = QApplication.screenAt(dlg.geometry().center()) or screen
                dlg.setGeometry(target.availableGeometry() if target else dlg.geometry())
                max_btn.setIcon(_tabler_qicon("MINIMIZE", 16))
                max_btn.setToolTip(_("Restore"))
            else:
                dlg.setGeometry(saved_geo['geo'])
                saved_geo['geo'] = None
                max_btn.setIcon(_tabler_qicon("MAXIMIZE", 16))
                max_btn.setToolTip(_("Maximize"))

        max_btn.clicked.connect(_toggle_max)
        title_layout = dlg.title_bar.layout()
        if title_layout is not None:
            title_layout.insertWidget(title_layout.count() - 1, max_btn, 0, Qt.AlignVCenter)
        card = QGroupBox(label or _("Chain Output"))
        layout = QVBoxLayout(card)
        layout.setContentsMargins(0, 0, 0, 0)

        if mode == 'html':
            layout.addWidget(self._output_html_view(body, card))
        elif mode == 'markdown':
            from .widgets.rich_render import md_to_html
            browser = self._output_text_view(card)
            browser.setHtml(md_to_html(body))
            layout.addWidget(browser)
        elif mode == 'image':
            pix = self._output_pixmap(asset)
            if not pix.isNull():
                layout.addWidget(_ScaledImageLabel(pix, card))
            else:
                browser = self._output_text_view(card)
                browser.setPlainText(body or _("(image unavailable)"))
                layout.addWidget(browser)
        else:
            # text and audio: the speech already played via tts_service.
            editor = QTextEdit(card)
            editor.setReadOnly(True)
            editor.setPlainText(body)
            layout.addWidget(editor)

        # Stretch 1: the body owns every spare pixel, so a maximized popup
        # shows the result instead of a strip of text with dead space below.
        dlg.content_layout.addWidget(card, 1)
        btn_layout = QHBoxLayout()
        close_btn = QPushButton(_("Close"))
        close_btn.setProperty("class", "primary")
        close_btn.clicked.connect(dlg.accept)
        btn_layout.addStretch()
        btn_layout.addWidget(close_btn)
        btn_layout.addWidget(QSizeGrip(dlg.container), 0, Qt.AlignBottom | Qt.AlignRight)
        dlg.content_layout.addLayout(btn_layout)
        dlg.raise_()
        dlg.activateWindow()
        dlg.exec_()

    def _output_text_view(self, parent):
        """Read-only rich-text view used for markdown / static HTML."""
        from PyQt5.QtWidgets import QTextBrowser
        browser = QTextBrowser(parent)
        browser.setOpenExternalLinks(True)
        return browser

    def _output_html_view(self, html_text, parent):
        """Live web view for an HTML artifact; rich text when QtWebEngine fails."""
        try:
            from PyQt5.QtCore import QUrl
            from PyQt5.QtWebEngineWidgets import QWebEngineView
            from .widgets.artifacts import save_artifact
            view = QWebEngineView(parent)
            view.load(QUrl.fromLocalFile(save_artifact(html_text)))
            return view
        except Exception:
            logger.warning('[OUTPUT] HTML popup: static render', exc_info=True)
            from .widgets.rich_render import sanitize_html
            browser = self._output_text_view(parent)
            browser.setHtml(sanitize_html(html_text))
            return browser

    def _output_pixmap(self, asset):
        """QPixmap from an image data URI or a file path (null when unusable)."""
        try:
            if isinstance(asset, str) and asset.startswith('data:image/'):
                _, _, b64 = asset.partition(',')
                pix = QPixmap()
                pix.loadFromData(base64.b64decode(b64))
                return pix
            if isinstance(asset, str) and os.path.isfile(asset):
                return QPixmap(asset)
        except Exception:
            logger.warning('[OUTPUT] popup image load failed', exc_info=True)
        return QPixmap()
    
    def _highlight_failed_node(self, node_id, node_type):
        """
        Highlight a failed node with a thick red border and bring GUI to front.
        Thread-safe: must be called from the main thread (via QTimer.singleShot).
        """
        logger.info(f"Highlighting failed node: {node_id} (type: {node_type})")
        self._restore_window()
        
        try:
            # Find the GUI node by its NodeGraphQt ID
            node = self.graph_view.graph_manager.get_node_by_id(node_id)
            if node:
                # Apply thick red border to visually indicate failure
                node.set_border_color(255, 0, 0)
                node.set_selected(True)
                # Attempt to set border width (NodeGraphQt doesn't expose this directly,
                # but we try common patterns)
                try:
                    node_view = getattr(node, 'view', None)
                    if node_view and hasattr(node_view, 'set_border_width'):
                        node_view.set_border_width(4)
                except Exception:
                    pass
                logger.info(f"Failed node highlighted: {node_id} ({node.name()})")
            else:
                logger.warning(f"Failed node {node_id} not found in GUI graph - may be in a sub-chain")
        except Exception as e:
            logger.error(f"Error highlighting failed node {node_id}: {e}")

    def _handle_playback_error(self, error_msg):
        """Handle playback error and restore window (thread-safe)"""
        self._restore_window()
        QMessageBox.critical(self, _("Playback Error"), _("Failed to run chain: {error}").format(error=error_msg))

    def open_scheduler_manager(self):
        """Open the Scheduler Manager dialog"""
        try:
            dialog = SchedulerManagerDialog(self, self.scheduler_service)
            dialog.exec_()
        except Exception as e:
            logger.error(f"Failed to open SchedulerManagerDialog: {e}")
            QMessageBox.critical(self, _("Scheduler Error"), _("Failed to open scheduler: {error}").format(error=e))
    
    def open_ai_settings(self):
        """Open the AI Settings dialog"""
        try:
            dialog = AISettingsDialog(self)
            dialog.exec_()
        except Exception as e:
            logger.error(f"Failed to open AISettingsDialog: {e}")
            QMessageBox.critical(self, _("AI Settings Error"), _("Failed to open AI settings: {error}").format(error=e))

    def open_user_guide(self):
        try:
            dialog = UserGuideDialog(self, topic="general", title=_("LoOper User Guide"))
            dialog.exec_()
        except Exception as e:
            logger.error(f"Failed to open UserGuideDialog: {e}")
            QMessageBox.critical(self, _("Documentation Error"), _("Failed to open user guide: {error}").format(error=e))

    def _resume_app_state(self, app_state):
        """Put back the chain / panel / canvas view the last session ended on."""
        try:
            restored = app_state.restore(self)
        except Exception:
            logger.warning(
                'the previous session could not be resumed - starting with an '
                'empty canvas', exc_info=True)
            return
        if restored:
            logger.info('Resumed the previous session: %s', restored)

    def closeEvent(self, event):
        """Ensure background services stop on app close"""
        try:
            from . import app_state
            app_state.save(self)
        except Exception:
            logger.error('could not save the app state', exc_info=True)
        try:
            if hasattr(self, 'scheduler_service') and self.scheduler_service:
                self.scheduler_service.stop()
        except Exception as e:
            logger.error(f"Error stopping SchedulerService: {e}")
        try:
            if hasattr(self, '_hotkey_listener') and self._hotkey_listener:
                self._hotkey_listener.stop()
        except Exception:
            pass
        super().closeEvent(event)
