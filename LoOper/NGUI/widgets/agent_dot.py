"""Cursor arrow indicator drawn on top of the mouse pointer.

A frameless, always-on-top, CLICK-THROUGH overlay that paints the Arrow brand
pointer on the cursor.  It is shown while the app is recording, replaying a
chain, or showing an agent surface (overlay / notch), so the user can always
see where the app is working.

The hardware cursor always composites above every window, so nothing can be
drawn "on top" of it while it is shown: the system cursors are replaced with a
transparent one while the arrow is up, and restored whenever it hides, at
exit, and once at start-up (so a previous crash cannot leave a cursorless
user).

While the APP is driving the pointer (a replay / web run, the executing state),
the arrow turns its TIP into the direction of travel, so it reads like a real
pointer riding the motion instead of a sticker glued in one orientation - the
same rule the in-page web cursor follows
(``player/web/inject/exec_overlay.js``, which only exists during a run).

While the USER drives the pointer (idle, recording, agent mode) the head rests
in its drawn orientation: a pointer that keeps turning under the user's own
hand reads as broken, not as alive.

The overlay is transparent for input: it sits exactly under the OS cursor and
must never swallow a click (recording and replay drive real mouse input).
Because it lives at the click point it also blanks itself for every screen read
(``bus.hide_overlay_for_capture``) and while a mouse button is held during
recording, so it can never bake into a recorded click template or a replay
match.

ponytail: a single small polygon repainted at ~60 fps; stop repainting
(self._busy) if this ever shows as CPU.
"""

import atexit
import logging
import math
import time

from PyQt5.QtCore import QPointF, Qt, QThread, QTimer, pyqtSignal
from PyQt5.QtGui import (QBrush, QColor, QLinearGradient, QPainter, QPen,
                         QPolygonF, QCursor)
from PyQt5.QtWidgets import QApplication, QWidget

from ..constants import ACCENT_COLOR
from . import topmost

logger = logging.getLogger(__name__)

# The arrow is ROTATED about its tip, so the window has to hold the head in
# ANY orientation: the farthest point is 23.3 px from the tip, plus the halo's
# half-width - hence a square box with the tip in its centre.
ARROW_RADIUS = 27
ARROW_W = ARROW_RADIUS * 2
ARROW_H = ARROW_RADIUS * 2
ARROW_TIP = (float(ARROW_RADIUS), float(ARROW_RADIUS))  # hotspot, centred
POLL_INTERVAL = 16       # ms (~60 fps tracking)
_CAPTURE_HIDE_S = 0.3    # stay blank this long after a screen read

# The head, as drawn, points UP-LEFT; every other orientation is a travel
# heading applied as a rotation about the tip (identical maths to the in-page
# web cursor, so a desktop and a web run show the same cursor).
HEADING_BASE = -math.pi * 3 / 4   # orientation of the drawn polygon
HEADING_EASE = 0.30               # per poll: follows the motion, never snaps
HEADING_DECAY = 0.65              # velocity memory: one poll is not the travel
HEADING_MAX_STEP = math.radians(12)   # hard cap on ONE frame's turn
HEADING_MIN_PX = 0.6              # below this a poll is noise, not movement

# Execution-state colours
DOT_EXECUTE_COLOR = "#ef4444"   # red while a chain is running
DOT_IDLE_COLOR = ACCENT_COLOR    # teal otherwise

# Pointer HEAD only, tip at the origin, symmetric about the 45-degree axis so
# it points up-left like a real cursor.  The 3rd point pulls the back edge in
# for a swept, modern silhouette.
_ARROW = [(0.0, 0.0), (21.0, 10.0), (12.0, 12.0), (10.0, 21.0)]
_ARROW_SCALE = 1.0

# Tip -> the pointed end of the body.  The agent ball rides out there, so it is
# how far the ball's edge sits from the pointer when it trails the arrow.
ARROW_TAIL = math.hypot(_ARROW[1][0], _ARROW[1][1])


def _local_points():
    """Arrowhead polygon in LOCAL space: tip at the origin, head up-left."""
    return [QPointF(x * _ARROW_SCALE, y * _ARROW_SCALE) for (x, y) in _ARROW]


def _arrow_points():
    """Arrowhead polygon with its tip at ARROW_TIP (unrotated, widget space)."""
    tipx, tipy = ARROW_TIP
    return [QPointF(x.x() + tipx, x.y() + tipy) for x in _local_points()]


