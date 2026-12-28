"""Tests for the orange EXECUTION overlay (desktop PyQt + in-page web).

Load-bearing behaviours pinned here:
* the desktop overlay's shared feed (player.execution_overlay_bus) round-trips
  action / trail / clicks and resets between runs;
* the desktop overlay converts PHYSICAL UIA/pyautogui points into the LOGICAL
  widget space (1/dpr) and refreshes its banner from the feed each tick;
* the desktop overlay self-terminates from the shared stop_event;
* the web overlay payload exposes the hooks the replay engine calls, is gated
  on its own sessionStorage key, and the mark script reuses the shadow-piercing
  deep search.
"""
import json
import os
import shutil
import subprocess
import threading
import time
from pathlib import Path

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt5.QtCore import QPoint
from PyQt5.QtGui import QColor
from PyQt5.QtWidgets import QApplication

_app = QApplication.instance() or QApplication([])

from NGUI.widgets.execution_overlay import ExecutionOverlay  # noqa: E402
from player.execution_overlay_bus import bus  # noqa: E402
from player.web.exec_overlay import (  # noqa: E402
    JS_EXEC_MARK,
    _STORAGE_KEY,
    _payload,
)


# --------------------------------------------------------------- desktop feed

def test_bus_round_trips_action_trail_clicks_and_target():
    bus.reset()
    bus.set_action("3: click")
    bus.set_target(11, 22)
    bus.add_trail(10, 20)
    bus.add_click(11, 22)
    snap = bus.snapshot()
    assert snap["action"] == "3: click"
    assert tuple(snap["target"][:2]) == (11, 22)
    assert (10, 20) == tuple(snap["trail"][0][:2])
    assert (11, 22) == tuple(snap["clicks"][0][:2])
    # a click also extends the trail
    assert tuple(snap["trail"][-1][:2]) == (11, 22)
    bus.reset()
    assert bus.snapshot() == {"action": "", "thinking": False, "target": None,
                            "trail": [], "clicks": []}


def _overlay():
    ov = ExecutionOverlay(threading.Event())
    ov.setGeometry(0, 0, 1920, 1080)
    return ov


def test_desktop_overlay_scales_physical_points_into_logical_space():
    """pyautogui/UIA report physical pixels; the widget is laid out in logical
    ones, so marks must be divided by devicePixelRatio (2.0 here)."""
    ov = _overlay()
    ov._dpr = 2.0
    assert ov._local(200, 400) == (100, 200)


def test_bubble_is_one_step_row_with_no_second_line():
    """The bubble carries ONE line - the step the replay is on.  The action
    banner above it read as a second, competing status."""
    ov = _overlay()
    assert not hasattr(ov, "_banner")
    assert ov._bubble.layout().count() == 1
    bus.reset()
    bus.set_action("7: type_string")
    ov._tick()
    assert ov._bubble.layout().itemAt(0).widget() is ov._log_line
    bus.reset()


def test_bubble_goes_away_with_its_only_row():
    """With nothing to say the bubble would be an empty box riding the pointer."""
    ov = _overlay()
    ov._bubble.show()
    ov._tick()
    assert ov._bubble.isHidden()

    now = time.time()
    _log(ov, now, message="Moved to (120, 300)")
    ov._pump_log(now)
    ov._tick()
    assert not ov._log_line.isHidden() and not ov._bubble.isHidden()


