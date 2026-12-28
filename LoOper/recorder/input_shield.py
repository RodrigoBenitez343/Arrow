# input_shield.py
"""Swallow the physical left button while a recording MARK is held.

Recording a gesture must sometimes TELL the recorder what to act on without
acting on it: a right-Ctrl visual-search box marks the region replay should
search for, so the press that draws it must never reach the app under the
cursor (in Explorer it would start a file drag; in a canvas it would paint).
An Insert-held click marks a repeating sibling set the same way - the mark only
teaches replay what the set looks like, so the two clicks that define it must
not open the first mail / select the first file.  The web recorder gets this for
free - its marked click is suppressed in the page - so the desktop twin has to
suppress it at the OS input level.

The swallow is a pynput low-level hook filter (``win32_event_filter``).  That
filter runs on the hook thread BEFORE pynput dispatches the event, and
suppressing it ABORTS that dispatch as well, so the event is delivered here by
hand and then suppressed: deliver first, suppress second - suppressing first
would drop the gesture from the recording entirely, and not suppressing at all
is the bug this module exists to fix.

``win32_event_filter`` is a Windows-only listener option, so ``listener_options``
answers an empty dict elsewhere (``sys.platform`` selects the implementation -
this checkout ships no platform-gate module for input).
"""
import logging
import sys

logger = logging.getLogger(__name__)

# Raw WH_MOUSE_LL messages (winuser.h) for the left button.
_WM_LBUTTONDOWN = 0x0201
_WM_LBUTTONUP = 0x0202

# MouseHandler and the recorder's release path accept the plain button name,
# so a swallowed event needs no pynput Button object.
_LEFT = "left"


class LeftClickShield:
    """Deliver + swallow the left button while ``is_armed`` says so.

    ``is_armed`` is the marker predicate the recorder itself arms the gesture
    with (``ElementRecorder.mark_active``), so suppression and recording can
    never disagree about whether a press belongs to a mark.  ``deliver``
    receives the swallowed event in pynput's ``on_click`` shape:
    ``(x, y, button, pressed)``.
    """

    def __init__(self, is_armed, deliver):
        self._is_armed = is_armed
        self._deliver = deliver
        self._listener = None
        # A swallowed PRESS owns its release: the app never saw the down, and
        # the marker key may be let go before the box's button is released.
        self._swallowing = False

    def listener_options(self):
        """pynput ``Listener`` kwargs; empty off Windows (win32-only option)."""
        if sys.platform != "win32":
            return {}
        return {"win32_event_filter": self._filter}

    def bind(self, listener):
        """The listener whose ``suppress_event`` performs the system-wide swallow."""
        self._listener = listener

    def _armed(self):
        """True while the visual marker is held (never raises)."""
        try:
            return bool(self._is_armed())
        except Exception:
            return False

    def _filter(self, msg, data):
        """pynput hook filter: swallow the marked left button, deliver it here."""
        if msg == _WM_LBUTTONUP:
            if not self._swallowing:
                return True
            self._swallowing = False
        elif msg == _WM_LBUTTONDOWN:
            if self._swallowing or not self._armed():
                return True
            self._swallowing = True
        else:
            return True

        listener = self._listener
        if listener is None:
            # Unbound: let the event through untouched rather than lose it.
            self._swallowing = False
            return True
        try:
            self._deliver(int(data.pt.x), int(data.pt.y), _LEFT,
                          msg == _WM_LBUTTONDOWN)
        except Exception as exc:  # never let a bad callback un-swallow the press
            logger.error("Shielded click could not be delivered: %s", exc)
        finally:
            listener.suppress_event()  # raises: aborts pynput's dispatch too
        return True
