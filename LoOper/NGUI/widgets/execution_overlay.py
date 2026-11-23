"""Desktop EXECUTION overlay: the orange twin of the recording overlay.

While a chain replays (native pyautogui path), a frameless, click-through,
always-on-top window draws:

* an orange box + name over the UI Automation element at the point the replay
  is moving to - the element it is about to act on;
* a fading orange trail of the cursor's recent waypoints plus a ring pulsed at
  every click, so the path and the action points are visible even when the
  physical pointer is not;
* ONE status bubble riding BESIDE THE POINTER, spelling out the current STEP
  (moving, searching, typing, ...) - one summary line, never a raw log record,
  never a stack of rows, so it does not park in a corner over the work the
  replay is driving.  Between actions the SAME row says "thinking ..." with
  its dots ticking.  It is drawn in the overlay's own orange palette, so it
  reads as part of the marks (boxes, trail, cursor), not as a foreign window.

Unlike ``RecordingOverlay`` this window is kept OUT OF every screen read: the
player calls ``bus.hide_overlay_for_capture()`` before it captures the screen
for template matching / OCR, which marshals to the GUI thread and blocks until
the window is hidden.  Windows' own ``WDA_EXCLUDEFROMCAPTURE`` is deliberately
NOT used - on a translucent (layered) window that affinity conflicts with Qt's
layered rendering and the overlay stops drawing.  The window is also shown only
while the feed has something to draw, so a chain that never drives the desktop
(a web-only chain) puts nothing on screen at all - a full-screen always-on-top
window there made the browser flicker.

The element hit-test reuses the recording overlay's UIA helper; the cursor
trail/action come from ``player.execution_overlay_bus``, which the replay
(worker thread) feeds.  Coordinates: UIA/pyautogui report PHYSICAL pixels, the
app runs high-DPI scaling so widgets are LOGICAL - marks are scaled by 1/dpr.

ponytail: a full-window QPainter repaint at 30 fps; Qt paints a handful of
lines cheaply, so stop repainting (self._busy) once the trail has aged out if
this ever shows as CPU.
"""
from __future__ import annotations

import logging
import collections
import re
import threading
import time

from PyQt5.QtCore import QRect, Qt, QThread, QTimer, pyqtSignal
from PyQt5.QtGui import QColor, QCursor, QFont, QFontMetrics, QPainter, QPen
from PyQt5.QtWidgets import QApplication, QFrame, QLabel, QVBoxLayout, QWidget

try:
    from player.execution_overlay_bus import bus as _bus
except Exception:  # keep the GUI importable if the player package is absent
    _bus = None

from .log_bubbles import LEVEL_COLORS
from .recording_overlay import element_at  # reuse the UIA hit-test

logger = logging.getLogger(__name__)

_MARGIN = 12
_DRAW_MS = 33          # 30 fps is plenty for a fading trail
_HIT_IDLE_S = 0.03
_TRAIL_TTL = 5.0       # seconds a trail segment / box / click stays drawable
_ORANGE = (255, 140, 0)
_HIDE_AFTER_READ_S = 0.3   # stay off-screen this long after a screen read
# The bubble RIDES BESIDE THE POINTER instead of sitting in a corner, so the
# log follows whatever the replay is driving.  Coordinates here are logical
# pixels (QCursor + widget geometry), no dpr scaling.
_GAP = 20              # space kept between the pointer and the bubble
_EDGE = 8              # and between the bubble and the screen edge
_FOLLOW = 0.35         # easing per tick: the bubble trails, never jumps

# The bubble belongs to the OVERLAY's palette, not the log panel's: orange
# BORDER (the boxes / trail orange) around a fill in the CURSOR's red, with
# lighter orange text - a dark grey panel read as a foreign window parked on
# top of the marks.  The fill is what makes it survive a white page: a thin
# orange outline alone washed out against light backgrounds, and the red is
# the same red the custom arrow shows during a run (agent_dot.DOT_EXECUTE_COLOR,
# pinned by the tests so the two cannot drift).
_CURSOR_RED = (239, 68, 68)
_BUBBLE_BG = "rgba(239,68,68,0.92)"
_BUBBLE_BORDER = "rgba(255,168,72,0.85)"
_BUBBLE_TEXT = "#ffd9ae"      # lighter orange: text of the same family