def test_bubble_wears_the_overlay_palette_with_a_red_fill():
    """Orange BORDER from the marks (boxes / trail), fill in the CURSOR's red,
    lighter orange text.  The fill is the point: a thin orange outline alone
    vanished on white pages, so the bubble needs an obscure slab behind it."""
    import re
    import NGUI.widgets.execution_overlay as eo
    from NGUI.widgets.agent_dot import DOT_EXECUTE_COLOR

    match = re.search(r"rgba\((\d+),(\d+),(\d+),([\d.]+)\)", eo._BUBBLE_BG)
    fill = tuple(int(match.group(i)) for i in (1, 2, 3))
    # The custom arrow's red, not a second red invented for the bubble.
    assert fill == eo._CURSOR_RED
    assert "#%02x%02x%02x" % fill == DOT_EXECUTE_COLOR.lower()
    # Opaque enough to read over white: a faint wash is what washed out.
    assert 0.7 <= float(match.group(4)) < 1.0

    border = re.search(r"rgba\((\d+),(\d+),(\d+),", eo._BUBBLE_BORDER)
    assert tuple(int(border.group(i)) for i in (1, 2, 3)) != fill   # border, not slab

    text = QColor(eo._BUBBLE_TEXT)
    assert text.red() > text.green() > text.blue()      # a lighter orange
    assert text.red() == 255 and text.value() > 150     # lighter, not brown

    # An INFO step is painted in that lighter orange, never the cyan accent.
    ov = _overlay()
    now = time.time()
    _log(ov, now, message="Moved to (120, 300)")
    ov._pump_log(now)
    ov._apply_log_alpha(now + eo._LOG_FADE_S + 1.0)
    assert "rgba(%d,%d,%d," % (text.red(), text.green(), text.blue()) \
        in ov._log_line.styleSheet()


def test_the_one_row_says_thinking_between_actions():
    """A node that only reasons reports no step, so the SAME row says it is
    thinking - with its dots ticking.  No second bubble, no cursor spinner."""
    import NGUI.widgets.execution_overlay as eo

    ov = _overlay()
    now = time.time()
    ov._snap = {"action": "", "thinking": True, "trail": [], "clicks": []}

    ov._pump_log(now)
    assert not ov._log_line.isHidden()
    assert ov._log_line.text() == "thinking ."
    ov._pump_log(now + eo._THINK_STEP_S)
    assert ov._log_line.text() == "thinking .."
    ov._pump_log(now + 2 * eo._THINK_STEP_S)
    assert ov._log_line.text() == "thinking ..."
    ov._pump_log(now + 3 * eo._THINK_STEP_S)
    assert ov._log_line.text() == "thinking .."     # and back down again

    # It is the row the steps use - the bubble grows no second line for it.
    assert ov._bubble.layout().count() == 1
    assert ov._bubble.layout().itemAt(0).widget() is ov._log_line


def test_a_step_replaces_the_thinking_row_and_clears_when_acting_stops():
    import NGUI.widgets.execution_overlay as eo

    ov = _overlay()
    now = time.time()
    ov._snap = {"action": "", "thinking": True, "trail": [], "clicks": []}
    ov._pump_log(now)
    assert ov._log_line.text().startswith("thinking")

    _log(ov, now + 0.01, message="Moved to (120, 300)")
    ov._pump_log(now + 0.01)
    assert ov._log_line.text().endswith("moving")     # the step takes the row
    assert not ov._log_thinking

    # The step keeps the row for its TTL; once it ages out the row speaks
    # again rather than going blank.
    ov._pump_log(now + 0.02)
    assert ov._log_line.text().endswith("moving")
    ov._pump_log(now + eo._LOG_TTL + 0.05)
    assert ov._log_line.text().startswith("thinking")

    # Acting again (a screen read): the word is stale, so it goes.
    ov._snap = {"action": "", "thinking": False, "trail": [], "clicks": []}
    ov._pump_log(now + 0.03)
    assert ov._log_line.isHidden()


def test_thinking_alone_keeps_the_overlay_on_screen():
    """The bubble is the whole feedback while a node reasons: the window must
    stay up (and off-screen only for the screen reads themselves)."""
    ov = _overlay()
    now = time.time()
    ov._snap = {"action": "", "thinking": True, "trail": [], "clicks": []}
    assert ov._has_content(now)
    ov._snap = {"action": "", "thinking": False, "trail": [], "clicks": []}
    assert not ov._has_content(now)


def test_desktop_overlay_paints_trail_clicks_and_element_box():
    """Exercise the QPainter path for real - a bad draw call (wrong overload)
    would raise here rather than at runtime."""
    ov = _overlay()
    now = time.time()
    ov._snap = {
        "action": "2: click",
        "trail": [(10, 10, now), (200, 120, now), (400, 300, now)],
        "clicks": [(400, 300, now)],
    }
    ov._hit = {"rect": (380, 280, 460, 340), "label": 'button  "Go"',
               "ts": now}
    ov.show()
    pixmap = ov.grab()          # triggers paintEvent
    assert not pixmap.isNull()
    ov._kill.set()


