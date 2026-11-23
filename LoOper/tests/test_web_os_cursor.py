"""Self-checks for pointer movement and the ONE element it aims at.

A web sequence shows the SAME cursor a desktop one does: the real pointer,
carrying the app's arrow, glides to the point the action is about to hit while
the page's own pointer travels the same motion (trusted CDP moves).  A page-only
cursor would be a second, foreign arrow inside the browser window.

The overlay box and the walked cursor must also describe the element the action
ACTUALLY hits: a recorded css that now also matches a sibling (a "Back" button
where "Next" used to sit) must not aim at that lookalike.
"""
import math
import sys
import types

import pytest

from player import human_cursor
from player.web import actions as web_actions
from player.web import engine as web_engine
from player.web import exec_overlay
from player.web import human_pointer
from player.web.events import Event, Locator


class _FakePyAutoGUI(types.ModuleType):
    def __init__(self):
        super().__init__("pyautogui")
        self.moves = []
        self.easeOutQuad = object()
        self.easeInOutQuad = object()

    def size(self):
        return (1920, 1080)

    def position(self):
        return (100, 100)

    def moveTo(self, x, y, **kwargs):
        self.moves.append((round(x), round(y)))


def _driver(reply):
    class _Driver:
        def execute_script(self, *args):
            return reply

    return _Driver()


def test_glide_walks_a_midpoint_then_the_target(monkeypatch):
    fake = _FakePyAutoGUI()
    monkeypatch.setitem(sys.modules, "pyautogui", fake)
    monkeypatch.delenv("LOOPER_OS_CURSOR", raising=False)
    human_cursor.glide_os_cursor(900, 700)
    assert fake.moves[-1] == (900, 700)
    assert len(fake.moves) >= 2  # a mid path point, not a straight jump


def test_the_glide_path_is_one_continuous_curve():
    """Two eased legs met at a midpoint with opposite ease curves: the pointer
    nearly stopped and came out in a new direction, which the arrow had to turn
    on the spot.  One cubic has continuous curvature."""
    start, end = (100, 400), (900, 120)
    points = human_cursor.glide_path(start, end)
    assert points[-1] == end
    assert len(points) >= 12

    prev = math.atan2(points[0][1] - start[1], points[0][0] - start[0])
    worst = 0.0
    for a, b in zip(points, points[1:]):
        angle = math.atan2(b[1] - a[1], b[0] - a[0])
        worst = max(worst, abs(math.atan2(math.sin(angle - prev),
                                         math.cos(angle - prev))))
        prev = angle
    assert worst < math.radians(20)      # a corner would be far larger


def test_the_glide_is_walked_live_not_burst(monkeypatch):
    """The arrow polls the pointer at ~60 Hz, so a path delivered in a burst
    only ever shows it two samples.  The walk is paced over the travel time."""
    fake = _FakePyAutoGUI()
    monkeypatch.setitem(sys.modules, "pyautogui", fake)
    monkeypatch.delenv("LOOPER_OS_CURSOR", raising=False)

    class _Clock:
        def __init__(self):
            self.slept = []

        def sleep(self, seconds):
            self.slept.append(seconds)

        def perf_counter(self):
            return sum(self.slept)     # a clock that only advances by sleeping

    clock = _Clock()
    monkeypatch.setattr(human_cursor, "time", clock)
    human_cursor.glide_os_cursor(900, 700)

    assert len(fake.moves) > 20                     # a curve, not two hops
    assert len(clock.slept) == len(fake.moves)      # every point paced
    assert sum(clock.slept) == pytest.approx(
        human_cursor.duration_for(math.hypot(800, 600)), rel=0.01)


def test_glide_is_parked_by_the_env_switch(monkeypatch):
    fake = _FakePyAutoGUI()
    monkeypatch.setitem(sys.modules, "pyautogui", fake)
    monkeypatch.setenv("LOOPER_OS_CURSOR", "off")
    human_cursor.glide_os_cursor(900, 700)
    assert fake.moves == []


def test_glide_never_clamps_a_negative_screen_point(monkeypatch):
    """A monitor placed LEFT of the primary has negative coordinates; clamping
    to the primary screen put the pointer on the wrong display (measured:
    -748 landed on x=0)."""
    fake = _FakePyAutoGUI()
    monkeypatch.setitem(sys.modules, "pyautogui", fake)
    monkeypatch.delenv("LOOPER_OS_CURSOR", raising=False)
    human_cursor.glide_os_cursor(-748, 405)
    assert fake.moves[-1] == (-748, 405)


