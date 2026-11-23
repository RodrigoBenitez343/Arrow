"""Desktop recording overlay: marks the real element under the cursor.

The desktop twin of the web recorder's in-page overlay
(``player/web/inject/recorder.js``) and the web picker's highlight
(``player/web/inject/picker.js``): while a desktop sequence records, a
frameless, click-through, always-on-top window outlines the element under the
cursor and pins a "RECORDING" cheat sheet of the modifier gestures to a corner.

Element marking is Windows UI Automation: ``IUIAutomation::ElementFromPoint``
returns the element under a point and ``CurrentBoundingRectangle`` its boundary
- the desktop equivalent of the browser's ``elementFromPoint`` +
``getBoundingClientRect``.  It covers Win32 / WinForms / WPF / WinUI / Electron
/ Chrome (its accessibility tree) / UWP; custom-drawn canvases expose nothing
and fall back to a cursor reticle.  Driven through ``comtypes`` (already
installed) - no new dependency.

Two hard constraints, both about the recorder's click crop that becomes the
REPLAY template (``player/action_handlers.py`` handle_click_action):

* while ANY mouse button is down the overlay hides every mark, so the crop is
  never tinted by the outline/label/cheat sheet (a window X button sits exactly
  under the top-right cheat sheet) - the ONE exception is the right-Ctrl
  drag-crop box, which IS the template and is cut from a frame grabbed before
  the box was drawn;
* elements are outlined with a border and NO fill, so nothing is painted inside
  the element even in the tick before the hide lands.

The right-Ctrl box is a MARK, not an action: its press is swallowed before it
reaches the app under the cursor (``recorder/input_shield.py``), so the overlay
can be used to teach replay a region without dragging anything on screen.

Coordinates: UIA/pyautogui report PHYSICAL pixels, but the app enables Qt
high-DPI scaling (``NGUI/app.py`` ``AA_EnableHighDpiScaling``), so widgets are
laid out in LOGICAL pixels.  Marks are scaled by ``1 / devicePixelRatio`` before
drawing.

The overlay is torn down by a ``stop_event`` the recorder sets, NOT by
``_restore_window``: that is scheduled via ``QTimer.singleShot(0, lambda)`` from
the recorder's worker thread, and PyQt creates that timer in the (event-loop
less) worker thread, so it never fires.

ponytail: the hit-test runs on a daemon thread so a slow/hung UIA provider on
one app can never freeze the GUI; swap to an in-timer call if that ever shows
up as overhead.
"""
from __future__ import annotations

import logging
import queue
import threading
import time

from PyQt5.QtCore import QRect, Qt, QTimer
from PyQt5.QtWidgets import QApplication, QFrame, QLabel, QWidget

logger = logging.getLogger(__name__)

# Fallback reticle around the cursor when UIA finds no element.  Border-only, so
# it is also safe to draw right up to the click crop.
_RETICLE = 48
_MARGIN = 12
_CHEAT_CLEAR = 48    # cursor distance at which the cheat sheet ducks away
_DRAW_MS = 16          # GUI redraw + button-watch cadence
_HIT_MIN_MOVE = 3      # px the cursor must move before a new UIA hit-test
_HIT_IDLE_S = 0.03     # worker sleep between polls
_ANCESTOR_LIMIT = 12   # control-view ancestors captured per element

_BOX_QSS = "background: transparent; border: 2px solid #00e0b8;"
_LABEL_QSS = (
    "background: #00e0b8; color: #00201a;"
    "padding: 1px 6px; border-radius: 3px; font: 11px monospace;"
)
# Template-crop preview: the exact region the click's replay template will be
# cropped from.  Dashed so it still reads as a REGION (not an element), in the
# same color the overlay encloses elements with - it is the same kind of mark.
_CROP_QSS = "background: transparent; border: 1px dashed #00e0b8;"
_CROP_LABEL_QSS = (
    "background: #00e0b8; color: #00201a;"
    "padding: 1px 6px; border-radius: 3px; font: 10px monospace;"
)
_CHEAT_QSS = (
    "background: rgba(0,32,26,0.82); color: #00e0b8;"
    "border: 1px solid rgba(0,224,184,0.55); border-radius: 6px;"
    "padding: 8px 12px; font: 11px monospace;"
)
# The desktop recorder's real gestures (recorder/element_recorder.py):
_CHEAT_TEXT = (
    "RECORDING\n"
    "Drag > 10px         drag & drop\n"
    "Right Ctrl + move   move (hover)\n"
    "Right Ctrl + drag   visual box crop\n"
    "Right Ctrl + click  visual match\n"
    "Alt + click         relative click\n"
    "Alt + drag          relative drag\n"
    "Shift(R) + click    absolute click\n"
    "Shift(R) + drag     absolute drag\n"
    "Ctrl + click        ctrl_click\n"
    "Shift(L) + click    shift_click\n"
    "Double-click        double click\n"
    "Scroll              scroll (grouped)\n"
    "Insert + 2 marks    repeat each sibling\n"
    "ESC                 stop & save"
)