def test_hit_loop_releases_the_lock_before_uia():
    """Regression: the worker must NOT hold _hit_lock across the UIA hit-test.

    UIA can block - over our own full-desktop overlay window it waits on this
    process's UI thread - so calling element_at INSIDE the lock deadlocked
    paintEvent (same lock): the app froze the instant a chain started.  Here the
    fake hit-test asserts the lock is free when it runs.  The loop is driven by
    the feed's target point, never by the live cursor."""
    import NGUI.widgets.execution_overlay as eo

    ov = _overlay()
    free_during = {"ok": True}

    def fake_element_at(x, y):
        got = ov._hit_lock.acquire(blocking=False)
        if got:
            ov._hit_lock.release()
        else:
            free_during["ok"] = False
        ov._stop.set()          # exit the worker loop after this iteration
        return None

    bus.reset()
    bus.set_target(5, 5)
    original_element_at = eo.element_at
    eo.element_at = fake_element_at
    try:
        ov._hit_loop()          # runs one iteration, then stops
    finally:
        eo.element_at = original_element_at
        bus.reset()
    assert free_during["ok"], "UIA ran while _hit_lock was held"


def test_capture_hook_takes_the_overlay_off_screen():
    """The replay must never capture its own decoration: the overlay registers a
    blocking hook and hides when the feed asks for a screen read, then stays off
    briefly so a burst of reads does not blink it back on."""
    ov = _overlay()
    bus.reset()
    assert bus.capture_hook == ov.hide_for_capture
    ov.show()
    assert not ov.isHidden()

    bus.hide_overlay_for_capture()          # same thread here -> hides directly
    assert ov.isHidden()
    assert ov._hidden_until > time.time()   # stays off for the read window

    ov.stop()
    assert bus.capture_hook is None         # never called on a dead overlay


def test_content_gate_only_occupies_the_screen_while_something_is_drawn():
    """The full-screen window must exist ONLY while there is something to show,
    so a web-only stretch (or a web-only chain) never gets a flickering window."""
    ov = _overlay()
    now = time.time()
    ov._hit = None
    ov._snap = {"action": "", "target": None,
                "trail": [(1, 1, now)], "clicks": []}
    assert ov._has_content(now)                       # fresh trail
    ov._snap["trail"] = [(1, 1, now - 99)]
    assert not ov._has_content(now)                    # aged out
    ov._snap["trail"] = []
    ov._snap["clicks"] = [(2, 2, now)]
    assert ov._has_content(now)                       # fresh click ring
    ov._snap["clicks"] = []
    ov._hit = {"rect": (0, 0, 10, 10), "label": "", "ts": now}
    assert ov._has_content(now)                       # fresh target box
    ov._hit["ts"] = now - 99
    assert not ov._has_content(now)


def test_desktop_overlay_self_stops_on_the_stop_event():
    ov = _overlay()
    ov.show()
    assert not ov.isHidden()
    ov._stop.set()
    ov._tick()
    assert ov.isHidden()
    ov._kill.set()


# ------------------------------------------------- log rides the EXECUTING bubble

def _log(ov, when, level="INFO", component="player", message="x"):
    """Append a record at a controlled timestamp, summarised as the handler does."""
    import NGUI.widgets.execution_overlay as eo

    summary = eo.summarize_log(level, message)
    if summary is not None:
        ov._log_handler._buf.append((when, level, component, summary))