def test_geometry_reply_maps_to_overlay_box_and_screen_point():
    reply = web_actions._geometry_reply([10.0, 20.0, 30.0, 40.0, 100.0, 200.0, 2.0])
    assert reply["rect"] == [10.0, 20.0, 30.0, 40.0]
    # center (25, 40) + client origin (100, 200), scaled by dpr 2
    assert reply["point"] == (250.0, 480.0)


def test_target_geometry_uses_recorded_screen_position_for_chrome():
    chrome = Event(type="chrome", ts=0, action="chrome_click",
                   context={"screen_x": 15, "screen_y": 25})
    assert web_actions.target_geometry(_driver(None), chrome) == {
        "rect": None, "point": (15.0, 25.0)}


def test_target_geometry_without_a_locator_is_none():
    assert web_actions.target_geometry(_driver(None), Event(type="navigate", ts=0)) is None


def test_a_web_recording_announces_itself_for_the_arrow(monkeypatch):
    """Recording owns no desktop overlay either, so it says so on the bus for the
    whole session and clears it on the way out - even when recording fails."""
    from player.execution_overlay_bus import bus
    from player.web import recorder as web_recorder
    from player.web import session as web_session

    class _Driver:
        current_url = "about:blank"

    def _no_hook(**kwargs):
        raise RuntimeError("hooks unavailable in this test")

    monkeypatch.setattr(web_recorder, "_payload", lambda: "")
    monkeypatch.setattr(web_session, "ensure_workbench_session",
                        lambda chain_key=None: _Driver())
    monkeypatch.setattr(web_session, "release_workbench", lambda d: None)
    monkeypatch.setattr(web_session, "_enumerate_top_windows", lambda: [])
    monkeypatch.setattr(web_session, "_match_session_window", lambda d, w: None)
    monkeypatch.setattr(web_recorder, "_install_global_esc_listener",
                        lambda stop: None)
    monkeypatch.setattr(web_recorder, "ChromeKeyHook", _no_hook)
    monkeypatch.setattr(web_recorder, "_disable_overlay_all", lambda d: None)

    seen = []

    def _register(driver, payload):
        seen.append(bus.web_recording_active())
        raise RuntimeError("stop the recording here")

    monkeypatch.setattr(web_recorder, "_register_cdp_injection", _register)

    bus.reset()
    with pytest.raises(RuntimeError):
        web_recorder.record_web_session(output="x.json")
    assert seen == [True]                     # announced while recording
    assert bus.web_recording_active() is False   # released even on failure


def test_page_point_inverts_screen_point():
    """The walk has to know where the pointer already is: without it the page's
    first move starts at the origin and the trail is dragged in from the corner."""
    geom = {"rect": [10.0, 20.0, 30.0, 40.0], "point": (250.0, 480.0),
            "dpr": 2.0}
    for page in ((10.0, 20.0), (25.0, 40.0), (40.0, 60.0)):
        screen = human_pointer.screen_point(geom, *page)
        back = human_pointer.page_point(geom, *screen)
        assert abs(back[0] - page[0]) < 1e-6
        assert abs(back[1] - page[1]) < 1e-6
    assert human_pointer.page_point(None, 1, 2) is None


