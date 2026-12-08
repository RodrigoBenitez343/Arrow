"""Screen-access guard + mitosis loader contracts.

Two rules the runtime must never break:
  * the app leaves the screen ONLY while a node reads or drives the desktop
    (sequence / handle / desktop form fill / an Input node's desktop write /
    visual conditional) - thinking nodes (LLM, orchestrator, code, web) keep
    the window up with progress;
  * nested work (a chain inside a chain, a capture inside a sequence) shares
    ONE hide/restore pair, so the window cannot flicker per read.
  * a desktop stretch (sequence -> Input node -> handle) shares ONE hide too:
    the window must not pop back into the gap between two desktop nodes and
    take the keyboard focus with it.

Run:  python -m pytest LoOper/tests/test_screen_access_guard.py
"""

import math
import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest  # noqa: E402
from PyQt5.QtCore import QPoint  # noqa: E402

from player.execution_overlay_bus import _ExecutionBus  # noqa: E402
from player.multi_sequence.worflow_interpreter_modules.executor_modules.core import (  # noqa: E402
    WorkflowExecutor,
)
from player.multi_sequence.worflow_interpreter_modules.executor_modules.input_ops import (  # noqa: E402
    InputMixin,
)


# ---------------------------------------------------------------------------
# Bus: refcounted hide/restore
# ---------------------------------------------------------------------------

def test_nested_screen_access_hides_once_and_restores_on_the_last_exit():
    bus = _ExecutionBus()
    calls = []
    bus.set_screen_hooks(lambda: calls.append("hide"), lambda: calls.append("show"))

    with bus.screen_access():
        with bus.screen_access():
            bus.hide_overlay_for_capture()  # a capture inside a sequence
        assert calls == ["hide"]

    assert calls == ["hide", "show"]

    # A capture on its own is a complete hide/restore pair too.
    bus.hide_overlay_for_capture()
    assert calls == ["hide", "show", "hide", "show"]


def test_screen_busy_tracks_the_refcount():
    bus = _ExecutionBus()
    assert bus.screen_busy is False
    with bus.screen_access():
        assert bus.screen_busy is True
        with bus.screen_access():
            assert bus.screen_busy is True
    assert bus.screen_busy is False


def test_cursor_keeps_the_arrow_while_the_runtime_thinks(app):
    """The custom arrow IS the pointer through a run.  Thinking is said by the
    execution bubble's own row, never by swapping the cursor out."""
    import NGUI.widgets.agent_dot as ad
    from NGUI.widgets.agent_dot import ARROW_H, ARROW_W, AgentDot

    dot = AgentDot()
    assert not hasattr(dot, "set_thinking")     # no second appearance to switch to
    assert not hasattr(dot, "_loader")          # the node animation is gone
    assert (dot.width(), dot.height()) == (ARROW_W, ARROW_H)

    # And the real pointer stays hidden behind the arrow, as it always did.
    dot.show()
    dot._apply_os_cursor()
    assert ad._cursors_hidden
    dot.hide()
    dot._apply_os_cursor()
    assert not ad._cursors_hidden
    dot.deleteLater()


class _FakeDot:
    """Records what the cursor poll asks the arrow to do."""
    def __init__(self):
        self.visible = False
        self.shown = 0
        self.hidden = 0
        self.mode = None

    def isVisible(self):
        return self.visible

    def show(self):
        self.visible = True
        self.shown += 1

    def hide(self):
        self.visible = False
        self.hidden += 1

    def set_execute_mode(self, on):
        self.mode = bool(on)


def test_the_arrow_turns_its_tip_into_the_direction_of_travel(app):
    """While the APP drives the pointer, the head follows the motion instead of
    sitting in one orientation."""
    import NGUI.widgets.agent_dot as ad

    dot = ad.AgentDot()
    dot.set_execute_mode(True)            # the app is walking the pointer
    dot._heading = ad.HEADING_BASE        # as drawn: up-left
    for _ in range(40):                   # ~0.6 s of 60 fps polls
        dot._turn(0, -20)                 # travelling UP the screen
    assert abs(dot._heading - (-math.pi / 2)) < 0.01

    for _ in range(40):
        dot._turn(20, 0)                  # then travelling RIGHT
    assert abs(dot._heading) < 0.01

    # A sub-pixel jitter is noise, not a new direction.
    before = dot._heading
    dot._turn(0.2, -0.1)
    assert dot._heading == before