def test_generic_log_lines_are_stripped_to_a_step_label():
    """The row is a status line: a raw record becomes the ONE step it
    represents, and chatter that means nothing at a glance is dropped."""
    import NGUI.widgets.execution_overlay as eo

    s = eo.summarize_log
    assert s("INFO", "Attempting match with: pyautogui_image") == \
        "searching · pyautogui_image"
    assert s("INFO", "Clicked (left) at (120, 300)") == "click · left"
    assert s("INFO", "Double-clicked (left) at (120, 300)") == "double-click · left"
    assert s("INFO", "Typing text with batch_size=5, batch_delay=0.01") == "typing…"
    assert s("INFO", "Typed text (14 chars) using optimized batching") == \
        "typed 14 chars"
    assert s("INFO", "Started drag at (10, 20)") == "dragging"
    assert s("INFO", "Loop 2/5") == "iteration 2/5"
    assert s("INFO", "Repeating set: action 3 -> row 'item-7'") == "row item-7"
    assert s("INFO", "EXECUTING NODE: input_3 (Type: input)") == "node input_3 (input)"

    # Chatter with no meaning at a glance is dropped outright.
    assert s("INFO", "Waiting 0.35s after click before typing") is None
    assert s("INFO", "Sequence loaded and cached: 42 actions from x.json") is None
    assert s("DEBUG", "Random delay: 0.12s") is None

    # A failure always survives (elided) - silence would be worse.
    assert s("ERROR", "boom") == "boom"
    assert s("WARNING", "Node n1 FAILED execution. Stopping workflow.") == \
        "Node n1 FAILED execution"          # first clause, not the whole line
    assert s("WARNING", "Skipping conn ci1 \u2014 source port gone") == \
        "Skipping conn ci1"
    assert len(s("WARNING", "w" * 400)) == eo._SUMMARY_SHORT + 1

    # Engine bookkeeping never reaches the row, whatever its level.
    assert s("WARNING", "[CTX] node ctx turn query from (none): ''") is None
    assert s("WARNING", "on_event is deprecated, use lifespan handlers") is None
    assert s("WARNING", "Task 13: clear_on_finish node ctx \u2014 0 rows deleted") is None


def test_overlay_handler_drops_noise_and_takes_typed_text_from_extra():
    """The typed text is display-only: it rides in ``extra`` so it never reaches
    the log file, and plain DEBUG chatter never reaches the row."""
    import logging as logging_mod

    ov = _overlay()
    handler = ov._log_handler
    handler._buf.clear()

    def _record(msg, level=logging_mod.INFO, **extra):
        rec = logging_mod.LogRecord("player.action_handlers", level,
                                    __file__, 1, msg, None, None)
        for key, value in extra.items():
            setattr(rec, key, value)
        return rec

    handler.handle(_record("Random delay: 0.12s", logging_mod.DEBUG))  # noise
    handler.handle(_record("Moved to (10, 20)"))                       # summarised
    handler.handle(_record('typing "hello"', logging_mod.DEBUG, overlay='typing "hello"'))
    assert [entry[3] for entry in handler.recent(10)] == ["moving", 'typing "hello"']


def test_real_logger_record_with_extra_reaches_the_row():
    """End to end: the replay's ``logger.debug(..., extra={'overlay': ...})``
    becomes the row's line, while plain records are summarised or ignored."""
    import logging as logging_mod

    ov = _overlay()
    handler = ov._log_handler
    handler._buf.clear()

    probe = logging_mod.getLogger("LoOper.player.action_handlers.probe")
    probe.handlers = [handler]          # keeps the app's log file out of it
    probe.propagate = False
    probe.setLevel(logging_mod.DEBUG)
    try:
        probe.info("Attempting match with: ocr")
        probe.debug("Random delay: 0.1s")
        probe.debug("Typing text (overlay preview carries the text)",
                    extra={"overlay": 'typing "hello"'})
    finally:
        probe.handlers = []
    assert [entry[3] for entry in handler.recent(10)] == [
        "searching · ocr", 'typing "hello"']


def _alpha(qss):
    import re
    return int(re.search(r"rgba\(\d+,\d+,\d+,(\d+)\)", qss).group(1))


def test_log_rides_one_row_inside_the_executing_bubble():
    """Log records REPLACE each other on a single row inside the EXECUTING
    bubble - the old column of bubbles covered the work underneath."""
    import NGUI.widgets.execution_overlay as eo

    ov = _overlay()
    assert not hasattr(ov, "_log_panel")        # the bubble stack is gone
    assert ov._log_line.parent() is ov._bubble

    now = time.time()
    _log(ov, now, message="Moved to (1, 2)")
    ov._pump_log(now)
    assert not ov._log_line.isHidden()
    assert "moving" in ov._log_line.text()

    # Too soon: the current line keeps the row (succession, not a stampede).
    _log(ov, now + 0.01, message="Clicked (left) at (3, 4)")
    ov._pump_log(now + 0.02)
    assert "moving" in ov._log_line.text()

    # One cycle later the queued record takes the SAME row over.
    ov._pump_log(now + eo._LOG_CYCLE_S + 0.05)
    assert "click · left" in ov._log_line.text()
    assert "moving" not in ov._log_line.text()


