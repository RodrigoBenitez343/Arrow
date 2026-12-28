"""Tests for the desktop recording overlay.

Load-bearing behaviours pinned here: the overlay must self-terminate from the
shared ``stop_event`` (it cannot rely on ``_restore_window``, whose
``QTimer.singleShot(0, lambda)`` never fires from the recorder's worker thread),
it must hide every mark while a button is held (so the 35x35 replay-template
crop is never tinted), and the cheat sheet must list the real modifier
gestures.
"""
import os
import threading

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt5.QtWidgets import QApplication

_app = QApplication.instance() or QApplication([])

from NGUI.widgets.recording_overlay import (  # noqa: E402
    RecordingOverlay,
    element_at,
    _BOX_QSS,
    _CHEAT_TEXT,
    _CROP_QSS,
)


def _overlay():
    """Overlay with a fixed geometry; the hit-test thread is not started."""
    ov = RecordingOverlay(threading.Event(), threading.Event())
    ov.setGeometry(0, 0, 1920, 1080)
    return ov


def test_cheat_sheet_lists_the_modifier_gestures():
    for hint in ("RECORDING", "Right Ctrl", "visual match", "visual box crop",
                 "relative click", "relative drag", "absolute click",
                 "ctrl_click", "shift_click", "ESC"):
        assert hint in _CHEAT_TEXT


def test_paint_outlines_the_published_element():
    ov = _overlay()
    ov._hit = {"rect": (100, 200, 300, 260), "label": 'Button  "OK"'}
    ov._paint()
    assert not ov._box.isHidden()
    assert (ov._box.x(), ov._box.y(), ov._box.width(), ov._box.height()) == (100, 200, 200, 60)
    assert not ov._label.isHidden()
    assert ov._label.text() == 'Button  "OK"'


def test_paint_scales_physical_rects_into_the_logical_widget_space():
    """UIA reports physical pixels; the widget is laid out in logical ones, so
    marks must be divided by devicePixelRatio (2.0 here) before drawing."""
    ov = _overlay()
    ov._dpr = 2.0
    ov._hit = {"rect": (200, 400, 600, 520), "label": ""}
    ov._paint()
    assert (ov._box.x(), ov._box.y(), ov._box.width(), ov._box.height()) == (100, 200, 200, 60)


def test_paint_hides_every_mark_while_a_button_is_held():
    ov = _overlay()
    ov._hit = {"rect": (100, 200, 300, 260), "label": 'Button  "OK"',
               "element": True, "x": 200, "y": 230}
    ov.record_action({"type": "scroll", "total_delta": 120})
    ov._paint()
    assert not ov._box.isHidden() and not ov._crop.isHidden()
    assert not ov._bubble.isHidden()

    ov._mouse_down.set()
    ov._paint()
    assert (ov._box.isHidden() and ov._label.isHidden()
            and ov._crop.isHidden() and ov._crop_label.isHidden()
            and ov._cheat.isHidden() and ov._bubble.isHidden())


def test_action_bubble_names_the_newest_recorded_action():
    ov = _overlay()
    ov.record_action({"type": "click", "element": {"name": "Save"}})
    ov.record_action({"type": "type_string", "text": "secret"})
    ov._paint()
    assert ov._bubble.text() == "RECORDED  type 6 chars"
    assert "secret" not in ov._bubble.text()
    assert not ov._bubble.isHidden()


def test_action_bubble_tracks_live_typing_count():
    ov = _overlay()
    ov.record_action({"type": "typing", "count": 1})
    ov._paint()
    assert ov._bubble.text() == "RECORDED  typing 1 char"
    ov.record_action({"type": "typing", "count": 2})
    ov._paint()
    assert ov._bubble.text() == "RECORDED  typing 2 chars"


def test_finish_shows_saved_indicator_before_teardown():
    ov = _overlay()
    ov.show()
    ov._box.show()
    ov._cheat.show()

    ov.finish("Recording finished - 1 action saved")
    assert ov.finishing
    assert ov._bubble.text() == "Recording finished - 1 action saved"
    assert not ov._bubble.isHidden()
    assert ov._box.isHidden() and ov._cheat.isHidden()
    assert not ov._stop.is_set()

    ov.stop()
    assert not ov.isHidden()  # completion owns the overlay until its timer ends
    ov._finish_done()
    assert not ov.finishing
    assert ov._stop.is_set() and ov.isHidden()