def test_the_turn_takes_the_short_way_round(app):
    """Crossing +/-180 degrees must not spin the head the long way."""
    import NGUI.widgets.agent_dot as ad

    dot = ad.AgentDot()
    dot.set_execute_mode(True)
    dot._heading = math.pi * 0.75         # down-left
    dot._turn(-10, -10)                   # travel up-left: 90 degrees away
    moved = abs(dot._heading - math.pi * 0.75)
    assert moved <= (math.pi / 2) * ad.HEADING_EASE + 1e-9


def test_a_kink_in_the_path_is_turned_into_an_arc(app):
    """Playback delivers its path as waypoints and changes direction at the
    joins, so a single 16 ms delta used to snap the head.  The head now reads
    the smoothed travel and sweeps through the corner instead."""
    import NGUI.widgets.agent_dot as ad

    dot = ad.AgentDot()
    dot.set_execute_mode(True)
    for _ in range(30):
        dot._turn(20, 0)                    # travelling right, settled
    before = dot._heading
    dot._turn(20, 0)                        # still right: nothing to do
    assert abs(dot._heading - before) < math.radians(1)

    # The path turns 90 degrees in ONE poll: capped, never snapped.
    dot._turn(0, 20)
    assert abs(dot._heading - before) <= ad.HEADING_MAX_STEP + 1e-9

    # And it arrives by arcing over several polls, not in that single step.
    polls = 0
    while polls < 40 and abs(dot._heading - math.pi / 2) > math.radians(2):
        dot._turn(0, 20)
        polls += 1
    assert polls > 1
    assert polls < 40


def test_the_arrow_box_holds_the_head_in_any_orientation(app):
    """Rotation pivots on the TIP: the hotspot is the box centre and the box is
    big enough for the head whichever way it points (else turns get clipped)."""
    import NGUI.widgets.agent_dot as ad

    dot = ad.AgentDot()
    assert (dot.width(), dot.height()) == (ad.ARROW_W, ad.ARROW_H)
    assert ad.ARROW_TIP == (dot.width() / 2.0, dot.height() / 2.0)

    # Local space: tip at the origin, so the painted point is the walk point.
    assert ad._local_points()[0] == ad.QPointF(0.0, 0.0)
    reach = max(math.hypot(p.x(), p.y()) for p in ad._local_points())
    assert ad.ARROW_RADIUS >= reach + 3.0      # + the halo's half-width

    dot.grab()                                  # paint path must not raise
    dot.deleteLater()


def test_following_the_pointer_turns_the_arrow(app, monkeypatch):
    """End to end on the real poll: a pointer walking UP leaves the head
    pointing up, while the tip stays on the pointer."""
    import NGUI.widgets.agent_dot as ad

    walk = [(200, 300), (200, 290), (200, 280), (200, 270)]

    class _Cursor:
        step = 0

        @staticmethod
        def pos():
            point = walk[min(_Cursor.step, len(walk) - 1)]
            _Cursor.step += 1
            return QPoint(*point)

    dot = ad.AgentDot()
    dot.set_execute_mode(True)             # the run is walking the pointer
    dot._heading = ad.HEADING_BASE
    dot._last_pos = None
    monkeypatch.setattr(ad, "QCursor", _Cursor)
    for _ in range(len(walk)):
        dot._follow_mouse()

    assert dot._heading > ad.HEADING_BASE          # swinging toward UP
    assert (dot.x(), dot.y()) == (200 - int(ad.ARROW_TIP[0]),
                                  270 - int(ad.ARROW_TIP[1]))
    dot.deleteLater()


def test_a_user_driven_pointer_never_turns_the_arrow(app):
    """The arrow only turns into the travel while the APP drives the pointer.

    Under the user's own hand the head rests in its drawn orientation - a
    pointer that keeps swinging while someone just uses the app reads as
    broken.  A heading left over from the last run eases home instead.
    """
    import NGUI.widgets.agent_dot as ad

    dot = ad.AgentDot()
    assert dot._execute_mode is False

    # Still pointed up from a finished run; the user now moves RIGHT.
    dot._heading = -math.pi / 2
    for _ in range(60):
        dot._turn(20, 0)

    assert abs(dot._heading - ad.HEADING_BASE) < 1e-3   # home, not right
    assert dot._vel == (0.0, 0.0)                       # no travel memory

    # And it stays home however much the user moves.
    for _ in range(60):
        dot._turn(0, -20)
    assert abs(dot._heading - ad.HEADING_BASE) < 1e-3
    dot.deleteLater()