def paint_arrow(painter, cx, cy, heading, color, scale=1.0) -> None:
    """Paint the brand pointer: tip at (cx, cy), turned into *heading*.

    A plain function rather than a method because the start-up splash
    (``LoOper/app_entry.py``) draws the SAME pointer: both surfaces must show the real
    arrow, not a look-alike.  The halo goes down first, then the hue-shifted
    tip gradient falling off to the base hue.  *scale* is the splash's alone
    (a cursor is finger-sized, the writing arrow is not).
    """
    base = QColor(color)
    painter.save()
    # Pivot on the TIP and swing the head into its heading: the walked
    # position (the hotspot) never drifts as the body turns around it.
    painter.translate(cx, cy)
    painter.rotate(math.degrees(heading - HEADING_BASE))
    if scale != 1.0:
        painter.scale(scale, scale)
    poly = QPolygonF(_local_points())

    # Soft halo in the same hue (no hard border) so it reads on any screen.
    # Its width is held in DEVICE pixels: a scaled-up splash arrow must not
    # carry a scaled-up halo (2x turned the pointer into a pale blob).
    halo = QColor(base)
    halo.setAlpha(70)
    pen = QPen(halo)
    pen.setWidthF(6.0 / scale)
    pen.setJoinStyle(Qt.RoundJoin)
    painter.setPen(pen)
    painter.setBrush(Qt.NoBrush)
    painter.drawPolygon(poly)

    hue, sat, val, _ = base.getHsv()
    tip = QColor.fromHsv((hue + 25) % 360, min(255, sat + 15),
                         min(255, val + 35))
    grad = QLinearGradient(poly.at(0), poly.at(2))
    grad.setColorAt(0.0, tip)
    grad.setColorAt(1.0, base)
    painter.setPen(Qt.NoPen)
    painter.setBrush(QBrush(grad))
    painter.drawPolygon(poly)
    painter.restore()


# ── OS pointer blanking (platform gate: Win32 cursors, X11 XFixes) ───
# The hardware cursor is always composited above every window, so the arrow can
# only read as "on top" by hiding the real pointer while it is up.
_cursors_hidden = False
_startup_reset_done = False

# Calibration knob: set False to keep the real cursor visible (the arrow then
# reads as a colored highlight around it instead of replacing it).
_HIDE_OS_CURSOR = True


def _set_pointer_visible(visible: bool) -> None:
    """Hide/show the OS pointer through the platform gate."""
    try:  # LoOper/ on sys.path: the app and the test suite both run that way
        from platform_gate import set_pointer_visible
    except ImportError:  # imported as LoOper.*
        from LoOper.platform_gate import set_pointer_visible
    try:
        set_pointer_visible(visible)
    except Exception:
        logger.exception("Could not %s the OS pointer",
                         "show" if visible else "hide")


def _blank_system_cursors():
    """Replace every system cursor with a transparent one (hide the pointer)."""
    global _cursors_hidden
    if _cursors_hidden:
        return
    _cursors_hidden = True
    _set_pointer_visible(False)


def _restore_system_cursors():
    """Reload the user's real cursors from the active scheme."""
    global _cursors_hidden
    if not _cursors_hidden:
        return
    _cursors_hidden = False
    _set_pointer_visible(True)


def _force_restore_system_cursors():
    """Unconditionally show the pointer (also clears a stale blank)."""
    _set_pointer_visible(True)


def _reset_system_cursors_once():
    """Clear a blank left behind by a previous crash (start-up safety net)."""
    global _startup_reset_done
    if _startup_reset_done:
        return
    _startup_reset_done = True
    _force_restore_system_cursors()


atexit.register(_force_restore_system_cursors)