# UIA ControlType ids -> readable names.
_CONTROL_TYPES = {
    50000: "Button", 50001: "Calendar", 50002: "CheckBox", 50003: "ComboBox",
    50004: "Edit", 50005: "Hyperlink", 50006: "Image", 50007: "ListItem",
    50008: "List", 50009: "Menu", 50010: "MenuBar", 50011: "MenuItem",
    50012: "ProgressBar", 50013: "RadioButton", 50014: "ScrollBar",
    50015: "Slider", 50016: "Spinner", 50017: "StatusBar", 50018: "Tab",
    50019: "TabItem", 50020: "Text", 50021: "ToolBar", 50022: "ToolTip",
    50023: "Tree", 50024: "TreeItem", 50025: "Custom", 50026: "Group",
    50027: "Thumb", 50028: "DataGrid", 50029: "DataItem", 50030: "Document",
    50031: "SplitButton", 50032: "Window", 50033: "Pane",
}

# COM objects are apartment-bound, so the IUIAutomation instance is per-thread.
# The platform gate owns that singleton.
_uia_warned = False


def _get_uia():
    """Per-thread ``IUIAutomation`` instance from the gate, or None."""
    global _uia_warned
    try:  # LoOper/ on sys.path: the app and the test suite both run that way
        from platform_gate import uia, uia_available
    except ImportError:  # imported as LoOper.*
        from LoOper.platform_gate import uia, uia_available

    if not uia_available():
        if not _uia_warned:
            _uia_warned = True
            logger.info(
                "UI Automation is Windows-only: recording captures image crops "
                "only, element descriptors are not recorded on this platform.")
        return None
    return uia()


def _safe(el, name, default=""):
    """Read a UIA ``Current*`` property, tolerating a provider that throws."""
    try:
        value = getattr(el, name)
    except Exception:
        return default
    return default if value is None else value


def _runtime_id(el):
    """UIA RuntimeId as a list of ints, or [].

    Session-unique and comparable, used only at RECORD time to find the shared
    container of two marked siblings (never persisted usefully).  Read via
    ``GetRuntimeId()``: the comtypes wrapper exposes the runtime id as a METHOD,
    so the ``CurrentRuntimeId`` property form raises AttributeError and yields
    nothing - which silently disabled sibling pairing.
    """
    try:
        value = el.GetRuntimeId()
    except Exception:
        try:
            value = el.CurrentRuntimeId
        except Exception:
            return []
    try:
        return [int(v) for v in value]
    except Exception:
        return []


def _rect_of(el):
    """Element bbox (l, t, r, b) in screen pixels, or None."""
    try:
        r = el.CurrentBoundingRectangle
        return (int(r.left), int(r.top), int(r.right), int(r.bottom))
    except Exception:
        return None


def _ancestor_chain(uia, el, limit=_ANCESTOR_LIMIT):
    """Control-view ancestors of ``el``, nearest first, stopping at the window.

    This is the desktop stand-in for a CSS selector's structural path: it lets
    replay re-scope a find to the element's containing window even when the
    element itself carries no stable AutomationId.
    """
    out = []
    try:
        walker = uia.ControlViewWalker
    except Exception:
        try:
            walker = uia.RawViewWalker
        except Exception:
            return out
    node = el
    for _ in range(limit):
        try:
            node = walker.GetParentElement(node)
        except Exception:
            break
        if node is None:
            break
        try:
            ctype = int(node.CurrentControlType)
        except Exception:
            break
        if not ctype:
            break
        out.append({
            "control_type": ctype,
            "name": str(_safe(node, "CurrentName"))[:60],
            "automation_id": str(_safe(node, "CurrentAutomationId"))[:60],
            "class_name": str(_safe(node, "CurrentClassName"))[:120],
            "framework_id": str(_safe(node, "CurrentFrameworkId"))[:40],
            "runtime_id": _runtime_id(node),
            "rect": _rect_of(node),
        })
        if ctype == 50032:  # Window - the top-level anchor, stop here
            break
    return out