def test_paint_draws_the_template_crop_region_under_the_cursor():
    """The dashed box IS the region the click's replay template crops - the
    legacy square when no element is under the cursor."""
    ov = _overlay()
    ov._hit = {"rect": (100, 200, 300, 260), "label": '',
               "element": False, "x": 500, "y": 400}
    ov._paint()
    assert not ov._crop.isHidden()
    assert (ov._crop.x(), ov._crop.y(), ov._crop.width(), ov._crop.height()) == \
        (500 - 17, 400 - 17, 35, 35)
    assert ov._crop_label.isHidden()


def test_crop_preview_follows_the_element_box_when_element_matched():
    ov = _overlay()
    ov._hit = {"rect": (440, 380, 560, 420), "label": '',
               "element": True, "x": 500, "y": 400}
    ov._paint()
    assert (ov._crop.x(), ov._crop.y(), ov._crop.width(), ov._crop.height()) == \
        (440, 380, 120, 40)


def test_paint_captions_the_crop_while_the_visual_marker_is_held():
    """Holding right Ctrl previews the legacy patch (a plain right-Ctrl click);
    a DRAG draws its own box instead - see the crop-provider test below."""
    ov = _overlay()
    ov._hit = {"rect": (440, 380, 560, 420), "label": '',
               "element": True, "x": 500, "y": 400}
    ov.set_visual_provider(lambda: True)
    ov._paint()
    # The element bbox is ignored for a visual click: the 35px patch wins.
    assert (ov._crop.x(), ov._crop.y(), ov._crop.width(), ov._crop.height()) == \
        (500 - 17, 400 - 17, 35, 35)
    assert not ov._crop_label.isHidden()
    assert ov._crop_label.text() == "visual match 35x35"


def test_paint_draws_the_hand_drawn_crop_box_while_the_button_is_held():
    """A right-Ctrl drag DEFINES the template, so the box must stay visible
    while the button is down - every other mark still hides."""
    ov = _overlay()
    ov._hit = {"rect": (100, 200, 300, 260), "label": 'Button  "OK"',
               "element": True, "x": 200, "y": 230}
    ov.set_crop_provider(lambda: (400, 300, 120, 40))
    ov._mouse_down.set()
    ov._paint()
    assert ov._box.isHidden() and ov._label.isHidden() and ov._cheat.isHidden()
    assert (ov._crop.x(), ov._crop.y(), ov._crop.width(), ov._crop.height()) == \
        (400, 300, 120, 40)
    assert ov._crop_label.text() == "visual box 120x40"


def test_crop_box_is_drawn_in_the_element_outline_color():
    """The template-crop box marks a REGION of the same scene the element
    outline marks, so it carries the same accent - never a second palette."""
    def _color(qss):
        return [tok for tok in qss.split() if tok.startswith("#")]

    assert _color(_BOX_QSS) == _color(_CROP_QSS)
    assert "dashed" in _CROP_QSS          # still reads as a region, not an element


def test_cheat_sheet_ducks_away_when_the_cursor_comes_near():
    """The cheat sheet sits top-right over the user's work: it must hide as the
    cursor approaches and come back once the cursor leaves."""
    ov = _overlay()
    ov._cheat.move(1700, 12)
    ov._cheat.resize(200, 200)
    ov._cheat.show()
    ov._hit = {"rect": (100, 200, 300, 260), "label": '',
               "element": True, "x": 1800, "y": 60}
    ov._paint()
    assert ov._cheat.isHidden()

    ov._hit = {"rect": (100, 200, 300, 260), "label": '',
              "element": True, "x": 400, "y": 600}
    ov._paint()
    assert not ov._cheat.isHidden()


def test_cheat_sheet_stays_when_the_cursor_position_is_unknown():
    ov = _overlay()
    ov._cheat.show()
    ov._hit = {"rect": (100, 200, 300, 260), "label": ''}
    ov._paint()
    assert not ov._cheat.isHidden()


def test_paint_stops_the_overlay_when_the_stop_event_is_set():
    ov = _overlay()
    ov.show()
    assert not ov.isHidden()

    ov._stop.set()
    ov._paint()
    assert ov.isHidden()


def test_element_at_returns_a_rect_or_none():
    """Smoke test: UIA is optional, but when it answers it must be a real box."""
    hit = element_at(10, 10)
    if hit is None:
        return  # UIA unavailable on this machine - reticle fallback covers it
    l, t, r, b = hit["rect"]
    assert r > l and b > t
    assert isinstance(hit["label"], str)