def test_web_replay_glides_the_real_cursor_and_walks_the_page_with_it(monkeypatch):
    """The web path shows the user's OWN cursor: the real pointer is walked to
    the aim point (app arrow on it) while the page's pointer travels the same
    motion with trusted CDP moves."""
    moved = []
    monkeypatch.setattr(human_pointer, "glide_os",
                        lambda x, y: moved.append((x, y)))
    walked = []

    def _fake_mark(driver, event, act, geometry=None):
        walked.append((event.type, act, geometry))
        return 0.25

    monkeypatch.setattr(exec_overlay, "mark", _fake_mark)
    travelled = []
    monkeypatch.setattr(human_pointer, "walk_to",
                        lambda d, x, y, duration=None, speed=1.0:
                        travelled.append((x, y, duration, speed)) or duration)
    monkeypatch.setattr("player.web.session.run_headless", lambda: False)
    monkeypatch.setattr(human_cursor, "pointer_position", lambda: (250.0, 480.0))
    converted = []
    monkeypatch.setattr(human_pointer, "page_point",
                        lambda g, x, y: converted.append((x, y)) or (25.0, 40.0))
    seeded = []
    monkeypatch.setattr(human_pointer, "seed_point",
                        lambda d, x, y: seeded.append((x, y)))

    engine = web_engine.ReplayEngine(_driver(None), web_engine.ReplayConfig())
    click = Event(type="click", ts=0,
                  locator=Locator(tag="button", text="Next"))
    geom = {"rect": [10.0, 20.0, 30.0, 40.0], "point": (100.0, 200.0),
            "dpr": 2.0}

    assert engine._glide_to_action(click, geom, "3: click") == 0.25
    assert walked == [("click", "3: click", geom)]
    # The page's pointer starts where the REAL one is (here: the element centre
    # in screen px), not at the page origin.
    assert converted == [(250.0, 480.0)]      # the live pointer was converted
    assert seeded == [(25.0, 40.0)]           # ... and handed to the walk
    # The page pointer travels the SAME motion, paced by the overlay's walk,
    # and lands inside the element (not on its exact centre).
    assert len(travelled) == 1
    aim_x, aim_y, duration, speed = travelled[0]
    assert duration == 0.25 and speed == 1.0
    assert 10.0 < aim_x < 40.0 and 20.0 < aim_y < 60.0
    # And the REAL pointer goes to that same aim point, in pointer units.
    assert len(moved) == 1
    (sx, sy), = moved
    origin_x = 100.0 / 2.0 - (10.0 + 30.0 / 2.0)
    origin_y = 200.0 / 2.0 - (20.0 + 40.0 / 2.0)
    assert abs(sx - (origin_x + aim_x) * 2.0) < 0.001
    assert abs(sy - (origin_y + aim_y) * 2.0) < 0.001

    # Key bursts never walk: they arrive in batches and would read as jitter.
    assert engine._glide_to_action(Event(type="key", ts=0, key="a")) == 0.0
    assert len(walked) == 1
    assert len(travelled) == 1
    assert len(moved) == 1


def test_a_headless_run_never_steals_the_real_pointer(monkeypatch):
    moved = []
    monkeypatch.setattr(human_pointer, "glide_os",
                        lambda x, y: moved.append((x, y)))
    monkeypatch.setattr(exec_overlay, "mark", lambda *a, **k: 0.2)
    monkeypatch.setattr(human_pointer, "walk_to", lambda *a, **k: 0.2)

    engine = web_engine.ReplayEngine(
        _driver(None), web_engine.ReplayConfig(headless=True))
    click = Event(type="click", ts=0, locator=Locator(tag="button", text="Go"))
    engine._glide_to_action(click, {"rect": [10.0, 20.0, 30.0, 40.0],
                                   "point": (100.0, 200.0), "dpr": 2.0})
    assert moved == []


def test_screen_point_converts_the_viewport_box_into_pointer_units():
    geom = {"rect": [100.0, 50.0, 40.0, 20.0], "point": (500.0, 400.0),
            "dpr": 2.0}
    # The element's centre maps back to the reply's own point.
    assert human_pointer.screen_point(geom, 120.0, 60.0) == (500.0, 400.0)
    # ... and a point 10 CSS px inside it lands 10 * dpr physical px away.
    assert human_pointer.screen_point(geom, 130.0, 60.0) == (520.0, 400.0)
    # Browser chrome has no rect: its recorded point IS the screen point.
    assert human_pointer.screen_point({"rect": None, "point": (15.0, 25.0)},
                                      0.0, 0.0) == (15.0, 25.0)
    assert human_pointer.screen_point(None, 1.0, 2.0) is None


def test_overlay_is_told_who_owns_the_cursor():
    """The page draws NO arrow while the real pointer carries the app's one."""
    calls = []

    class _Driver:
        def execute_script(self, script, *args):
            calls.append((script, args))

        def execute_cdp_cmd(self, *args, **kwargs):
            return {}

    exec_overlay.enable(_Driver(), os_cursor=False)
    script, args = calls[-1]
    assert args == (False,)
    assert "__wvpExecOs" in script