def test_log_row_is_one_elided_line_and_never_grows():
    import NGUI.widgets.execution_overlay as eo

    ov = _overlay()
    now = time.time()
    _log(ov, now, level="WARNING", message="y" * 400 + "\nsecond line")
    ov._pump_log(now)
    text = ov._log_line.text()
    assert "\n" not in text                   # one line
    assert text.endswith("\u2026")              # elided to the row width
    assert ov._log_line.width() <= eo._LOG_LINE_W   # hugs the text, never wider

    # More traffic rewrites that row: the bubble never grows a second row.
    height = ov._bubble.height()
    for i in range(5):
        _log(ov, now + 1 + i, level="WARNING", message="z" * 400 + str(i))
        ov._pump_log(now + 1 + i)
    assert ov._bubble.height() == height


def test_log_row_never_lags_far_behind_a_chatty_chain():
    """Twelve records in one burst must not queue up a ~3 s backlog on a row
    that only shows one line: the row tracks the newest record and lands on
    it fast, dropping the history in between."""
    import NGUI.widgets.execution_overlay as eo

    ov = _overlay()
    now = time.time()
    _log(ov, now, message="Loop 1/5")
    ov._pump_log(now)

    for i in range(12):
        _log(ov, now + 0.01, message="Simulating scroll: total_delta=%d, steps=3" % i)
    ov._pump_log(now + 0.01)
    assert len(ov._log_queue) <= eo._LOG_PENDING   # history, not a backlog

    # Three cycle windows later the row carries the LAST record of the burst,
    # not burst 2 of 12 (a per-line backlog would still be four lines behind).
    for step in range(1, 4):
        ov._pump_log(now + 0.01 + step * (eo._LOG_CYCLE_S + 0.01))
    assert ov._log_line.text().endswith("scroll 11")


def test_lagging_row_yields_to_the_newest_line_at_once():
    """A line that has fallen behind the execution must not hold the row for a
    full cycle - the chain has moved on."""
    import NGUI.widgets.execution_overlay as eo

    ov = _overlay()
    now = time.time()
    _log(ov, now, message="Moving mouse to (1, 2)")
    ov._pump_log(now)
    assert "moving" in ov._log_line.text()

    _log(ov, now + eo._LOG_STALE_S + 0.05, message="Clicked (left) at (3, 4)")
    ov._pump_log(now + eo._LOG_STALE_S + 0.05)
    assert "click · left" in ov._log_line.text()


def test_a_repeated_step_does_not_restart_the_row():
    """A chain loop re-logs the same step (and one node is logged by two
    loggers): the row keeps the text it already shows instead of re-fading the
    identical line, and the repeat keeps it alive."""
    import NGUI.widgets.execution_overlay as eo

    ov = _overlay()
    now = time.time()
    _log(ov, now, message="Loop 1/5")
    ov._pump_log(now)
    ov._pump_log(now + eo._LOG_FADE_S + 0.01)
    assert _alpha(ov._log_line.styleSheet()) == 255

    _log(ov, now + 1.0, message="Loop 1/5")
    ov._pump_log(now + 1.0)
    assert "iteration 1/5" in ov._log_line.text()
    assert _alpha(ov._log_line.styleSheet()) == 255      # no re-fade

    # The repeat pushed the row's life out, so it is still up near the TTL.
    ov._pump_log(now + 1.0 + eo._LOG_TTL - 1.0)
    assert not ov._log_line.isHidden()


def test_log_row_fades_in_with_its_level_colour():
    import NGUI.widgets.execution_overlay as eo
    from NGUI.constants import DANGER_COLOR

    ov = _overlay()
    now = time.time()
    _log(ov, now, level="ERROR", message="boom")
    ov._pump_log(now)
    assert _alpha(ov._log_line.styleSheet()) == 0      # fades in
    assert QColor(DANGER_COLOR).red() in _rgb(ov._log_line.styleSheet())

    ov._pump_log(now + eo._LOG_FADE_S + 0.01)          # faded in by now
    assert _alpha(ov._log_line.styleSheet()) == 255

    # Silence collapses the bubble back to the EXECUTING row alone.
    ov._pump_log(now + eo._LOG_TTL + 1)
    assert ov._log_line.isHidden()