def element_descriptor_at(x, y):
    """Full UIA identity of the element at a point, or None.

    Returns ``{'rect', 'label', 'name', 'automation_id', 'control_type',
    'class_name', 'framework_id', 'process_id', 'ancestors'}`` - everything
    replay needs to re-find the element WITHOUT the image crop.  None when UIA
    is unavailable or nothing usable is under the point (custom-drawn canvas).
    """
    uia = _get_uia()
    if uia is None:
        return None
    try:
        try:  # LoOper/ on sys.path: the app and the test suite both run that way
            from platform_gate import point
        except ImportError:  # imported as LoOper.*
            from LoOper.platform_gate import point

        el = uia.ElementFromPoint(point(int(x), int(y)))
        r = el.CurrentBoundingRectangle
        left, top, right, bottom = int(r.left), int(r.top), int(r.right), int(r.bottom)
        if right - left < 2 or bottom - top < 2:
            return None
        name = str(_safe(el, "CurrentName")).strip()
        try:
            ctype = int(el.CurrentControlType)
        except Exception:
            ctype = 0
        try:
            pid = int(el.CurrentProcessId)
        except Exception:
            pid = 0
        label = _CONTROL_TYPES.get(ctype, f"control_{ctype}")
        if name:
            label += f'  "{name[:40]}"'
        return {
            "rect": (left, top, right, bottom),
            "label": label,
            "name": name[:120],
            "automation_id": str(_safe(el, "CurrentAutomationId"))[:120],
            "control_type": ctype,
            "class_name": str(_safe(el, "CurrentClassName"))[:120],
            "framework_id": str(_safe(el, "CurrentFrameworkId"))[:40],
            "process_id": pid,
            "runtime_id": _runtime_id(el),
            "ancestors": _ancestor_chain(uia, el),
        }
    except Exception as exc:
        logger.debug("UIA descriptor failed at (%s, %s): %s", x, y, exc)
        return None


def element_at(x, y):
    """Element under a screen point: ``{'rect': (l, t, r, b), 'label': str}``.

    Returns None when UIA is unavailable or nothing usable is under the point.
    """
    desc = element_descriptor_at(x, y)
    if desc is None:
        return None
    return {"rect": tuple(desc["rect"]), "label": desc.get("label", "")}