class AgentDot(QWidget):
    """Click-through cursor arrow, shown while the app is busy or in agent mode."""

    clicked = pyqtSignal()          # kept for API compat (window is click-through)

    _hideRequested = pyqtSignal()   # capture-hide request from the replay thread

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("agentDot")

        # Frameless, always-on-top, no taskbar entry, and CLICK-THROUGH: the
        # arrow rides the OS cursor, so it must never steal a click.
        self.setWindowFlags(
            Qt.FramelessWindowHint
            | Qt.WindowStaysOnTopHint
            | Qt.Tool
            | Qt.WindowTransparentForInput
            | Qt.WindowDoesNotAcceptFocus
        )
        self.setAttribute(Qt.WA_TranslucentBackground)
        self.setAttribute(Qt.WA_ShowWithoutActivating, True)

        self.setFixedSize(ARROW_W, ARROW_H)

        # Cursor-tracking timer — polls the pointer position.
        self._timer = QTimer(self)
        self._timer.setInterval(POLL_INTERVAL)
        self._timer.timeout.connect(self._follow_mouse)

        # WindowStaysOnTopHint only puts us IN the topmost band; a popup, a
        # modal or another app's topmost window can still land above the arrow.
        # This takes the top slot back while the arrow is up - at the highest
        # rank, so the arrow always ends above the agent bar it drags.
        self._top_timer = topmost.keep_on_top(self, rank=topmost.CURSOR_RANK)

        # ponytail: simple bool flag for execute vs idle appearance
        self._execute_mode = False
        # The SELECTED agent's colour for the idle arrow: selecting another
        # coworker/workspace re-themes the pointer with it (red still wins).
        self._idle_color = QColor(DOT_IDLE_COLOR)
        # Where the head currently points, and where the pointer was last seen:
        # the poll diffs those two to turn the arrow into its own motion.
        self._heading = HEADING_BASE
        self._last_pos = None
        # Smoothed travel vector: the direction the pointer HAS been going.
        self._vel = (0.0, 0.0)
        # While set, the arrow stays blank (a recording button is held).
        self._suppress_event = None
        # Blank until this timestamp (a screen read is in flight).
        self._blank_until = 0.0

        # The player calls hide_for_capture() from the replay thread; route it
        # to the GUI thread and block until the blank has landed, so a screen
        # read can never contain the arrow.
        self._hideRequested.connect(self._hide_now, Qt.BlockingQueuedConnection)

        # Clear a blank cursor a previous crash may have left behind.
        _reset_system_cursors_once()

    # ── Lifecycle ────────────────────────────────────────────────────

    def showEvent(self, event):
        super().showEvent(event)
        # Fresh run, fresh heading: no turning across a hidden gap, when the
        # pointer may well have been moved somewhere else entirely.
        self._heading = HEADING_BASE
        self._last_pos = None
        self._vel = (0.0, 0.0)
        self._follow_mouse()
        self._timer.start()
        topmost.reassert(self)
        self._top_timer.start()

    def hideEvent(self, event):
        self._timer.stop()
        self._top_timer.stop()
        self._last_pos = None
        _restore_system_cursors()
        super().hideEvent(event)

    # ── Mouse following ──────────────────────────────────────────────

    def _follow_mouse(self):
        """Track the cursor and turn the head into the direction of travel."""
        try:
            cursor = QCursor.pos()
            pos = self._sane_point(cursor.x(), cursor.y())
            if pos is not None:
                if self._last_pos is not None:
                    self._turn(pos[0] - self._last_pos[0],
                               pos[1] - self._last_pos[1])
                self._last_pos = pos
                self.move(pos[0] - int(ARROW_TIP[0]),
                          pos[1] - int(ARROW_TIP[1]))
                self.update()
        except Exception:
            pass
        self._apply_os_cursor()

    @staticmethod
    def _sane_point(x, y):
        """A point this arrow may be moved to, or None for an implausible one.

        A hidden or half-removed desktop can report a junk cursor position
        (measured: x = -944964162).  Moving a top-level window there makes
        Windows clamp it to 32767, the window then cannot paint (null backing
        device) and the log fills with setGeometry / QPainter errors - while the
        arrow itself is invisible.  So an implausible reading is ignored and a
        real edge case is clamped to the virtual desktop.
        """
        try:
            x, y = int(x), int(y)
        except (TypeError, ValueError, OverflowError):
            return None
        if not (-32768 <= x <= 32767 and -32768 <= y <= 32767):
            return None
        try:
            area = QApplication.desktop().virtualGeometry()
            if area.isValid() and not area.isNull():
                x = min(max(x, area.left()), area.right())
                y = min(max(y, area.top()), area.bottom())
        except Exception:
            pass
        return x, y

    def _turn(self, dx, dy) -> None:
        """Turn the head into the direction the pointer is really travelling.

        One 16 ms sample is not that direction: a path arrives as waypoints whose
        curvature changes fastest at the joins, the pointer slows into every
        action and reverses for the next one - so a raw delta swung the head in a
        single frame (the sudden turns in playback; recording looked fine because
        a real hand streams one smooth velocity).

        So the head follows a decaying average of the velocity - where the
        pointer has been going - and may not turn more than HEADING_MAX_STEP on
        any frame, which turns every kink into an arc.
        """
        if not self._execute_mode:
            self._settle_heading()
            return
        if math.hypot(dx, dy) < HEADING_MIN_PX:
            return
        vx = self._vel[0] * HEADING_DECAY + dx
        vy = self._vel[1] * HEADING_DECAY + dy
        self._vel = (vx, vy)
        if math.hypot(vx, vy) < HEADING_MIN_PX:
            return
        target = math.atan2(vy, vx)
        delta = math.atan2(math.sin(target - self._heading),
                           math.cos(target - self._heading))
        self._heading += max(-HEADING_MAX_STEP,
                             min(HEADING_MAX_STEP, delta * HEADING_EASE))

    def _settle_heading(self):
        """User-driven pointer: ease the head back to the orientation as drawn.

        The heading is left wherever the last run pointed it, so a frozen
        mid-turn arrow would greet the user; this walks it home at the same
        per-frame cap instead of snapping.
        """
        self._vel = (0.0, 0.0)
        delta = math.atan2(math.sin(HEADING_BASE - self._heading),
                           math.cos(HEADING_BASE - self._heading))
        if abs(delta) < 1e-4:
            return
        self._heading += max(-HEADING_MAX_STEP,
                             min(HEADING_MAX_STEP, delta * HEADING_EASE))

    def _apply_os_cursor(self):
        """Hide the real pointer while the arrow is up, so the arrow IS it.

        Restored while a recording click is held: the arrow blanks for the
        template crop there, and the user still needs to see where they click.
        """
        evt = self._suppress_event
        if not _HIDE_OS_CURSOR:
            return
        if self.isVisible() and not (evt is not None and evt.is_set()):
            _blank_system_cursors()
        else:
            _restore_system_cursors()

    # ── Capture / recording suppression ──────────────────────────────

    def set_suppress_event(self, event):
        """Stay blank while *event* is set (a recording click is captured)."""
        self._suppress_event = event

    def hide_for_capture(self):
        """Replay thread: blank the arrow for a screen read, then return."""
        try:
            if QThread.currentThread() == self.thread():
                self._hide_now()
            else:
                self._hideRequested.emit()
        except Exception:
            logger.exception("AgentDot.hide_for_capture failed")

    def _hide_now(self):
        """GUI thread: blank the arrow and keep it blank briefly."""
        self._blank_until = time.time() + _CAPTURE_HIDE_S
        self.repaint()

    def _is_blank(self):
        """True while the arrow must not paint (held button / screen read)."""
        if time.time() < self._blank_until:
            return True
        evt = self._suppress_event
        return evt is not None and evt.is_set()

    # ── Painting ─────────────────────────────────────────────────────

    def paintEvent(self, event):
        if self._is_blank():
            return
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        paint_arrow(painter, ARROW_TIP[0], ARROW_TIP[1], self._heading,
                    self._base_color())
        painter.end()

    def _base_color(self) -> QColor:
        """What the head is painted with: state red, else the agent's colour."""
        return QColor(DOT_EXECUTE_COLOR if self._execute_mode
                      else self._idle_color)

    def heading(self):
        """The head's direction of travel (screen radians), or None if it is
        not up - the compact agent ball orbits on this."""
        return self._heading if self.isVisible() else None

    def set_accent(self, color):
        """Theme the idle arrow with the selected agent's own colour."""
        accent = QColor(color)
        if accent.isValid() and accent != self._idle_color:
            self._idle_color = accent
            self.update()

    def set_execute_mode(self, executing: bool):
        """Switch between idle (teal) and executing (red) appearance.

        This also arms the heading: the head only turns into the travel while
        the APP drives the pointer.  Leaving the state drops the travel memory
        so the next run starts from the resting orientation, not the old one.
        """
        if self._execute_mode != executing:
            self._execute_mode = executing
            if not executing:
                self._vel = (0.0, 0.0)
            self.update()


if __name__ == "__main__":
    # Self-check: the tip must sit on the cursor hotspot, and the arrow must be
    # blank exactly while armed (held button / in-flight screen read).
    import os
    import threading

    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PyQt5.QtWidgets import QApplication

    _app = QApplication([])
    _dot = AgentDot()

    _pts = _arrow_points()
    assert _pts[0].x() == ARROW_TIP[0] and _pts[0].y() == ARROW_TIP[1], \
        "arrow tip must sit at the hotspot"

    _dot._blank_until = time.time() + 1
    assert _dot._is_blank(), "an in-flight screen read must blank the arrow"
    _dot._blank_until = 0.0

    _ev = threading.Event()
    _dot.set_suppress_event(_ev)
    assert not _dot._is_blank()
    _ev.set()
    assert _dot._is_blank(), "a held recording button must blank the arrow"
    _ev.clear()
    assert not _dot._is_blank()
    print("AgentDot self-check OK")
