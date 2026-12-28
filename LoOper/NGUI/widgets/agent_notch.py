"""Summonable agent bar: a compact input that rides the mouse pointer.

The agent hotkey turns the builder into agent mode and drops this bar BESIDE
THE POINTER, on whichever screen the pointer is on - it does not belong to the
app window, so the agent can be summoned anywhere on the desktop.  It follows
the pointer (the same ride-the-pointer treatment as the execution overlay's
status bubble) and freezes while the pointer is over it, so it can be clicked
and typed in.

One window, two shapes:
  * bar    - text OR voice input (the mic/keyboard button switches modes).
  * bubble - only the workspace/chain's procedural avatar.  Sending a query
             (typed or spoken) or pressing Escape compacts the bar into it;
             the hotkey toggles the two.  Clicking it opens the full chat
             panel, which is where the builder is restored from.

The bar carries a soft "fog" (a drop shadow) in the avatar's own colour, not
a hard border, matching the float treatment of the graph's floating bars and
the dialogs - red while a run is live.
"""

import logging
import math
import threading

from PyQt5.QtCore import QElapsedTimer, QRect, Qt, QThread, QTimer, pyqtSignal
from PyQt5.QtGui import QColor, QCursor, QPainter, QPixmap
from PyQt5.QtWidgets import (QApplication, QFrame, QGraphicsDropShadowEffect,
                             QHBoxLayout, QLabel, QLineEdit, QVBoxLayout, QWidget)

from ..constants import ACCENT_COLOR, DANGER_COLOR, TEXT_COLOR, TEXT_MUTED
from ..i18n import _
from ..icons import tabler_qicon
from . import topmost, ui_motion
from .agent_dot import ARROW_TAIL
from .chain_avatar import chain_avatar_color, chain_avatar_qicon, frame_at
from .hover_button import HoverGlowButton

logger = logging.getLogger(__name__)

NOTCH_WIDTH = 480             # wider than a pill: it holds an input + buttons
NOTCH_HEIGHT = 40
NOTCH_GLOW = 6                # transparent room around the bar for the fog
BUBBLE_PX = 32                # compact body: the avatar alone, no ring
BUBBLE_AVATAR_PX = 32         # the avatar IS the bubble, not a chip on a disc
BUBBLE_ALPHA = 0.62           # compact: the pattern floats, half see-through
AVATAR_FRAME_MS = 33          # ~30 fps: the noise is rendered live, not stepped
SHAPE_MS = 200                # soft morph between the input bar and the bubble
BAR_TINT = 450                # how far the accent is darkened into the fill
BAR_ALPHA = 200               # fill opacity (semi-transparent, like the fog)
FOG_BLUR = 12                 # soft cyan fog around the bar
FOG_ALPHA = 90
BUTTON_PX = 32                # bigger action / mode buttons
ICON_PX = 18
AVATAR_PX = 26                # system-chain avatar in the left slot
_CAPTURE_HIDE_S = 0.3         # stay off-screen for a screen read (like the overlay)
# Hanging off the pointer: the bar sits BELOW the custom cursor arrow, centred
# on it, because the arrow's body (drawn down-right of the hotspot) owns the
# space to the right.  _TAIL clears that body; near a screen edge the bar flips
# above the pointer, and it is always clamped inside the screen UNDER THE
# POINTER - so it behaves the same on a monitor left of / above the primary.
_TAIL = 30
_EDGE = 8
_FOLLOW_MS = 25               # pointer poll: ~40 fps of riding along


def bar_fill(accent) -> QColor:
    """The bar's own fill: the accent's hue, darkened to near-black.

    Tinting the fill (not just the drop shadow) is what makes the bar read as
    THAT agent's - the fog alone is too soft to carry the identity on screen.
    """
    c = QColor(accent).darker(BAR_TINT)
    c.setAlpha(BAR_ALPHA)
    return c


def _faded(pixmap, opacity) -> QPixmap:
    """*pixmap* repainted at *opacity* - the compact bubble's translucency."""
    out = QPixmap(pixmap.size())
    out.fill(Qt.transparent)
    painter = QPainter(out)
    painter.setOpacity(float(opacity))
    painter.drawPixmap(0, 0, pixmap)
    painter.end()
    return out