def test_a_web_replay_keeps_the_app_arrow_on_screen(app):
    """A web run has no execution overlay of its own, so the bus announces it -
    otherwise the browser showed the bare OS pointer instead of our arrow."""
    from NGUI.main_window import MainWindow
    from player.execution_overlay_bus import bus
    from player.web import engine as web_engine

    class _Window:
        _agent_mode_active = False
        _recording_overlay = None
        _execution_overlay = None
        _manual_run_live = False
        _agent_executing = False

    window = _Window()
    window._agent_dot_live = lambda: MainWindow._agent_dot_live(window)
    window._sync_agent_identity = lambda: None   # no surfaces in this stub
    bus.reset()
    assert MainWindow._agent_dot_live(window) is False

    web_engine._web_cursor(True)
    try:
        assert bus.web_cursor_active() is True
        assert MainWindow._agent_dot_live(window) is True
        # The poll actually puts the arrow up, in its executing (red) state, and
        # never claims the run is thinking - its pointer is walking.
        dot = _FakeDot()
        window._agent_dot = dot
        MainWindow._poll_agent_dot(window)
        assert dot.shown == 1 and dot.mode is True
        assert bus.snapshot()["thinking"] is False
    finally:
        web_engine._web_cursor(False)
    assert MainWindow._agent_dot_live(window) is False   # and it goes with the run
    MainWindow._poll_agent_dot(window)
    assert dot.hidden == 1

    # reset() (a new run) never leaves a stale "web cursor" behind.
    bus.set_web_cursor(True)
    bus.reset()
    assert bus.web_cursor_active() is False


def test_a_web_recording_shows_the_same_arrow_as_a_desktop_one(app):
    """Recording a web sequence has no desktop recording overlay either, so it
    announces itself on the bus: the arrow rides the pointer (in its idle, teal
    recording state), exactly as while a desktop sequence is recorded."""
    from NGUI.main_window import MainWindow
    from player.execution_overlay_bus import bus
    from player.web import recorder as web_recorder

    class _Window:
        _agent_mode_active = False
        _recording_overlay = None
        _execution_overlay = None
        _manual_run_live = False
        _agent_executing = False

    window = _Window()
    window._agent_dot_live = lambda: MainWindow._agent_dot_live(window)
    window._sync_agent_identity = lambda: None   # no surfaces in this stub
    bus.reset()
    assert MainWindow._agent_dot_live(window) is False

    web_recorder._announce_recording(True)
    try:
        assert bus.web_recording_active() is True
        assert MainWindow._agent_dot_live(window) is True
        dot = _FakeDot()
        window._agent_dot = dot
        MainWindow._poll_agent_dot(window)
        assert dot.shown == 1
        # Recording is not EXECUTING: the desktop recording shows the idle arrow
        # too, so the web one must not turn red.
        assert dot.mode is False
    finally:
        web_recorder._announce_recording(False)
    MainWindow._poll_agent_dot(window)
    assert dot.hidden == 1                   # and it goes with the recording

    bus.set_web_recording(True)
    bus.reset()                              # a new run leaves no stale flag
    assert bus.web_recording_active() is False


def test_thinking_is_a_bus_flag_the_overlay_reads(app):
    """One source of truth: the poll publishes thinking, the overlay's row
    spells it out."""
    from player.execution_overlay_bus import _ExecutionBus

    bus = _ExecutionBus()
    assert bus.snapshot()["thinking"] is False
    bus.set_thinking(True)
    assert bus.snapshot()["thinking"] is True
    bus.reset()
    assert bus.snapshot()["thinking"] is False


def test_screen_access_without_hooks_is_silent():
    bus = _ExecutionBus()
    with bus.screen_access():
        bus.hide_overlay_for_capture()  # must not raise


def test_failing_hook_never_reaches_the_runtime():
    bus = _ExecutionBus()

    def _boom():
        raise RuntimeError("gui gone")

    bus.set_screen_hooks(_boom, _boom)
    with bus.screen_access():
        pass
    assert bus._screen_depth == 0


# ---------------------------------------------------------------------------
# Which nodes take the app off screen
# ---------------------------------------------------------------------------

def _needs(node):
    ex = WorkflowExecutor.__new__(WorkflowExecutor)
    return ex._node_needs_screen(node)


def test_desktop_nodes_need_the_screen():
    assert _needs({'type': 'sequence', 'data': {}})
    assert _needs({'type': 'handle', 'data': {}})
    assert _needs({'type': 'form_filler', 'data': {'mode': 'desktop'}})
    assert _needs({'type': 'conditional', 'data': {'condition_type': 'presence'}})
    assert _needs({'type': 'conditional', 'data': {'condition_type': 'ocr'}})
    assert _needs({'type': 'conditional', 'data': {'condition_type': 'absence'}})