_BUBBLE_QSS = (
    f"background: {_BUBBLE_BG}; color: {_BUBBLE_TEXT};"
    f"border: 1px solid {_BUBBLE_BORDER}; border-radius: 6px;"
    "padding: 5px 10px; font: 12px monospace;"
)

# The row keeps the frame's palette (it applies to children too) but none of
# its box: the padding/border belong to the bubble, not to the line.
_ROW_QSS = "background: transparent; border: none; padding: 0;"

# The overlay's log rides INSIDE that one bubble: the records queue up and
# succeed each other on the single row, so a burst of log traffic never pushes
# the panel down the screen the replay is driving.
# Freshness beats completeness: a chatty chain logs far faster than one row can
# be read, so the queue is capped and anything old is dropped - the row shows
# what is happening NOW, never a replay of the last few seconds.
_LOG_TTL = 6.0         # seconds an entry keeps the overlay on screen
_LOG_CYCLE_S = 0.2     # how fast a queued line hands the row to the next one
_LOG_STALE_S = 0.45    # a line this far behind the newest record is history
_LOG_PENDING = 3       # a burst keeps only its last few lines
_LOG_FADE_S = 0.16     # per-line fade-in (time-based, like the trail fade)
_LOG_LINE_W = 520      # the row's fixed width; longer text is elided
_LOG_QUEUE_MAX = 40    # records pulled per tick (bounded read, not a backlog)

# Between actions a node only THINKS (an LLM, a code node, a web fetch): there
# is no step to report, so the SAME row says so - one word with its dots
# ticking.  A second bubble for this was exactly the clutter the overlay
# dropped, and the cursor arrow is never swapped out for a spinner.
_THINK_DOTS = (1, 2, 3, 2)   # . then .. then ... then .. then . again
_THINK_STEP_S = 0.25

# What the row SAYS.  The row is a status line, not a log viewer: a chain emits
# 100+ records a second ("Attempting match with: ...", "Waiting 0.35s after
# click before typing") and none of that tells the user anything at a glance.
# Each record is shortened to the STEP it represents - first matching rule wins
# - and a record that matches nothing is dropped outright, so the row only ever
# shows moving / searching / clicking / typing and their kind.  WARNINGs and
# errors that match no rule still pass (elided): silence about a failure would
# be worse than a long line.
_SUMMARY_RULES = (
    # flow: node, iteration, repeating set, wait
    (r"^EXECUTING NODE: (\S+) \(Type: (\w+)\)", "node {0} ({1})"),
    (r"^Node (\S+) completed", "done: {0}"),
    (r"^(?:starting )?(?:loop|iteration) (\d+)/(\d+)", "iteration {0}/{1}"),
    (r"^repeating (?:drag )?set: action \d+ -> row '([^']*)'", "row {0}"),
    (r"^waiting for ([\w-]+) condition", "waiting · {0}"),
    (r"^waiting for ([\d.]+) seconds", "waiting {0}s"),
    # search / evaluate
    (r"^attempting match with: (\w+)", "searching · {0}"),
    (r"^attempting to find button .* via screenshot", "searching · screenshot"),
    (r"^element found at .* using (\w+)", "found · {0}"),
    (r"^element-first match at", "found · element"),
    (r"^element not found for action", "not found · retrying"),
    (r"^visual match failed", "not found · giving up"),
    # typing
    (r"^typing text", "typing…"),
    (r"^typed text \((\d+) chars?\)", "typed {0} chars"),
    (r"^pasted text .*length=(\d+)", "pasted {0} chars"),
    # keys
    (r"^pressed special key: (\w+)", "key {0}"),
    (r"^performed (ctrl\+\w) operation", "key {0}"),
    # pointer, clicks, scroll, drag
    (r"^moving mouse to", "moving"),
    (r"^(?:agent )?moved to", "moving"),
    (r"^double-clicked \((\w+)\)", "double-click · {0}"),
    (r"^(?:agent |vnc )?(?:absolute |relative )?clicked \((\w+)\)", "click · {0}"),
    (r"^simulating scroll: total_delta=([-\d.]+)", "scroll {0}"),
    (r"^started drag at", "dragging"),
    (r"^ended drag at", "dropped"),
    (r"^performed (?:relative )?drag_drop", "drag & drop"),
    (r"^performed relative drag", "drag & drop"),
)
_SUMMARY_RULES = tuple((re.compile(p, re.IGNORECASE), f) for p, f in _SUMMARY_RULES)
_SUMMARY_SHORT = 96    # unmatched warnings are elided to this many characters
# Engine/framework chatter that passes as a WARNING and still means nothing to
# the user: node bookkeeping, tool-scan banners, FastAPI deprecation blocks.
# Matched BEFORE the rules, so it never reaches the row at any level.
_SUMMARY_NOISE = re.compile(
    r"^(?:\[(?:SKIP|CTX|MARK|MARK-SKIP|API)\]|=== |Task \d+:|@app\.|"
    r"Read more about it|on_event is deprecated|\[FastAPI docs|warnings\.warn\(|"
    r"from pkg_resources|\S*\.py:\d+: \w*Warning:)", re.IGNORECASE)


