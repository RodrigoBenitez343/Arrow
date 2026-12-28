"""Tests for the desktop recording input shield.

A right-Ctrl visual-search box is a MARK: the press that draws it must never
reach the app under the cursor (it would drag a file / paint on a canvas), yet
the recording must still see the gesture.  pynput aborts its own dispatch when
the hook filter suppresses an event, so the filter has to deliver the event
before swallowing it - both halves are pinned here.
"""
import sys

import pytest

shield_mod = pytest.importorskip("recorder.input_shield")

_WM_LBUTTONDOWN = 0x0201
_WM_LBUTTONUP = 0x0202
_WM_RBUTTONDOWN = 0x0204
_WM_MOUSEMOVE = 0x0200


class _Pt:
    def __init__(self, x, y):
        self.x, self.y = x, y


class _Data:
    def __init__(self, x, y):
        self.pt = _Pt(x, y)


class _Listener:
    """Stands in for pynput's listener: real suppression raises."""

    def __init__(self):
        self.suppressed = 0

    def suppress_event(self):
        self.suppressed += 1
        raise RuntimeError("suppressed")


def _shield(armed=True, raise_in_deliver=False):
    seen = []

    def deliver(x, y, button, pressed):
        if raise_in_deliver:
            raise ValueError("boom")
        seen.append((x, y, button, pressed))

    shield = shield_mod.LeftClickShield(lambda: armed, deliver)
    listener = _Listener()
    shield.bind(listener)
    return shield, listener, seen


def _call(shield, msg, x=10, y=20):
    """The filter's suppression aborts the hook; swallow that here."""
    try:
        return shield._filter(msg, _Data(x, y))
    except RuntimeError:
        return None


def test_marked_press_is_delivered_then_swallowed():
    shield, listener, seen = _shield(armed=True)
    _call(shield, _WM_LBUTTONDOWN, 400, 300)
    assert seen == [(400, 300, "left", True)]
    assert listener.suppressed == 1


def test_unmarked_press_passes_through_untouched():
    shield, listener, seen = _shield(armed=False)
    assert shield._filter(_WM_LBUTTONDOWN, _Data(5, 6)) is True
    assert seen == []
    assert listener.suppressed == 0
    assert shield._swallowing is False


def test_marker_released_mid_box_still_swallows_the_release():
    """The app never saw the down, so its up must not land either - even when
    the user lets go of right Ctrl before releasing the button."""
    shield, listener, seen = _shield(armed=True)
    _call(shield, _WM_LBUTTONDOWN)
    shield._is_armed = lambda: False
    _call(shield, _WM_LBUTTONUP)
    assert [s[3] for s in seen] == [True, False]
    assert listener.suppressed == 2
    # The gesture is over: the next plain click is a normal click again.
    assert shield._filter(_WM_LBUTTONDOWN, _Data(1, 2)) is True
    assert len(seen) == 2          # that click was not delivered either


def test_mouse_move_and_other_buttons_are_never_swallowed():
    shield, listener, seen = _shield(armed=True)
    assert shield._filter(_WM_MOUSEMOVE, _Data(1, 2)) is True
    assert shield._filter(_WM_RBUTTONDOWN, _Data(1, 2)) is True
    assert seen == [] and listener.suppressed == 0


def test_a_failing_delivery_still_swallows_the_press():
    """A recorder error must never leak the press into the app."""
    shield, listener, _seen = _shield(armed=True, raise_in_deliver=True)
    _call(shield, _WM_LBUTTONDOWN)
    assert listener.suppressed == 1


def test_listener_options_are_gated_on_windows():
    shield, _listener, _seen = _shield()
    options = shield.listener_options()
    if sys.platform == "win32":
        assert set(options) == {"win32_event_filter"}
    else:
        assert options == {}  # win32_event_filter is a Windows-only option


def test_marking_a_repeat_set_swallows_its_clicks():
    """An Insert-marked repeating set is a MARK like the right-Ctrl box: the two
    clicks that define it must never land in the app (the first one would open
    the mail / select the file being marked)."""
    recorder_mod = pytest.importorskip("recorder.element_recorder")

    class _Keys:
        def __init__(self, insert=False, visual=False):
            self._insert, self._visual = insert, visual

        def marker_active(self):
            return self._insert

        def visual_active(self):
            return self._visual

    def armed_by(insert=False, visual=False):
        recorder = recorder_mod.ElementRecorder.__new__(recorder_mod.ElementRecorder)
        recorder.keyboard_handler = _Keys(insert, visual)
        return recorder.mark_active()

    assert armed_by() is False
    assert armed_by(insert=True) is True        # Insert held -> repeat mark
    assert armed_by(visual=True) is True        # right Ctrl held -> visual box