@pytest.mark.parametrize('node', [
    {'type': 'llm', 'data': {}},
    {'type': 'orchestrator', 'data': {}},
    {'type': 'code', 'data': {}},
    {'type': 'context', 'data': {}},
    {'type': 'output', 'data': {}},
    {'type': 'web_sequence', 'data': {}},
    {'type': 'chain_import', 'data': {}},
    {'type': 'form_filler', 'data': {}},                        # web is the default
    {'type': 'form_filler', 'data': {'mode': 'web'}},
    {'type': 'conditional', 'data': {'condition_type': 'web'}},
    {'type': 'conditional', 'data': {'web_mode': True}},
    {'type': 'conditional', 'data': {'condition_type': 'code'}},
    {'type': 'conditional', 'data': {'condition_type': 'llm'}},
])
def test_thinking_and_web_nodes_keep_the_window_up(node):
    assert not _needs(node)


# ---------------------------------------------------------------------------
# Input node: writing on the desktop IS a screen action
# ---------------------------------------------------------------------------

class _FakePortStore:
    def set_output(self, *args):
        pass


class _FakeVars:
    def get_variable(self, name):
        return None

    def set_variable(self, name, value):
        pass


class _FakeInput(InputMixin):
    def __init__(self):
        self.port_store = _FakePortStore()
        self.chain_id = 'test'
        self.llm_executor = _FakeVars()
        self._node_execution_count = {}

    def _get_input_next_node(self, node, port):
        return '__done__'

    def _resolve_input_upstream_value(self, node, port='input'):
        return None


def test_input_desktop_typing_leaves_the_screen(monkeypatch):
    """The window must be gone while the keystrokes go out.

    Left up, it can hold the keyboard focus a pop-up handed back to it; the
    text then lands in Arrow and the element the chain drove gets nothing,
    while the log reports a successful write.
    """
    from player.multi_sequence.worflow_interpreter_modules.executor_modules import (
        input_ops,
    )

    bus = _ExecutionBus()
    calls = []
    bus.set_screen_hooks(lambda: calls.append('hide'), lambda: calls.append('show'))
    monkeypatch.setattr(input_ops, '_screen_bus', bus)
    monkeypatch.setattr(input_ops, 'wait_for_foreground_handoff',
                        lambda *a, **k: True)

    seen = []
    ex = _FakeInput()
    ex.action_handlers = type('AH', (), {
        'handle_type_string_action': lambda self, i, a, s=None: seen.append(
            (a['text'], bus.screen_busy)),
    })()
    node = {
        'id': 'in1',
        'data': {'default_value': 'hello desktop', 'web_mode': False},
        'inputs': [],
        'connections': {},
    }
    ex._execute_input_node(node, lambda: False)

    assert seen == [('hello desktop', True)]   # typed while off screen
    assert calls == ['hide', 'show']


def test_input_web_typing_keeps_the_window_up(monkeypatch):
    """A web write drives the page, not the desktop: no hide/restore pair."""
    from player.multi_sequence.worflow_interpreter_modules.executor_modules import (
        input_ops,
    )
    import player.web.actions as web_actions
    import player.multi_sequence.llm_executor_resources.inputs as web_inputs

    bus = _ExecutionBus()
    calls = []
    bus.set_screen_hooks(lambda: calls.append('hide'), lambda: calls.append('show'))
    monkeypatch.setattr(input_ops, '_screen_bus', bus)
    monkeypatch.setattr(web_inputs, '_web_driver', lambda: object())
    monkeypatch.setattr(
        web_actions, 'type_into_focused', lambda drv, text: True)

    ex = _FakeInput()
    node = {
        'id': 'in2',
        'data': {'default_value': 'hello web', 'web_mode': True},
        'inputs': [],
        'connections': {},
    }
    ex._execute_input_node(node, lambda: False)

    assert calls == []


# ---------------------------------------------------------------------------
# Desktop stretch: one hide across adjacent desktop nodes
# ---------------------------------------------------------------------------

class _CountingBus:
    def __init__(self):
        self.opens = 0
        self.closes = 0

    def screen_access(self):
        bus = self

        class _CM:
            def __enter__(self):
                bus.opens += 1
                return self

            def __exit__(self, *exc):
                bus.closes += 1
                return False

        return _CM()