def _shorten(text: str) -> str:
    """First meaningful clause of a long line, elided to the row's budget."""
    for cut in (" — ", " - ", ": ", " (", ". "):
        head = text.split(cut, 1)[0]
        if 12 <= len(head) < len(text):     # the cut was really there
            text = head
            break
    return text[:_SUMMARY_SHORT] + ("…" if len(text) > _SUMMARY_SHORT else "")


def summarize_log(level: str, message: str):
    """One short step label for a log record, or None to keep it off the row."""
    text = " ".join(str(message).split())
    if not text or _SUMMARY_NOISE.match(text):
        return None
    for pattern, fmt in _SUMMARY_RULES:
        match = pattern.match(text)
        if match:
            return fmt.format(*match.groups())
    if level in ("WARNING", "ERROR", "CRITICAL"):
        return _shorten(text)
    return None


class _OverlayLogHandler(logging.Handler):
    """Thread-safe ring buffer of SUMMARISED records for the bubble's row.

    Purely a display sink: it never feeds the agent's context.  Generic chatter
    is dropped on the way in (``summarize_log``), so the buffer - and therefore
    the row - can never be kept alive by noise.

    The level is DEBUG only so the replay can hand over a DISPLAY-ONLY line
    through ``extra={"overlay": ...}`` (the text being typed): that text rides
    in an attribute, never in the message, so it does not reach the log file.
    """

    def __init__(self, capacity=400):
        super().__init__(level=logging.DEBUG)
        self._buf = collections.deque(maxlen=capacity)
        self._lock = threading.Lock()

    def filter(self, record):
        """INFO and up as before, DEBUG only when it carries a display line."""
        return (record.levelno >= logging.INFO
                or getattr(record, "overlay", None) is not None)

    def emit(self, record):
        try:
            summary = getattr(record, "overlay", None)
            if summary is None:
                summary = summarize_log(record.levelname, record.getMessage())
            if summary is None:
                return
            self._buf.append((time.time(), record.levelname,
                              record.name.split(".")[-1], summary))
        except Exception:
            pass

    def recent(self, n, now=None, ttl=None):
        now = time.time() if now is None else now
        with self._lock:
            items = list(self._buf)
        if ttl is not None:
            items = [it for it in items if now - it[0] <= ttl]
        return items[-n:]