def anchor_pos(win_size, cursor, area):
    """Window top-left for a ``win_size`` bar hanging off ``cursor``.

    Below the pointer and centred on it - under the cursor arrow's own body -
    and above it when that side has no room; then clamped inside ``area``, so
    the bar is always fully on screen and never hides under the pointer.
    """
    w, h = win_size
    cx, cy = cursor
    ax, ay = area.x(), area.y()
    aw, ah = area.width(), area.height()
    x = cx - w // 2
    y = cy + _TAIL
    if y + h > ay + ah - _EDGE:
        y = cy - h - _TAIL
    x = max(ax + _EDGE, min(x, ax + aw - w - _EDGE))
    y = max(ay + _EDGE, min(y, ay + ah - h - _EDGE))
    return int(x), int(y)


def orbit_pos(win_size, cursor, area, heading):
    """Window top-left for the compact ball riding the cursor arrow's TAIL.

    *heading* is the arrow's own direction of travel (screen radians, the value
    AgentDot turns the head by): the ball sits OPPOSITE it, at the end of the
    arrow, so it swings around the pointer as the arrow turns - the ball trails
    the cursor the way a pointer drags it.  Clamped inside *area* like the bar.
    """
    w, h = win_size
    cx, cy = cursor
    reach = ARROW_TAIL + max(w, h) / 2.0 + 2.0
    x = int(round(cx - reach * math.cos(heading) - w / 2.0))
    y = int(round(cy - reach * math.sin(heading) - h / 2.0))
    ax, ay = area.x(), area.y()
    aw, ah = area.width(), area.height()
    x = max(ax + _EDGE, min(x, ax + aw - w - _EDGE))
    y = max(ay + _EDGE, min(y, ay + ah - h - _EDGE))
    return int(x), int(y)


_PLACEHOLDER_TEXT = "Ask the agent…  (Enter to send)"
_PLACEHOLDER_VOICE = "Hold the mic to talk"