class RecordingOverlay(QWidget):
    """Click-through element marker + modifier cheat sheet for recording."""

    def __init__(self, stop_event: threading.Event,
                 mouse_down_event: threading.Event, parent=None, title=''):
        super().__init__(parent)
        self._stop = stop_event
        self._mouse_down = mouse_down_event
        # The teach context: when the builder asks the user to record ONE
        # action, the asked action rides the top-right controls card so the
        # user sees WHAT is being taught while they record it.
        self._title = ' '.join(str(title or '').split())[:70]
        self._kill = threading.Event()
        self._hit = None
        self._hit_lock = threading.Lock()
        self._dpr = 1.0
        # UIA descriptor requests from the recorder (see element_descriptor):
        # queued here and answered by _hit_loop, the thread that owns UIA.
        self._req = queue.Queue()
        self._serving = threading.Event()

        self.setWindowFlags(
            Qt.FramelessWindowHint
            | Qt.WindowStaysOnTopHint
            | Qt.Tool
            | Qt.WindowTransparentForInput
            | Qt.WindowDoesNotAcceptFocus
        )
        self.setAttribute(Qt.WA_TranslucentBackground)
        self.setAttribute(Qt.WA_ShowWithoutActivating)

        self._box = QFrame(self)
        self._box.setStyleSheet(_BOX_QSS)
        self._box.hide()

        self._label = QLabel(self)
        self._label.setStyleSheet(_LABEL_QSS)
        self._label.hide()

        # Template-crop preview (see _draw_crop): the region that becomes the
        # click's replay template, so the user sees what replay will search
        # for.  While the right-Ctrl visual-match marker is held it shrinks to
        # the legacy patch and gets a caption.
        self._crop = QFrame(self)
        self._crop.setStyleSheet(_CROP_QSS)
        self._crop.hide()

        self._crop_label = QLabel(self)
        self._crop_label.setStyleSheet(_CROP_LABEL_QSS)
        self._crop_label.hide()
        # Callable returning True while the visual-match marker is held; set
        # by the app once the recorder exists (overlay is created first).
        self._visual_provider = None
        # Callable returning the LIVE hand-drawn crop box (l, t, w, h) physical
        # px, or None.  Set alongside _visual_provider.
        self._crop_provider = None

        self._cheat = QLabel(self)
        self._cheat.setStyleSheet(_CHEAT_QSS)
        if self._title:
            self._cheat.setText('TEACH: %s\n%s' % (self._title, _CHEAT_TEXT))
        else:
            self._cheat.setText(_CHEAT_TEXT)
        self._cheat.adjustSize()

        self._timer = QTimer(self)
        self._timer.setInterval(_DRAW_MS)
        self._timer.timeout.connect(self._paint)

        self._worker = threading.Thread(target=self._hit_loop, daemon=True)

        # Paused while the user acts INSIDE the shared browser: the merged
        # teach overlay hands the marks over to the web overlay then, and
        # resumes them the moment anything outside the browser is used.
        self._active = True

    # ------------------------------------------------------------------ API

    def set_active(self, active: bool) -> None:
        """Pause/resume the marks (browser-interaction handoff).  Inactive
        hides every mark but keeps the overlay alive for the next switch."""
        self._active = bool(active)
        if not self._active:
            self._box.hide()
            self._label.hide()
            self._crop.hide()
            self._crop_label.hide()
            self._cheat.hide()

    def start(self) -> None:
        """Cover the virtual desktop and begin marking elements."""
        # UIA and pyautogui report PHYSICAL pixels, but the app enables Qt
        # high-DPI scaling (NGUI/app.py: AA_EnableHighDpiScaling), so widget
        # geometry is in LOGICAL pixels - physical / devicePixelRatio.  The
        # process is PROCESS_SYSTEM_DPI_AWARE, so every monitor shares one ratio.
        try:
            self._dpr = float(QApplication.primaryScreen().devicePixelRatio()) or 1.0
        except Exception:
            self._dpr = 1.0
        geo = self._virtual_geometry()
        self.setGeometry(geo)
        self._cheat.move(self.width() - self._cheat.width() - _MARGIN, _MARGIN)
        self._cheat.show()
        self.show()
        self.raise_()
        self._worker.start()
        self._timer.start()

    def set_visual_provider(self, provider) -> None:
        """Register a callable: True while the visual-match marker is held."""
        self._visual_provider = provider

    def set_crop_provider(self, provider) -> None:
        """Register a callable: the live right-Ctrl crop box, or None."""
        self._crop_provider = provider

    def element_descriptor(self, x, y, timeout: float = 1.5):
        """UIA descriptor at (x, y) computed on the hit-test thread, or None.

        The recorder calls this from pynput's LOW-LEVEL MOUSE-HOOK thread, where
        an outbound COM call is illegal: doing the UIA work there raised
        ``RPC_E_CANTCALLOUT_ININPUTSYNCCALL`` (0x8001010d) and hard-killed the
        app mid-recording (ten faults, then an access violation, with no Python
        traceback - the log just ended).  Hand the work to the worker thread,
        which owns a UIA apartment, and only wait for the answer.

        Returns None when there is no worker to answer, or when it does not
        answer in time: the recorder then stores no element instead of dying.
        """
        if self._kill.is_set() or not self._serving.is_set():
            return None
        slot = {"done": threading.Event(), "desc": None}
        self._req.put((int(x), int(y), slot))
        if not slot["done"].wait(timeout):
            return None
        return slot["desc"]

    def stop(self) -> None:
        """Hide and stop both the draw timer and the hit-test thread."""
        self._kill.set()
        self._timer.stop()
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

    def _publish(self, res) -> None:
        with self._hit_lock:
            self._hit = res

    def element_rect(self):
        """Last UIA element bbox (l, t, r, b) in PHYSICAL pixels, or None.

        Read by the recorder to size a click's template to the element it was
        on.  None for the reticle fallback (no real element) or before the
        first hit-test lands.
        """
        with self._hit_lock:
            res = self._hit
        if not res or not res.get("element"):
            return None
        return res.get("rect")

    def _serve_requests(self, budget: int = 8) -> None:
        """Answer the recorder's queued descriptor requests on THIS thread.

        This thread owns a valid UIA apartment, so it is the only place a UIA
        call may happen.  See ``element_descriptor``.
        """
        for _ in range(budget):
            try:
                x, y, slot = self._req.get_nowait()
            except queue.Empty:
                return
            try:
                slot["desc"] = element_descriptor_at(x, y)
            except Exception:
                slot["desc"] = None
            finally:
                slot["done"].set()

    def _hit_loop(self) -> None:
        """Worker: answer descriptor requests, poll the cursor, publish a mark.

        Keeps running while a button is held: the recorder reads the element
        rect from here to size its crop, while the GUI simply does not DRAW
        while pressed (so the capture stays clean).
        """
        try:
            import pyautogui
        except Exception:
            return
        self._serving.set()
        try:
            last = None
            while not (self._stop.is_set() or self._kill.is_set()):
                # The recorder asks for descriptors from pynput's mouse-hook
                # thread, where a UIA/COM call is illegal; serve them here.
                self._serve_requests()
                try:
                    x, y = pyautogui.position()
                except Exception:
                    time.sleep(0.1)
                    continue
                x, y = int(x), int(y)
                if last is not None and abs(x - last[0]) + abs(y - last[1]) < _HIT_MIN_MOVE:
                    time.sleep(_HIT_IDLE_S)
                    continue
                last = (x, y)
                self._publish(self._mark_for(x, y))
                time.sleep(_HIT_IDLE_S)
        finally:
            self._serving.clear()

    def _mark_for(self, x, y):
        """UIA element at (x, y), or a cursor reticle when there is none.

        The rect stays in PHYSICAL pixels here; ``_paint`` converts it to the
        logical space the widget is laid out in.
        """
        hit = element_descriptor_at(x, y)
        if hit is not None:
            hit["element"] = True
            hit["x"], hit["y"] = x, y
            return hit
        half = int(_RETICLE * self._dpr / 2)
        return {"rect": (x - half, y - half, x + half, y + half),
                "label": "", "element": False, "x": x, "y": y}

    def _paint(self) -> None:
        """GUI timer: draw the published mark, unless recording ended/pressed."""
        if self._stop.is_set():
            self.stop()
            return

        # While a button is held, hide EVERY mark: the replay template is
        # captured across press -> release, and any mark over it would ruin the
        # match.  EXCEPTION: the right-Ctrl drag-crop box - that box IS the
        # template, and the frame it is cut from was grabbed before it appeared.
        if self._mouse_down.is_set():
            self._box.hide()
            self._label.hide()
            self._cheat.hide()
            crop = self._live_crop()
            if crop is None:
                self._crop.hide()
                self._crop_label.hide()
            else:
                left, top, width, height = crop
                self._show_crop_rect(left, top, width, height,
                                     caption=f"visual box {width}x{height}")
            return

        # Paused (the user is inside the shared browser): no desktop marks.
        if not self._active:
            return

        with self._hit_lock:
            res = self._hit
        # The cheat sheet is pinned to the top-right corner - right over the
        # user's work - so it ducks out of the way as soon as the cursor comes
        # near it and returns once the cursor leaves.
        self._cheat.setVisible(not self._cursor_near_cheat(res))
        if not res:
            self._box.hide()
            self._label.hide()
            self._crop.hide()
            self._crop_label.hide()
            return

        self._draw_crop(res)

        l, t, r, b = self._to_logical(res["rect"])
        # A full-desktop rect is the UIA root - not a meaningful mark.
        if l <= 0 and t <= 0 and r >= self.width() and b >= self.height():
            self._box.hide()
            self._label.hide()
            return
        if r - l < 2 or b - t < 2:
            self._box.hide()
            self._label.hide()
            return

        self._box.setGeometry(l - self.x(), t - self.y(), r - l, b - t)
        self._box.show()

        label = res.get("label") or ""
        if label:
            self._label.setText(label)
            self._label.adjustSize()
            ly = t - self.y() - self._label.height() - 2
            if ly < 0:
                ly = b - self.y() + 2
            self._label.move(max(0, l - self.x()), ly)
            self._label.show()
        else:
            self._label.hide()

    def _to_logical(self, rect):
        """Physical (UIA/pyautogui) rect -> the widget's logical coordinates."""
        dpr = self._dpr or 1.0
        l, t, r, b = rect
        return (int(round(l / dpr)), int(round(t / dpr)),
                int(round(r / dpr)), int(round(b / dpr)))

    def _cursor_near_cheat(self, res) -> bool:
        """True when the cursor is close enough to the cheat sheet to hide it.

        ``res`` carries the last polled cursor position in PHYSICAL pixels; the
        widget is laid out in logical ones, so the same scale-and-offset the
        marks use applies here (see ``_paint``).
        """
        x, y = (res or {}).get("x"), (res or {}).get("y")
        if x is None or y is None:
            return False
        dpr = self._dpr or 1.0
        near = QRect(self._cheat.geometry())
        near.adjust(-_CHEAT_CLEAR, -_CHEAT_CLEAR, _CHEAT_CLEAR, _CHEAT_CLEAR)
        return near.contains(int(round(x / dpr)) - self.x(),
                             int(round(y / dpr)) - self.y())

    def _visual_marker(self) -> bool:
        """True while the recorder's visual-match marker is held."""
        provider = self._visual_provider
        if provider is None:
            return False
        try:
            return bool(provider())
        except Exception:
            return False

    def _live_crop(self):
        """The box being dragged right now as (l, t, w, h), or None."""
        provider = self._crop_provider
        if provider is None:
            return None
        try:
            rect = provider()
        except Exception:
            return None
        if not rect:
            return None
        try:
            return tuple(int(v) for v in rect)
        except Exception:
            return None

    def _show_crop_rect(self, left, top, width, height, caption='') -> None:
        """Draw the dashed template box (physical px) with an optional caption."""
        l, t, r, b = self._to_logical((left, top, left + width, top + height))
        if r - l < 2 or b - t < 2:
            self._crop.hide()
            self._crop_label.hide()
            return
        self._crop.setGeometry(l - self.x(), t - self.y(), r - l, b - t)
        self._crop.show()

        if not caption:
            self._crop_label.hide()
            return
        self._crop_label.setText(caption)
        self._crop_label.adjustSize()
        label_y = b - self.y() + 2
        if label_y + self._crop_label.height() > self.height():
            label_y = t - self.y() - self._crop_label.height() - 2
        self._crop_label.move(max(0, l - self.x()), max(0, label_y))
        self._crop_label.show()

    def _draw_crop(self, res) -> None:
        """Dashed preview of the region the click's replay template crops.

        ``recorder.screenshot_manager.click_crop_region`` is the single source
        of truth: element-sized (clamped, centered on the cursor) when an
        element is hovered, the legacy square otherwise.  With the right-Ctrl
        marker held the crop BECOMES that legacy patch - exactly what a visual
        click will search for - so it gets a caption and the box follows live.
        """
        x, y = res.get("x"), res.get("y")
        if x is None or y is None:
            self._crop.hide()
            self._crop_label.hide()
            return
        try:
            from recorder.screenshot_manager import click_crop_region
        except Exception:
            try:
                from LoOper.recorder.screenshot_manager import click_crop_region
            except Exception:
                self._crop.hide()
                self._crop_label.hide()
                return

        visual = self._visual_marker()
        element_rect = res["rect"] if res.get("element") else None
        left, top, width, height = click_crop_region(
            x, y, None if visual else element_rect)
        # Name the patch so the gesture is visible while it is held.
        self._show_crop_rect(left, top, width, height,
                             caption=(f"visual match {width}x{height}"
                                      if visual else ''))


if __name__ == "__main__":
    # Self-check: the recorder asks from the mouse-hook thread, so the bridge
    # must compute the descriptor on the WORKER thread, never on the caller.
    import os

    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PyQt5.QtWidgets import QApplication

    _app = QApplication([])
    _seen = {}

    def _stub(x, y):
        _seen["tid"] = threading.get_ident()
        return {"rect": (0, 0, 9, 9), "label": "stub"}

    globals()["element_descriptor_at"] = _stub

    _ov = RecordingOverlay(threading.Event(), threading.Event())
    assert _ov.element_descriptor(1, 2) is None, "no servicer must not block"

    _ov._serving.set()
    _stop_pump = threading.Event()

    def _pump():
        while not _stop_pump.is_set():
            _ov._serve_requests()
            time.sleep(0.005)

    threading.Thread(target=_pump, daemon=True).start()
    _res = _ov.element_descriptor(5, 6)
    _stop_pump.set()
    assert _res and _res["rect"] == (0, 0, 9, 9), _res
    assert _seen["tid"] != threading.get_ident(), "ran on the caller thread"
    print("RecordingOverlay bridge self-check OK")