class ExecutionOverlay(QWidget):
    """Orange element marker + cursor trail + action banner for replay."""

    # Emitted (and blocked on) from the replay thread so the hide lands before
    # the screen is captured - see hide_for_capture / _hide_now.
    _hideRequested = pyqtSignal()

    def __init__(self, stop_event: threading.Event, parent=None):
        super().__init__(parent)
        self._stop = stop_event
        self._kill = threading.Event()
        self._hit = None
        self._hit_lock = threading.Lock()
        self._snap = {"action": "", "target": None, "trail": [], "clicks": []}
        self._dpr = 1.0
        self._hidden_until = 0.0  # keep off-screen while the replay reads screens

        self.setWindowFlags(
            Qt.FramelessWindowHint
            | Qt.WindowStaysOnTopHint
            | Qt.Tool
            | Qt.WindowTransparentForInput
            | Qt.WindowDoesNotAcceptFocus
        )
        self.setAttribute(Qt.WA_ShowWithoutActivating)
        self.setAttribute(Qt.WA_TranslucentBackground)
        self._hideRequested.connect(self._hide_now, Qt.BlockingQueuedConnection)
        if _bus is not None:
            try:
                _bus.capture_hook = self.hide_for_capture
            except Exception:
                pass

        # ONE bubble, ONE row: the step the replay is on.  The row is REPLACED,
        # never appended to, and there is no second line above it - a stacked
        # bubble read as two competing statuses.
        self._bubble = QFrame(self)
        self._bubble.setStyleSheet(_BUBBLE_QSS)
        bubble_lay = QVBoxLayout(self._bubble)
        bubble_lay.setContentsMargins(0, 0, 0, 0)
        bubble_lay.setSpacing(0)

        self._log_line = QLabel(self._bubble)
        line_font = QFont("monospace")
        line_font.setPixelSize(11)
        self._log_line.setFont(line_font)
        # Elided against this budget, but NOT padded to it: the bubble hugs
        # whatever the step actually says.
        self._log_line.setMaximumWidth(_LOG_LINE_W)
        self._log_line.setStyleSheet(_ROW_QSS)
        self._log_line.hide()
        bubble_lay.addWidget(self._log_line)

        # Top-left log feed (user-only; see the palette note).
        self._log_handler = _OverlayLogHandler()
        # Ticker state: queued records hand the ONE row to each other.
        self._log_seen = 0.0      # newest record already queued
        self._log_queue = collections.deque(maxlen=_LOG_QUEUE_MAX)
        self._log_next_at = 0.0   # when the next queued line may take over
        self._log_shown_at = 0.0  # when the current line appeared (fade)
        self._log_line_ts = 0.0   # RECORD time of the line on the row (lag)
        self._log_alpha = -1.0    # last applied alpha (avoids style churn)
        self._log_level = "INFO"
        self._log_summary = ""    # the step the row currently spells out
        self._log_thinking = False   # the row currently says "thinking ."
        self._think_at = 0.0      # when that word took the row (dot phase)
        self._follow_logged = False   # one INFO breadcrumb on the first placement

        self._timer = QTimer(self)
        self._timer.setInterval(_DRAW_MS)
        self._timer.timeout.connect(self._tick)

        self._worker = threading.Thread(target=self._hit_loop, daemon=True)

    # ------------------------------------------------------------------ API

    def start(self) -> None:
        """Cover the virtual desktop and begin marking the replay."""
        try:
            self._dpr = float(QApplication.primaryScreen().devicePixelRatio()) or 1.0
        except Exception:
            self._dpr = 1.0
        self.setGeometry(self._virtual_geometry())
        # The first tick eases it beside the pointer; this is only the anchor.
        self._bubble.move(_MARGIN, _MARGIN)
        self._bubble.show()
        # Feed the bubble's log row from the app's root logger (INFO and up).
        try:
            logging.getLogger().addHandler(self._log_handler)
        except Exception:
            pass
        self._worker.start()
        self._timer.start()
        # The window is NOT shown here: it appears only while the feed has
        # something to draw (see _tick), so a chain that never drives the
        # desktop puts nothing on screen (that is what made the browser flicker
        # during web replay).

    def stop(self) -> None:
        """Hide and stop both the draw timer and the hit-test thread."""
        if _bus is not None and getattr(_bus, "capture_hook", None) == self.hide_for_capture:
            try:
                _bus.capture_hook = None
            except Exception:
                pass
        self._kill.set()
        try:
            logging.getLogger().removeHandler(self._log_handler)
        except Exception:
            pass
        self._timer.stop()
        self.hide()

    def hide_for_capture(self) -> None:
        """Replay thread: get off the screen for a screen read, then return."""
        try:
            if QThread.currentThread() == self.thread():
                self._hide_now()   # same thread (no event loop): hide directly
            else:
                self._hideRequested.emit()
        except Exception:
            pass

    def _hide_now(self) -> None:
        """GUI thread: hide for a screen read and stay off briefly after it."""
        self._hidden_until = time.time() + _HIDE_AFTER_READ_S
        if not self.isHidden():
            self.hide()

    # --------------------------------------------------------------- internal

    def _virtual_geometry(self) -> QRect:
        """Union of every screen, so marks follow across monitors."""
        geo = QRect()
        for screen in QApplication.screens():
            geo = geo.united(screen.geometry())
        if geo.isNull():
            primary = QApplication.primaryScreen()
            if primary is not None:
                return primary.geometry()
        return geo

    def _local(self, x, y):
        """Physical (UIA/pyautogui) point -> widget-local logical int point."""
        dpr = self._dpr or 1.0
        return (int(round(x / dpr - self.x())), int(round(y / dpr - self.y())))

    def _hit_loop(self) -> None:
        """Worker: UIA hit-test the point the replay is moving to.

        Driven by the feed, NOT by the live cursor.  Sampling the cursor every
        ~30 ms threw thousands of ElementFromPoint calls at the OS
        accessibility layer per run - which made the marks follow the USER's
        own mouse during playback and disturbed the app the replay was driving.
        One hit-test per published target is enough to box the element the
        replay is about to act on.
        """
        last_target_ts = 0.0
        while not (self._stop.is_set() or self._kill.is_set()):
            target = _bus.snapshot().get("target") if _bus is not None else None
            if target is not None and target[2] > last_target_ts:
                last_target_ts = target[2]
                # Compute the hit OUTSIDE the lock.  UIA can block - and over
                # our own full-desktop overlay window it can wait on THIS
                # process's UI thread - so holding _hit_lock across element_at()
                # would deadlock the GUI's paintEvent (which takes the same
                # lock).
                hit = element_at(int(target[0]), int(target[1]))
                if hit is not None:
                    hit["ts"] = target[2]
                with self._hit_lock:
                    self._hit = hit
            time.sleep(_HIT_IDLE_S)

    def _tick(self) -> None:
        """GUI timer: read the feed, refresh the banner, repaint."""
        if self._stop.is_set():
            self.stop()
            return
        self._snap = _bus.snapshot() if _bus is not None else self._snap
        now = time.time()
        self._pump_log(now)
        # The bubble IS the row: with nothing to say it is an empty orange box
        # riding the pointer, so it goes away with its line.
        self._bubble.setVisible(not self._log_line.isHidden())
        # Stay off-screen while the replay reads screens, and otherwise occupy
        # the screen ONLY while there is something to draw: a full-screen
        # always-on-top window on a web-only stretch is pure interference (it
        # made the browser flicker).  The content TTL hides it again.
        if now < self._hidden_until:
            if not self.isHidden():
                self.hide()
            return
        if self._has_content(now):
            appeared = self.isHidden()
            if appeared:
                self.show()
                self.raise_()
            # A reappearing bubble SNAPS to the pointer (it was off-screen for
            # a screen read): sliding in from its old spot read as "stuck".
            self._follow_cursor(snap=appeared)
            if appeared:
                # ...and its log row jumps to the newest record too: whatever
                # happened during the screen read is history now.
                self._pump_log(now, fresh_now=True)
            self.update()
        elif not self.isHidden():
            self.hide()

    def _bubble_pos(self, cursor, size, area):
        """Widget-local top-left for a ``size`` bubble riding beside ``cursor``.

        Below-right of the pointer by default; it flips to the left / above
        when that side has no room, then clamps inside ``area`` - so the bubble
        is always fully on screen and never hides under the pointer itself.
        """
        cx, cy = cursor
        width, height = size
        area_w, area_h = area
        x = cx + _GAP
        y = cy + _GAP
        if x + width > area_w - _EDGE:
            x = cx - width - _GAP
        if y + height > area_h - _EDGE:
            y = cy - height - _GAP
        x = max(_EDGE, min(x, area_w - width - _EDGE))
        y = max(_EDGE, min(y, area_h - height - _EDGE))
        return int(x), int(y)

    def _follow_cursor(self, snap: bool = False) -> None:
        """Ease the bubble to the pointer's side (``snap`` places it at once).

        ``mapFromGlobal`` is Qt's own global -> widget mapping, so a virtual
        desktop with negative origins (a monitor left of / above the primary)
        needs no arithmetic of our own.
        """
        cursor = self.mapFromGlobal(QCursor.pos())
        target = self._bubble_pos(
            (cursor.x(), cursor.y()),
            (self._bubble.width(), self._bubble.height()),
            (self.width(), self.height()))
        here = self._bubble.pos()
        if snap:
            x, y = target
        else:
            x = int(round(here.x() + (target[0] - here.x()) * _FOLLOW))
            y = int(round(here.y() + (target[1] - here.y()) * _FOLLOW))
        if (x, y) != (here.x(), here.y()):
            self._bubble.move(x, y)
        if snap and not self._follow_logged:
            # One breadcrumb in run.log (and in the bubble's own row) so a
            # placement that never happens is visible instead of a mystery.
            self._follow_logged = True
            logger.info("Overlay bubble rides the pointer, first placement at "
                        "(%d, %d) in a %dx%d overlay", x, y,
                        self.width(), self.height())

    def _fit_bubble(self) -> None:
        """Resize the bubble to its single row."""
        self._bubble.adjustSize()

    def _is_thinking(self) -> bool:
        """True while the feed says the runtime is reasoning, not acting."""
        return bool(self._snap.get("thinking"))

    def _pump_log(self, now, fresh_now: bool = False) -> None:
        """Cycle the newest log records through the bubble's single row.

        Freshness wins over completeness.  A chain logs far faster than one row
        can be read, so the queue keeps only its last ``_LOG_PENDING`` lines,
        anything that has fallen ``_LOG_STALE_S`` behind the newest record is
        dropped, and a lagging row yields to the next line at once.  The row
        therefore shows what the chain is doing NOW instead of replaying the
        last few seconds behind the execution.  ``fresh_now`` (the overlay just
        reappeared) skips the cycle gate so a stale line cannot linger either.
        """
        fresh = self._log_handler.recent(_LOG_QUEUE_MAX, now, ttl=_LOG_TTL)
        new = [entry for entry in fresh if entry[0] > self._log_seen]
        if new:
            self._log_seen = max(entry[0] for entry in new)
            self._log_queue.extend(new)
            while len(self._log_queue) > _LOG_PENDING:
                self._log_queue.popleft()
        # A queued line already far behind the newest record is history: drop
        # it instead of showing it late.
        while (self._log_queue
               and self._log_seen - self._log_queue[0][0] > _LOG_STALE_S):
            self._log_queue.popleft()
            fresh_now = True
        # The row tracks the EXECUTION, not a queue position: when the line on
        # screen has fallen behind, the next one takes over at once instead of
        # waiting out the cycle.
        if (not self._log_line.isHidden()
                and self._log_seen - self._log_line_ts > _LOG_STALE_S):
            fresh_now = True

        # The feed stopped acting: the step row is over.  Whatever it said is
        # history - the row goes back to the one word that is still true.
        if self._log_thinking and not self._is_thinking():
            self._log_line.hide()
            self._log_thinking = False
            self._log_summary = ""
            self._log_shown_at = 0.0
            self._fit_bubble()

        if self._log_queue and (fresh_now or now >= self._log_next_at):
            when, level, component, summary = self._log_queue.popleft()
            self._log_next_at = now + _LOG_CYCLE_S
            if summary == self._log_summary and not self._log_line.isHidden():
                # The SAME step again (a chain loop, a node logged twice by two
                # loggers): the row already says it - keep it up and push its
                # life out instead of re-fading the identical line.
                self._log_line_ts = when
                self._log_shown_at = now - _LOG_FADE_S
                return
            self._show_log_line(when, level, summary, now)
            return
        if self._log_line.isHidden():
            if self._is_thinking():
                self._pump_thinking(now)
            return
        if self._log_thinking:
            self._pump_thinking(now)
            return
        if not self._log_queue and now - self._log_shown_at > _LOG_TTL:
            self._log_line.hide()
            self._log_shown_at = 0.0
            self._fit_bubble()
            # The step aged out and the runtime is still reasoning: the row
            # goes back to saying so instead of going blank.
            if self._is_thinking():
                self._pump_thinking(now)
            return
        self._apply_log_alpha(now)

    def _pump_thinking(self, now) -> None:
        """Say ``thinking`` on the one row, with its dots ticking.

        A node that reasons reports nothing to act on, and a second bubble for
        it would be exactly the clutter this overlay dropped: the same row
        that names the steps says the runtime is still working.  The dots walk
        1-2-3-2 on the overlay's own tick, so nothing else moves.
        """
        if not self._log_thinking:
            self._log_thinking = True
            self._log_summary = ""
            self._log_level = "INFO"
            self._log_line_ts = 0.0
            self._log_shown_at = now
            self._log_alpha = -1.0
            self._think_at = now
        step = int((now - self._think_at) / _THINK_STEP_S) % len(_THINK_DOTS)
        text = "thinking %s" % ("." * _THINK_DOTS[step])
        if text != self._log_summary:
            self._log_summary = text
            self._log_line.setText(text)
            self._log_line.show()
            self._fit_bubble()
        self._apply_log_alpha(now)

    def _show_log_line(self, when, level, summary, now) -> None:
        """Put one SUMMARISED record on the row, elided to a single line.

        The row is a status line - ``HH:MM:SS  what the replay is doing`` - so
        the raw message, its level tag and its module are gone; the level still
        shows through the row's colour.
        """
        text = "%s  %s" % (time.strftime("%H:%M:%S", time.localtime(when)),
                          summary)
        metrics = QFontMetrics(self._log_line.font())
        self._log_line.setText(
            metrics.elidedText(text, Qt.ElideRight, _LOG_LINE_W))
        self._log_level = level
        self._log_summary = summary
        self._log_thinking = False
        self._log_shown_at = now
        self._log_line_ts = when
        self._log_alpha = -1.0
        self._log_line.show()
        self._apply_log_alpha(now)
        self._fit_bubble()

    def _apply_log_alpha(self, now) -> None:
        """Fade the fresh line in (time-based, like the cursor trail)."""
        alpha = 1.0
        if self._log_shown_at:
            alpha = max(0.0, min(1.0, (now - self._log_shown_at) / _LOG_FADE_S))
        if abs(alpha - self._log_alpha) < 0.05:
            return
        self._log_alpha = alpha
        # The row speaks the OVERLAY's palette (lighter orange), not the log
        # panel's cyan: it lives among orange boxes, an orange trail and the
        # red-orange cursor.  A warning/failure keeps its own warm accent.
        color = QColor(_BUBBLE_TEXT)
        if self._log_level in ("WARNING", "ERROR", "CRITICAL"):
            color = QColor(LEVEL_COLORS.get(self._log_level, _BUBBLE_TEXT))
        self._log_line.setStyleSheet(
            f"{_ROW_QSS} color: rgba({color.red()},{color.green()},"
            f"{color.blue()},{int(alpha * 255)});")

    def _has_content(self, now) -> bool:
        """True while a log line, a thought, a trail point, click ring or
        target box is fresh."""
        if self._snap.get("thinking"):
            return True
        if self._log_handler.recent(1, now, ttl=_LOG_TTL):
            return True
        if any(now - t <= _TRAIL_TTL for (_, _, t) in (self._snap.get("trail") or [])):
            return True
        if any(now - t <= _TRAIL_TTL for (_, _, t) in (self._snap.get("clicks") or [])):
            return True
        with self._hit_lock:
            hit = self._hit
        return bool(hit and hit.get("rect")
                    and now - hit.get("ts", 0.0) <= _TRAIL_TTL)

    def paintEvent(self, event) -> None:  # noqa: N802 (Qt name)
        now = time.time()
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)

        trail = [(x, y, t) for (x, y, t) in self._snap.get("trail", [])
                 if now - t <= _TRAIL_TTL]
        # --- cursor trail: a fading polyline of recent waypoints ---
        if len(trail) >= 2:
            pen = QPen()
            pen.setWidth(2)
            pen.setCapStyle(Qt.RoundCap)
            for (ax, ay, _), (bx, by, bt) in zip(trail, trail[1:]):
                alpha = int(210 * max(0.0, 1.0 - (now - bt) / _TRAIL_TTL))
                if alpha <= 0:
                    continue
                pen.setColor(QColor(_ORANGE[0], _ORANGE[1], _ORANGE[2], alpha))
                p.setPen(pen)
                p.drawLine(*self._local(ax, ay), *self._local(bx, by))
            # live head
            hx, hy, _ = trail[-1]
            p.setPen(Qt.NoPen)
            p.setBrush(QColor(_ORANGE[0], _ORANGE[1], _ORANGE[2], 235))
            p.drawEllipse(*self._local(hx, hy), 3, 3)

        # --- click rings: expand + fade out from the click instant ---
        for (cx, cy, ct) in self._snap.get("clicks", []):
            age = now - ct
            if age > _TRAIL_TTL:
                continue
            radius = 6 + 12 * min(1.0, age / 0.6)
            alpha = int(220 * max(0.0, 1.0 - age / _TRAIL_TTL))
            p.setPen(QPen(QColor(_ORANGE[0], _ORANGE[1], _ORANGE[2], alpha), 2))
            p.setBrush(Qt.NoBrush)
            px, py = self._local(cx, cy)
            rad = int(radius)
            p.drawEllipse(px - rad, py - rad, rad * 2, rad * 2)

        # --- the element the replay is acting on: orange box + name chip ---
        with self._hit_lock:
            hit = self._hit
        if hit and hit.get("rect") and now - hit.get("ts", 0.0) <= _TRAIL_TTL:
            l, t = self._local(hit["rect"][0], hit["rect"][1])
            r, b = self._local(hit["rect"][2], hit["rect"][3])
            if not (l <= 0 and t <= 0 and r >= self.width() and b >= self.height()):
                p.setPen(QPen(QColor(*_ORANGE), 2))
                p.setBrush(Qt.NoBrush)
                p.drawRect(l, t, r - l, b - t)
                label = hit.get("label") or ""
                if label:
                    p.setFont(QFont("monospace", 8))
                    metrics = p.fontMetrics()
                    w = metrics.horizontalAdvance(label) + 10
                    h = metrics.height() + 2
                    ly = t - h - 2
                    if ly < 0:
                        ly = b + 2
                    p.setPen(Qt.NoPen)
                    p.setBrush(QColor(*_ORANGE))
                    p.drawRect(l, ly, w, h)
                    p.setPen(QColor(0, 32, 26))
                    p.drawText(l + 5, ly + h - 3, label)
        p.end()