class AgentNotch(QWidget):
    """Semi-transparent top-center agent bar: quick text/voice input + launcher."""

    clicked = pyqtSignal()          # bar (not the input) clicked
    submitted = pyqtSignal(str)     # text query ready to send
    voice_submitted = pyqtSignal(str)  # transcribed speech ready to send
    _hideRequested = pyqtSignal()   # capture-hide request from the replay thread

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("agentNotchRoot")

        # Frameless, always-on-top, no taskbar entry.  Shown WITHOUT taking the
        # foreground (the app the user came from keeps it); only a deliberate
        # summon takes the keyboard (see _take_focus).
        self.setWindowFlags(
            Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint | Qt.Tool
        )
        self.setAttribute(Qt.WA_TranslucentBackground)
        self.setAttribute(Qt.WA_ShowWithoutActivating, True)

        # The bar RIDES THE POINTER: placement happens on every tick of this
        # poll instead of once, pinned to a screen edge (see _follow_cursor).
        self._follow_timer = QTimer(self)
        self._follow_timer.setInterval(_FOLLOW_MS)
        self._follow_timer.timeout.connect(self._follow_cursor)

        # WindowStaysOnTopHint only puts the bar IN the topmost band: our own
        # dialogs, another app's popup or a folder can still land above it.
        self._top_timer = topmost.keep_on_top(self)

        # The avatar is ALWAYS alive: the noise is generated live on a wall
        # clock, so the texture flows continuously instead of stepping through
        # a handful of pre-rendered frames.
        self._t = 0.0                # seconds of noise animation
        self._clock = QElapsedTimer()
        self._clock.start()
        self._avatar_timer = QTimer(self)
        self._avatar_timer.setInterval(AVATAR_FRAME_MS)
        self._avatar_timer.timeout.connect(self._tick_avatar)

        self._execute_mode = False
        self._voice_mode = False
        self._compact = False        # bubble (avatar only) vs full input bar
        self._morphing = False       # a geometry morph owns the position
        self._want_visible = False   # the widget is meant to be on screen
        self._avatar_tint = None     # None: the avatar's own blue/cyan palette
        self._avatar_color = chain_avatar_color("agent")   # themed before a seed
        self._recording = False
        self._thread = None
        self._chunks = []
        self._capture_hidden = False
        # The player calls hide_for_capture() from the replay thread; route it to
        # the GUI thread and block until the window is really hidden, so a screen
        # read can never contain the notch (same contract as the execution
        # overlay).
        self._hideRequested.connect(self._hide_now, Qt.BlockingQueuedConnection)

        outer = QVBoxLayout(self)
        outer.setContentsMargins(NOTCH_GLOW, NOTCH_GLOW, NOTCH_GLOW, NOTCH_GLOW)

        self._bar = QFrame(self)
        self._bar.setObjectName("agentNotchBar")
        # No border: the bar reads as floating thanks to the fog below; the
        # fill is tinted by the agent's colour (see bar_fill).
        self._bar.setStyleSheet(self._bar_style())
        outer.addWidget(self._bar)

        # Soft cyan fog (the same treatment as the floating bars / dialogs).
        self._fog = QGraphicsDropShadowEffect(self._bar)
        self._fog.setBlurRadius(FOG_BLUR)
        self._fog.setOffset(0, 0)
        self._bar.setGraphicsEffect(self._fog)

        row = QHBoxLayout(self._bar)
        row.setContentsMargins(14, 0, 8, 0)
        row.setSpacing(6)

        self._avatar = QLabel(self._bar)
        self._avatar.setFixedSize(AVATAR_PX, AVATAR_PX)
        self._avatar.setAlignment(Qt.AlignCenter)
        # The app-wide stylesheet paints QWidget with DARK_GREY, which showed as
        # a dark mat behind the avatar; keep the label transparent so only the
        # glyph is drawn.
        self._avatar.setStyleSheet("background: transparent;")
        row.addWidget(self._avatar)
        # Left slot: the chain/workspace's procedural avatar, so it is clear
        # who the user is talking to (it replaced the plain status dot).
        self._chain_seed = ""        # until a chain/workspace is selected
        self._heading_source = None  # the cursor arrow's heading (see the setter)

        self._input = QLineEdit(self._bar)
        self._input.setPlaceholderText(_(_PLACEHOLDER_TEXT))
        self._input.setStyleSheet(
            f"QLineEdit {{"
            f"  background: transparent; border: none;"
            f"  color: {TEXT_COLOR}; font-size: 12px;"
            f"  selection-background-color: {ACCENT_COLOR};"
            f"}}"
            f"QLineEdit::placeholder {{ color: {TEXT_MUTED}; }}"
        )
        self._input.returnPressed.connect(self._on_return)
        row.addWidget(self._input, 1)

        # Primary action: send the typed query, or (voice mode) hold to talk.
        self._action_btn = HoverGlowButton(
            "SEND", size=BUTTON_PX, icon=ICON_PX, parent=self._bar)
        self._action_btn.setToolTip(_("Send"))
        self._action_btn.clicked.connect(self._on_action_clicked)
        self._action_btn.pressed.connect(self._on_action_pressed)
        self._action_btn.released.connect(self._on_action_released)
        row.addWidget(self._action_btn)

        # Voice / text mode switch.
        self._mode_btn = HoverGlowButton(
            "MICROPHONE", size=BUTTON_PX, icon=ICON_PX, parent=self._bar)
        self._mode_btn.setCheckable(True)
        self._mode_btn.setToolTip(_("Switch to voice mode"))
        self._mode_btn.toggled.connect(self._on_mode_toggled)
        row.addWidget(self._mode_btn)

        self._apply_accent()
        self._apply_shape()

    # ── Appearance ────────────────────────────────────────────────────

    def _accent(self):
        """Red while a run is live, else the avatar's own identity colour."""
        return QColor(DANGER_COLOR if self._execute_mode else self._avatar_color)

    def _apply_accent(self):
        accent = self._accent()
        # Idle: the face keeps the avatar's own dark-blue/cyan noise palette.
        # Executing: the state red re-maps it, so a run is obvious at a glance.
        self._avatar_tint = DANGER_COLOR if self._execute_mode else None
        self._render_avatar()
        fog = QColor(accent)
        fog.setAlpha(FOG_ALPHA)
        self._fog.setColor(fog)
        # The fill carries the same colour: a themed bar, not just a themed halo.
        self._bar.setStyleSheet(self._bar_style())

    def _bar_style(self) -> str:
        """QSS per shape: a tinted fill for the bar, bare pattern for the bubble."""
        accent = self._accent()
        if self._compact:
            # The avatar is the surface: no disc behind it and no ring around
            # it, only the pattern itself (see BUBBLE_ALPHA).
            return ("QFrame#agentNotchBar {"
                    "  background: transparent;"
                    "  border: none;"
                    "}")
        bg = bar_fill(accent)
        return (f"QFrame#agentNotchBar {{"
                f"  background-color: rgba({bg.red()},{bg.green()},"
                f"{bg.blue()},{bg.alpha()});"
                f"  border: none;"
                f"  border-radius: {NOTCH_HEIGHT // 2}px;"
                f"}}")

    def _render_avatar(self):
        """Paint the current moment in the current shape and palette."""
        px = BUBBLE_AVATAR_PX if self._compact else AVATAR_PX
        self._avatar.setFixedSize(px, px)
        icon = chain_avatar_qicon(self._chain_seed or "agent", px,
                                  self._avatar_tint, frame_at(self._t))
        if icon.isNull():
            self._avatar.clear()
            return
        pixmap = icon.pixmap(px, px)
        if self._compact:
            # Faded here, not through a graphics effect: the bar already owns
            # one (its fog), and nested effects are not reliable.
            pixmap = _faded(pixmap, BUBBLE_ALPHA)
        self._avatar.setPixmap(pixmap)

    def _tick_avatar(self):
        """Advance the noise clock by the REAL elapsed time.

        Wall clock, not a tick count: a late timer makes the texture move a
        little further, never a visible jump.
        """
        dt = self._clock.restart() / 1000.0
        self._t += max(0.0, min(dt, 0.25))
        self._render_avatar()

    def set_chain_avatar(self, chain_seed):
        """Show the chain/workspace's procedural avatar and theme the bar by it.

        Takes the chain id; the avatar pattern, its hue AND the bar's fog all
        derive from it, so every agent is distinguishable at a glance and the
        surface carries its identity colour.  Empty falls back to a generic
        agent seed; red still overrides while a run is live.
        """
        self._chain_seed = chain_seed or ""
        self._avatar_color = chain_avatar_color(self._chain_seed or "agent")
        self._apply_accent()

    def set_execute(self, executing: bool):
        """Avatar-coloured fog/face while idle, red while executing (or voice)."""
        if self._execute_mode != bool(executing):
            self._execute_mode = bool(executing)
            self._apply_accent()

    # ── Positioning: the bar rides the pointer ────────────────────────

    def _screen_area(self):
        """Available geometry of the screen the pointer is on, or None."""
        screen = (QApplication.screenAt(QCursor.pos())
                  or QApplication.primaryScreen())
        return screen.availableGeometry() if screen is not None else None

    def set_heading_source(self, source):
        """Where the cursor arrow's heading comes from; None = it is not up.

        The compact ball trails the arrow's tail, so it needs the arrow's own
        direction of travel.  Without a source (or while the arrow is hidden)
        the bar simply hangs below the pointer.
        """
        self._heading_source = source

    def _heading(self):
        """The arrow's heading now, or None when there is no arrow."""
        if self._heading_source is None:
            return None
        try:
            return self._heading_source()
        except Exception:
            return None

    def _target_pos(self, win_size):
        """Where this window belongs right now, or None for no screen."""
        area = self._screen_area()
        if area is None:
            return None
        pos = QCursor.pos()
        point = (pos.x(), pos.y())
        heading = self._heading()
        if self._compact and heading is not None:
            return orbit_pos(win_size, point, area, heading)
        return anchor_pos(win_size, point, area)

    def reposition(self):
        """Place the bar beside the pointer, on whichever screen it is on."""
        try:
            target = self._target_pos((self.width(), self.height()))
            if target is None:
                return
            self.move(*target)
        except Exception:
            logger.exception("AgentNotch.reposition failed")

    def _follow_cursor(self):
        """Ride the pointer, except while the user is reaching for the bar.

        Freezing while the pointer is over the bar (or the input owns the
        keyboard) is what makes it clickable at all: a bar that kept its _GAP
        distance would glide away from every click.
        """
        if self._capture_hidden or self._morphing:
            return
        if self.geometry().contains(QCursor.pos()) or self._input.hasFocus():
            return
        self.reposition()

    def showEvent(self, event):
        super().showEvent(event)
        self._clock.restart()        # no giant first step after a hide
        self._follow_timer.start()
        self._avatar_timer.start()
        topmost.reassert(self)
        self._top_timer.start()

    def hideEvent(self, event):
        self._follow_timer.stop()
        self._avatar_timer.stop()
        self._top_timer.stop()
        super().hideEvent(event)

    # ── Shapes: the input bar ↔ the avatar bubble ─────────────────────

    def _apply_shape(self, animate=False):
        """Bar (input) or bubble (workspace avatar only) - one window.

        *animate* glides the window between the two bodies instead of snapping:
        the bar folds down onto the avatar, and unfolding fades the input row
        back in as it grows (a hard swap is what reads as a flicker).
        """
        compact = self._compact
        lay = self._bar.layout()
        lay.setContentsMargins(*(0, 0, 0, 0) if compact else (14, 0, 8, 0))
        lay.setAlignment(self._avatar, Qt.AlignCenter if compact
                         else Qt.AlignLeft | Qt.AlignVCenter)
        body_w = BUBBLE_PX if compact else NOTCH_WIDTH
        body_h = BUBBLE_PX if compact else NOTCH_HEIGHT
        self._render_avatar()          # the shape owns the avatar's size
        self._bar.setStyleSheet(self._bar_style())
        self.setToolTip(
            _("Agent — click to open the chat") if compact
            else _("Agent — type a request, or click to open the panel"))

        morph = animate and self.isVisible() and ui_motion.motion_enabled()
        start = QRect(self.geometry())
        for widget in (self._input, self._action_btn, self._mode_btn):
            widget.setVisible(not compact)
            if morph and not compact:
                ui_motion.fade_in(widget, duration=SHAPE_MS)
        self.setFixedSize(body_w + 2 * NOTCH_GLOW, body_h + 2 * NOTCH_GLOW)
        if not morph:
            self.reposition()
            return
        # Morph toward where the NEW size belongs beside the pointer, so the
        # shape lands where riding already put it instead of jumping after.
        end = QRect(start.topLeft(), self.size())
        target = self._target_pos((end.width(), end.height()))
        if target is not None:
            end.moveTo(*target)
        self._morphing = True
        ui_motion.morph_from(self, start, end, duration=SHAPE_MS,
                             on_done=lambda: self._land(end.size()))

    def is_compact(self) -> bool:
        return self._compact

    def compact(self):
        """Fold into the avatar bubble: query sent, Escape, or hotkey."""
        if self._compact:
            return
        self._compact = True
        self._want_visible = True
        if not self.isVisible():
            # No window to morph (a screen read took it off): the bubble is
            # the shape it comes back in, so it never reads as a dead hotkey.
            self._apply_shape()
            self._reshow()
            return
        self._apply_shape(animate=True)
        if not self._morphing:
            self._release_keyboard()

    def _release_keyboard(self):
        """Hand the keyboard back to the app the user came from.

        The bubble is a launcher, not an input: a window that stays active
        would swallow the keys meant for the other app.
        """
        if not (self.isActiveWindow() or self._input.hasFocus()):
            return
        self._input.clearFocus()
        self.hide()
        QTimer.singleShot(0, self._reshow)

    def expand(self):
        """Grow back into the full input bar (the hotkey's toggle)."""
        if not self._compact:
            return
        self._compact = False
        self._want_visible = True
        if self.isVisible():
            self._apply_shape(animate=True)
        else:
            self._apply_shape()
            self.show()
        self.raise_()
        topmost.reassert(self)      # the arrow stays above the bar it drags
        self._take_focus()

    def toggle_compact(self):
        """Hotkey while in agent mode: bar ↔ bubble."""
        self.expand() if self._compact else self.compact()

    def _reshow(self):
        """Show again WITHOUT taking the keyboard (it was just released)."""
        if not self._want_visible or self._capture_hidden:
            return
        self.reposition()
        self.show()
        self.raise_()

    def _take_focus(self):
        """Take the keyboard: a summon is a deliberate call to type."""
        try:
            self.activateWindow()
            self._input.setFocus()
        except Exception:
            logger.debug("AgentNotch: could not take focus", exc_info=True)

    # ── Summon / retreat (morph only — state stays with the caller) ────

    def _pill_rect(self, rect):
        """The collapsed form of the bar: a short pill on the same centre x.

        The layout's own minimum wins if the pill is asked for narrower, so the
        morph never clips the avatar/buttons it starts from - and it never asks
        for a pill WIDER than the shape it starts from (the bubble).
        """
        pill_w = min(rect.width(), max(140, rect.width() // 4))
        return QRect(rect.center().x() - pill_w // 2, rect.y(),
                     pill_w, rect.height())

    def summon(self):
        """Arrive beside the pointer as the full bar (the hotkey's first press).

        Show first, animate second: the bar must exist as soon as it is
        summoned, the motion only dresses the arrival.
        """
        self._compact = False
        self._want_visible = True
        self._apply_shape()
        rect = self.geometry()
        self.show()
        self.raise_()
        self._take_focus()
        if not ui_motion.motion_enabled():
            return
        self._morphing = True
        ui_motion.morph_from(
            self, self._pill_rect(rect), rect,
            on_done=lambda: self._land(rect.size()))

    def _land(self, size):
        self._morphing = False
        ui_motion.restore_fixed_size(self, size)
        if self._compact:
            self._release_keyboard()

    def retreat(self, then=None):
        """Fold back into a pill, then hide.

        The capture path never comes here (hide_for_capture/_hide_now stay
        instant); this is only for dismissing the bar or the panel taking over.
        """
        rect = self.geometry()
        self._want_visible = False

        def _done():
            self._morphing = False
            ui_motion.restore_fixed_size(self, rect.size())
            self.hide()
            if then:
                then()

        if (not self.isVisible() or self._capture_hidden
                or not ui_motion.motion_enabled()):
            _done()
            return
        self._morphing = True
        ui_motion.to_rect(self, self._pill_rect(rect),
                          duration=ui_motion.AWAY_MS, on_done=_done)

    # ── Capture hiding (the agent must never see the notch) ────────────

    def hide_for_capture(self):
        """Leave the screen for a screen read, then come straight back.

        The notch stays up while a chain runs, so it has to be taken out of
        every capture the agent takes (template matching / OCR would otherwise
        see the bar).  Called by the player from the replay thread; marshals to
        the GUI thread and blocks until hidden, like the execution overlay.
        """
        try:
            if QThread.currentThread() == self.thread():
                self._hide_now()
            else:
                self._hideRequested.emit()
        except Exception:
            logger.exception("AgentNotch.hide_for_capture failed")

    def _hide_now(self):
        """GUI thread: hide for the read, restore a beat later."""
        if not self.isVisible():
            return
        self._capture_hidden = True
        self.hide()
        QTimer.singleShot(int(_CAPTURE_HIDE_S * 1000),
                          self._restore_after_capture)

    def _restore_after_capture(self):
        """GUI thread: put the notch back once the read is done.

        ponytail: a plain show()/raise_(); if the user clicks the notch inside
        the 300 ms window the panel wins anyway (it hides the notch again).
        """
        if not self._capture_hidden:
            return
        self._capture_hidden = False
        self.reposition()
        self.show()
        self.raise_()

    # ── Interaction ───────────────────────────────────────────────────

    def _on_return(self):
        text = self._input.text().strip()
        if text:
            self._input.clear()
            self.submitted.emit(text)

    def _on_action_clicked(self):
        # In voice mode the press/release handlers do the work.
        if self._voice_mode:
            return
        self._on_return()

    def _on_action_pressed(self):
        if self._voice_mode:
            self._start_recording()

    def _on_action_released(self):
        if self._voice_mode:
            self._stop_recording()

    def _on_mode_toggled(self, checked):
        """Switch the bar between text and voice input."""
        self._voice_mode = bool(checked)
        if self._voice_mode:
            self._input.setEnabled(False)
            self._input.setPlaceholderText(_(_PLACEHOLDER_VOICE))
            self._action_btn.set_icon_name("MICROPHONE")
            self._action_btn.setToolTip(_("Hold to talk"))
            self._mode_btn.set_icon_name("KEYBOARD")
            self._mode_btn.setToolTip(_("Switch to text mode"))
        else:
            self._stop_recording()
            self._input.setEnabled(True)
            self._input.setPlaceholderText(_(_PLACEHOLDER_TEXT))
            self._action_btn.set_icon_name("SEND")
            self._action_btn.setToolTip(_("Send"))
            self._mode_btn.set_icon_name("MICROPHONE")
            self._mode_btn.setToolTip(_("Switch to voice mode"))

    def mouseReleaseEvent(self, event):
        # Plain clicks on the bar (the input/buttons swallow their own) open the
        # panel; on the bubble every click is one.
        if event.button() == Qt.LeftButton and self.rect().contains(event.pos()):
            self.clicked.emit()

    def keyPressEvent(self, event):
        # Escape dismisses the expanded bar into its bubble (the pointer keeps
        # following).  QLineEdit ignores Escape, so it arrives here.
        if event.key() == Qt.Key_Escape:
            self.compact()
            event.accept()
            return
        super().keyPressEvent(event)

    # ── Voice capture (push-to-talk) ──────────────────────────────────

    def _start_recording(self):
        if self._recording:
            return
        try:
            import pyaudio  # noqa: F401
        except ImportError:
            logger.warning("AgentNotch: voice unavailable — pyaudio not installed")
            return
        self._recording = True
        self._chunks = []
        self.set_execute(True)   # red dot/fog = recording
        self._thread = threading.Thread(target=self._record_worker, daemon=True)
        self._thread.start()

    def _record_worker(self):
        """Capture 16 kHz mono PCM16 chunks while recording is active."""
        stream = None
        pya = None
        try:
            import pyaudio
            pya = pyaudio.PyAudio()
            stream = pya.open(format=pyaudio.paInt16, channels=1, rate=16000,
                              input=True, frames_per_buffer=4096)
            while self._recording:
                try:
                    data = stream.read(4096, exception_on_overflow=False)
                except Exception:
                    break
                if data:
                    self._chunks.append(data)
        except Exception:
            logger.exception("AgentNotch: mic recording failed")
        finally:
            if stream is not None:
                try:
                    stream.stop_stream()
                    stream.close()
                except Exception:
                    pass
            if pya is not None:
                try:
                    pya.terminate()
                except Exception:
                    pass

    def _stop_recording(self):
        if not self._recording:
            return
        self._recording = False
        self.set_execute(False)
        if self._thread is not None:
            self._thread.join(timeout=3)
            self._thread = None
        chunks = self._chunks
        self._chunks = []
        # ~100 ms of audio = an accidental tap; ignore.
        if not chunks or sum(len(c) for c in chunks) < 3200:
            return
        pcm = b"".join(chunks)
        threading.Thread(target=self._transcribe, args=(pcm,), daemon=True).start()

    def _transcribe(self, pcm):
        """Transcribe off the UI thread, then emit the text (queued to the UI)."""
        text = ""
        try:
            from player.stt_engine import get_stt_engine
            result = get_stt_engine().transcribe(pcm, 16000)
            if not result.get("error"):
                text = (result.get("text") or "").strip()
        except Exception:
            logger.exception("AgentNotch: transcription failed")
        if text:
            self.voice_submitted.emit(text)