def test_desktop_stretch_spans_an_input_node(monkeypatch):
    """sequence -> Input keeps ONE hide; an LLM node ends it."""
    from player.multi_sequence.worflow_interpreter_modules.executor_modules import core

    bus = _CountingBus()
    monkeypatch.setattr(core, '_screen_bus', bus)
    ex = WorkflowExecutor.__new__(WorkflowExecutor)
    ex._screen_stretch = None

    seq = {'type': 'sequence', 'data': {}}
    inp = {'type': 'input', 'data': {}}
    llm = {'type': 'llm', 'data': {}}

    assert ex._holds_window_off(seq)
    assert ex._holds_window_off(inp)     # can write on the desktop
    assert not ex._holds_window_off(llm)

    ex._hold_screen_stretch()
    ex._hold_screen_stretch()            # second desktop node: one hide, no pop
    assert (bus.opens, bus.closes) == (1, 0)

    ex._release_screen_stretch()         # a thinking node follows
    assert (bus.opens, bus.closes) == (1, 1)

    ex._release_screen_stretch()         # idempotent (cleanup, error paths)
    assert (bus.opens, bus.closes) == (1, 1)


# ---------------------------------------------------------------------------
# Loader
# ---------------------------------------------------------------------------

@pytest.fixture(scope='module')
def app():
    from PyQt5.QtWidgets import QApplication
    return QApplication.instance() or QApplication([])


def test_loader_grows_rewires_and_unwinds(app, monkeypatch):
    """The test.html timeline: grow waves to the cap, live turnover at full
    (reparent + short-lived cross links), then peel back to the root."""
    from NGUI.widgets.mitosis_loader import STEP, MitosisLoader

    loader = MitosisLoader(size=56, max_nodes=8)
    # The force layout is the page's; this test walks the state machine.
    monkeypatch.setattr(loader, '_physics', lambda dt: None)
    monkeypatch.setattr(loader, '_camera', lambda dt: None)
    loader._rng.seed(7)               # one seed is one tree: stable test
    loader._reset_tree()

    peak = 0
    saw_root_only = False
    saw_cross_link = False
    for _ in range(60 * 120):          # 120 s of the page's timeline
        loader._step(STEP)
        peak = max(peak, loader._alive)
        saw_root_only = saw_root_only or loader._alive == 1
        saw_cross_link = saw_cross_link or loader._cross_live > 0

    assert peak == 8                   # grew to the cap
    assert saw_root_only               # unwound back to the root, then regrew
    assert saw_cross_link              # cross links are part of the cycle
    loader.grab()                      # paint path must not raise
    loader.deleteLater()


def test_loader_finish_goes_cyan_and_collapses_to_the_root(app, monkeypatch):
    """Turn over: the tree stops growing and peels back into the centre."""
    from NGUI.widgets.mitosis_loader import STEP, MitosisLoader

    loader = MitosisLoader(max_nodes=14)
    loader.resize(420, 300)
    monkeypatch.setattr(loader, '_physics', lambda dt: None)
    monkeypatch.setattr(loader, '_camera', lambda dt: None)
    loader._rng.seed(11)
    loader._reset_tree()

    for _ in range(60 * 40):
        loader._step(STEP)
        if loader._alive >= 8:
            break
    grown = loader._alive
    assert grown >= 8

    fired = []
    loader.finished.connect(lambda: fired.append(True))
    loader.finish()
    assert loader._finishing             # paint switches to the cyan palette

    counts = []
    for _ in range(60 * 8):
        loader._step(STEP)
        counts.append(loader._alive)
        if fired:
            break

    assert fired                        # host told to drop the widget
    assert loader._alive == 1           # only the central node is left
    assert counts == sorted(counts, reverse=True)   # never grows again
    assert counts[0] <= grown
    loader.grab()
    loader.deleteLater()


def test_loader_holds_the_next_reply_slot(app):
    """In the chat the loader always sits after the newest message."""
    from PyQt5.QtWidgets import QLabel
    from NGUI.widgets.agent_overlay import AgentOverlay

    overlay = AgentOverlay()
    overlay._show_thinking()
    loader = overlay._thinking_loader
    assert loader is not None

    bubble = QLabel("the response", overlay._chat_container)
    overlay._chat_layout.addWidget(bubble, 0)
    overlay._keep_thinking_last()

    lay = overlay._chat_layout
    assert lay.itemAt(lay.count() - 1).widget() is loader
    assert lay.itemAt(lay.count() - 2).widget() is bubble

    overlay._hide_thinking()
    assert overlay._thinking_loader is None
    overlay.deleteLater()