def _rgb(qss):
    import re
    return tuple(int(v) for v in
                 re.search(r"rgba\((\d+),(\d+),(\d+),", qss).groups())


# ------------------------------------------------- bubble rides beside the pointer

def test_bubble_sits_below_right_of_the_pointer():
    import NGUI.widgets.execution_overlay as eo

    ov = _overlay()
    assert ov._bubble_pos((300, 200), (200, 50), (1920, 1080)) == \
        (300 + eo._GAP, 200 + eo._GAP)


def test_bubble_flips_left_and_above_at_the_screen_edges():
    """The bubble must stay fully on screen and never hide under the pointer:
    at the bottom-right it flips to the pointer's other side."""
    import NGUI.widgets.execution_overlay as eo

    ov = _overlay()
    x, y = ov._bubble_pos((1900, 1070), (200, 50), (1920, 1080))
    assert x == 1900 - 200 - eo._GAP      # left of the pointer
    assert y == 1070 - 50 - eo._GAP       # above the pointer
    assert x + 200 <= 1920 and y + 50 <= 1080


def test_bubble_never_leaves_the_screen_area():
    import NGUI.widgets.execution_overlay as eo

    ov = _overlay()
    x, y = ov._bubble_pos((2, 2), (400, 50), (420, 60))
    assert 0 <= x <= 420 - 400 and 0 <= y <= 60 - 50
    assert x >= eo._EDGE and y >= eo._EDGE


def test_follower_eases_the_bubble_toward_the_pointer():
    """It trails the pointer instead of teleporting: one tick covers part of
    the distance, never the whole gap, and it keeps closing in."""
    import NGUI.widgets.execution_overlay as eo

    class _Cursor:
        @staticmethod
        def pos():
            return QPoint(400, 300)

    ov = _overlay()
    ov._bubble.resize(200, 50)
    ov._bubble.move(12, 12)
    ov._bubble.show()
    original = eo.QCursor
    eo.QCursor = _Cursor
    try:
        ov._follow_cursor()
        first = (ov._bubble.x(), ov._bubble.y())
        assert 12 < first[0] < 400 and 12 < first[1] < 300
        for _ in range(40):
            ov._follow_cursor()
    finally:
        eo.QCursor = original
    assert abs(ov._bubble.x() - (400 + eo._GAP)) <= 2
    assert abs(ov._bubble.y() - (300 + eo._GAP)) <= 2


def test_reappearing_bubble_snaps_beside_the_pointer():
    """After a capture-hide the bubble reappears AT the pointer - easing in
    from its stale spot is what made it read as stuck in a corner."""
    import NGUI.widgets.execution_overlay as eo

    class _Cursor:
        @staticmethod
        def pos():
            return QPoint(700, 400)

    ov = _overlay()
    ov._bubble.resize(200, 50)
    ov._bubble.move(12, 12)
    original = eo.QCursor
    eo.QCursor = _Cursor
    try:
        ov._follow_cursor(snap=True)
    finally:
        eo.QCursor = original
    assert (ov._bubble.x(), ov._bubble.y()) == (700 + eo._GAP, 400 + eo._GAP)


# ---------------------------------------------------------------- web overlay

def test_start_playback_delayed_does_not_shadow_threading():
    """Regression: `start_playback_delayed` creates the overlay's stop Event with
    the module-level `threading` BEFORE a nested `import threading` sits further
    down.  A nested import makes `threading` LOCAL to the whole function, so that
    line raised UnboundLocalError and PyQt aborted the app the instant a chain
    started (the log stopped at 'Starting direct chain execution' and left
    orphaned subprocesses behind)."""
    import ast
    import pathlib

    src = pathlib.Path(__file__).resolve().parents[1] / "NGUI" / "main_window.py"
    tree = ast.parse(src.read_text(encoding="utf-8"))
    fn = next(
        (n for n in ast.walk(tree)
         if isinstance(n, ast.FunctionDef) and n.name == "start_playback_delayed"),
        None,
    )
    assert fn is not None, "start_playback_delayed moved/renamed - update this test"
    shadowing = [
        n for n in ast.walk(fn)
        if isinstance(n, ast.Import) and any(a.name == "threading" for a in n.names)
    ]
    assert not shadowing, (
        "nested `import threading` shadows the module global, so the overlay's "
        "threading.Event() raises UnboundLocalError and aborts the app"
    )