def test_page_pointer_travels_a_stepped_path_not_a_jump(monkeypatch):
    """Sites only see what the browser dispatches: one hop to the element is
    what made replay look scripted, so the walk emits many mouseMoved events
    along a curved path (trusted CDP input) and lands exactly on the aim."""
    slept = []
    monkeypatch.setattr(human_pointer.time, "sleep", lambda s: slept.append(s))

    class _CdpDriver:
        def __init__(self):
            self.moves = []

        def execute_cdp_cmd(self, cmd, params):
            assert cmd == "Input.dispatchMouseEvent"
            assert params["type"] == "mouseMoved"
            self.moves.append((params["x"], params["y"]))
            return {}

    driver = _CdpDriver()
    human_pointer.walk_to(driver, 600, 400)
    moves = driver.moves
    assert len(moves) > 10                       # a path, not a jump
    assert moves[-1] == (600, 400)               # and it lands on the aim point
    assert sum(1 for s in slept if s > 0) == len(slept)  # paced, not a burst

    # Curved: at least one step leaves the straight line between the ends.
    (x0, y0), (x1, y1) = moves[0], moves[-1]
    span = max(1.0, ((x1 - x0) ** 2 + (y1 - y0) ** 2) ** 0.5)
    worst = max(abs((y1 - y0) * (x - x0) - (x1 - x0) * (y - y0)) / span
                for x, y in moves)
    assert worst > 1.0

    # The next action starts from where this one left the pointer - never from
    # the page origin (which is what dragged the trail in from the corner).
    before = len(driver.moves)
    human_pointer.walk_to(driver, 640, 430)
    first_x, first_y = driver.moves[before]
    assert abs(first_x - 600) <= 4 and abs(first_y - 400) <= 4
    assert driver.moves[-1] == (640, 430)


def test_page_pointer_walk_is_harmless_without_cdp():
    """A fake driver (or a browser without CDP) must not fail the action."""
    class _NoCdp:
        def execute_cdp_cmd(self, cmd, params):
            raise RuntimeError("no CDP here")

    assert human_pointer.walk_to(_NoCdp(), 100, 100) == 0.0


def test_aim_point_varies_inside_the_element_but_never_leaves_it():
    rect = [100.0, 200.0, 120.0, 40.0]
    points = [human_pointer.aim_point(rect) for _ in range(40)]
    assert all(100.0 < x < 220.0 and 200.0 < y < 240.0 for x, y in points)
    assert len(set(points)) > 1                       # not the same pixel twice
    assert not all((round(x), round(y)) == (160, 220) for x, y in points)

    # Too small to spare pixels: the centre IS the honest aim.
    assert human_pointer.aim_point([0.0, 0.0, 12.0, 12.0]) == (6.0, 6.0)


def test_drag_offsets_are_stepped_and_sum_to_the_drop_point():
    from player.web import human_pointer as hp

    for dx, dy in ((120, 0), (0, -80), (-64, 96), (3, 2)):
        steps = hp.offset_steps(dx, dy)
        assert sum(sx for sx, _ in steps) == dx
        assert sum(sy for _, sy in steps) == dy
    assert len(hp.offset_steps(120, 0)) > 3     # walked, not one hop
    assert hp.offset_steps(0, 0) == [(0, 0)]    # a zero drag still ends cleanly


def test_click_offsets_stay_inside_the_target(monkeypatch):
    class _Element:
        def __init__(self, w, h):
            self.size = {"width": w, "height": h}

    for _ in range(20):
        dx, dy = web_actions._click_offsets(None, _Element(120, 40))
        assert abs(dx) <= human_pointer.JITTER_MAX_PX
        assert abs(dy) <= human_pointer.JITTER_MAX_PX
    # A 12 px icon keeps its centre - a random offset would miss it.
    assert web_actions._click_offsets(None, _Element(12, 12)) == (0, 0)


def test_mark_returns_the_walk_seconds_so_the_action_waits():
    """mark() reports the in-page walk so the caller paces the action behind it."""
    assert exec_overlay._walk_seconds(320) == 0.32
    assert exec_overlay._walk_seconds(None) == 0.0     # no walk, no wait
    assert exec_overlay._walk_seconds("junk") == 0.0   # a bad reply never stalls

    class _Driver:
        def execute_script(self, script, *args):
            return 420

    event = Event(type="click", ts=0, locator=Locator(tag="button", text="Go"))
    assert exec_overlay.mark(_Driver(), event, "1: click",
                             {"rect": [1.0, 2.0, 3.0, 4.0]}) == 0.42


def test_mark_boxes_the_resolved_rect_not_a_lookalike():
    calls = []

    class _Driver:
        def execute_script(self, script, *args):
            calls.append((script, args))
            return True

    event = Event(type="click", ts=0, locator=Locator(tag="button", text="Next"))
    exec_overlay.mark(_Driver(), event, "3: click",
                      {"rect": [10.0, 20.0, 30.0, 40.0], "point": (1.0, 2.0)})
    script, args = calls[0]
    assert script is exec_overlay.JS_EXEC_MARK_RECT
    assert args[0] == [10.0, 20.0, 30.0, 40.0]
    assert "Next" in args[2]  # the recorded identity captions the box