def test_web_overlay_payload_exposes_the_engine_hooks():
    js = _payload()
    assert js, "exec_overlay.js must be present next to the helper"
    for hook in ("window.__wvpExecMark", "window.__wvpExecOn", "window.__wvpExecOff"):
        assert hook in js
    assert _STORAGE_KEY in js
    assert "255,140,0" in js  # orange


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_web_overlay_payload_is_idempotent_per_document():
    """enable() re-evaluates the payload in the CURRENT document on every pass -
    engine.run() calls it once per replay pass - and re-registers it via CDP.
    A second evaluation must therefore append NOTHING: stacked canvases/banners
    at the same fixed position are what made the playback overlay look like it
    never cleared the previous frame."""
    harness = Path(__file__).parent / "js" / "exec_overlay_idempotent_harness.js"
    proc = subprocess.run(
        ["node", str(harness)], capture_output=True, text=True, timeout=60,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    data = json.loads(proc.stdout.strip().splitlines()[-1])
    assert data["afterFirst"] == 2     # one canvas + one banner
    assert data["afterSecond"] == 2    # a re-evaluation appended nothing
    assert data["apiOk"] is True and data["onOk"] is True


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_web_overlay_walks_its_own_cursor_to_the_target():
    """The page owns the pointer during a web replay: each mark WALKS the
    in-page cursor onto the element's centre and reports the walk, so the action
    can wait behind it.  Nothing here may reach an OS pointer - that is what
    dragged the user's own mouse across the screen."""
    harness = Path(__file__).parent / "js" / "exec_overlay_cursor_harness.js"
    proc = subprocess.run(
        ["node", str(harness)], capture_output=True, text=True, timeout=60,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    data = json.loads(proc.stdout.strip().splitlines()[-1])
    assert 180 <= data["first_walk_ms"] <= 550
    assert 180 <= data["second_walk_ms"] <= 550
    assert data["parked"] == [500, 310]     # walked onto the second target
    assert data["trail_strokes"] > 0        # and left a trail on the way


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_web_cursor_turns_its_tip_into_the_direction_of_travel():
    """The arrow points where it is GOING, in real time, about its tip: a fixed
    orientation rode the drawn trail as a sticker instead of following it."""
    harness = Path(__file__).parent / "js" / "cursor_heading_harness.js"
    proc = subprocess.run(
        ["node", str(harness)], capture_output=True, text=True, timeout=60,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    data = json.loads(proc.stdout.strip().splitlines()[-1])
    assert data["frames"] >= 5            # turned on every walked frame
    assert data["ok"] is True, data.get("failures")


def test_web_cursor_is_the_apps_own_red_arrow():
    """The in-page cursor is the APP'S head, not the platform pointer: same
    4-point polygon and same red as the desktop arrow (agent_dot), so a web
    sequence shows the one cursor the user knows.  Nothing white/PLATFORM."""
    from NGUI.widgets import agent_dot

    js = _payload()
    pts = "[" + ", ".join("[%g, %g]" % (x, y) for (x, y) in agent_dot._ARROW) + "]"
    assert pts in js                              # the same head, point for point
    assert "%02x%02x%02x" % (239, 68, 68) == agent_dot.DOT_EXECUTE_COLOR.lstrip("#")
    assert "239,68,68" in js                      # ... and its executing red
    assert "createLinearGradient" in js            # the desktop's tip->base fill
    assert "rgba(255,255,255" not in js            # never a white platform arrow


def test_web_mark_script_reuses_the_deep_search():
    assert "__wvpDeepFindAny" in JS_EXEC_MARK       # shadow-piercing resolve
    assert "__wvpExecMark" in JS_EXEC_MARK          # hands the rect to the overlay
    assert "getBoundingClientRect" in JS_EXEC_MARK


def test_web_overlay_puts_the_action_beside_the_tag():
    """The web overlay's action rides BESIDE the EXECUTING tag on ONE line -
    stacking it underneath made the current question read as detached."""
    js = _payload()
    assert "EXECUTING" in js
    assert "'EXECUTING\\n'" not in js          # no longer stacked
    assert "white-space:nowrap" in js          # a single line
