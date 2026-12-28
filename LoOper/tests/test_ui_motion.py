"""Motion contract for the agent surfaces: MORPH, don't vanish.

The invariants the morph helpers must never break:
  * a morph actually travels (size interpolates), and hands the widget's own
    min/max back to the layout on landing (Qt never re-grows a widget whose
    maximum was left lowered, and a lost fixed height pins the panel small);
  * an animation lands its end state EXACTLY once, and a superseded one lands
    never (its callback used to hide/swap widgets that the newer request won);
  * the screen-capture paths stay instant.

Run:  python -m pytest LoOper/tests/test_ui_motion.py
"""

import os
import time

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest  # noqa: E402
from PyQt5.QtCore import QRect  # noqa: E402
from PyQt5.QtGui import QColor  # noqa: E402
from PyQt5.QtWidgets import QApplication, QHBoxLayout, QLabel, QWidget  # noqa: E402

from NGUI.widgets import ui_motion  # noqa: E402


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


@pytest.fixture(autouse=True)
def _force_motion(monkeypatch):
    """Headless Qt gets no motion by default (see ui_motion._HEADLESS); these
    tests exist to measure the travel, so they switch it back on."""
    monkeypatch.setattr(ui_motion, "_FORCE", True)


def _pump(ms):
    """Drive the event loop so the morphs actually run."""
    end = time.monotonic() + ms / 1000.0
    while time.monotonic() < end:
        QApplication.processEvents()
        time.sleep(0.005)


@pytest.fixture
def column(app):
    """A host with two stretch-1 views, the shape of the overlay's chat column."""
    host = QWidget()
    lay = QHBoxLayout(host)
    lay.setContentsMargins(0, 0, 0, 0)
    lay.setSpacing(0)
    outgoing = QLabel("outgoing view")
    incoming = QLabel("incoming view")
    lay.addWidget(outgoing, 1)
    lay.addWidget(incoming, 1)
    host.resize(600, 300)
    host.show()
    incoming.hide()
    _pump(50)
    yield incoming, outgoing
    host.deleteLater()


def test_unfold_travels_and_hands_the_size_back(column):
    incoming, _ = column
    orig_max, orig_min = incoming.maximumHeight(), incoming.minimumHeight()
    ui_motion.unfold(incoming, start_px=8, axis="x")
    _pump(40)
    mid = incoming.width()
    _pump(500)
    assert mid > 8 and incoming.width() > mid          # it grew, in steps
    assert incoming.maximumWidth() == orig_max          # the layout owns it again
    assert incoming.minimumWidth() == orig_min


def test_fold_away_travels_then_lands_once(column):
    incoming, outgoing = column
    fired = []
    ui_motion.fold_away(outgoing, end_px=8, axis="x",
                        on_done=lambda: fired.append(1))
    _pump(40)
    mid = outgoing.width()
    _pump(500)
    assert mid < 600 and len(fired) == 1
    assert outgoing.maximumWidth() == 16777215


def test_superseded_morph_never_runs_its_end_state(column):
    """Two requests on the SAME widget (a rapid toggle): only the latest lands.

    The older callback used to hide/swap the widget the newer request won, which
    is how a panel could vanish behind the user's hand.
    """
    incoming, _ = column
    incoming.show()
    _pump(40)
    calls = []
    ui_motion.fold_away(incoming, end_px=8, axis="x",
                        on_done=lambda: calls.append("fold"))
    ui_motion.unfold(incoming, start_px=8, axis="x",
                     on_done=lambda: calls.append("unfold"))
    _pump(700)
    assert calls == ["unfold"]
    assert not incoming.isHidden()


def test_fixed_height_survives_a_morph_round_trip(column):
    """The server panel is pinned to its own height — a morph must not lose it."""
    incoming, _ = column
    incoming.setFixedHeight(120)
    _pump(30)
    ui_motion.unfold(incoming, start_px=8, target_px=120)
    _pump(500)
    assert (incoming.minimumHeight(), incoming.maximumHeight()) == (120, 120)
    ui_motion.fold_away(incoming, end_px=8, on_done=incoming.hide)
    _pump(500)
    assert incoming.isHidden()
    assert (incoming.minimumHeight(), incoming.maximumHeight()) == (120, 120)


def test_geometry_morph_lands_once_on_target(app):
    w = QWidget()
    w.resize(200, 100)
    w.show()
    target = QRect(40, 50, 200, 160)
    start = QRect(60, 50, 60, 160)
    fired = []
    ui_motion.morph_from(w, start, target, on_done=lambda: fired.append(1))
    _pump(30)
    mid = w.width()
    _pump(500)
    assert start.width() < mid < target.width()        # width interpolated too
    assert w.geometry() == target and len(fired) == 1
    w.deleteLater()


def test_kill_switch_skips_the_morph(app, column):
    incoming, outgoing = column
    incoming.hide()
    ui_motion._DISABLED = True
    try:
        fired = []
        ui_motion.unfold(incoming, start_px=8, axis="x",
                         on_done=lambda: fired.append(1))
        assert fired == [1] and not incoming.isHidden()
    finally:
        ui_motion._DISABLED = False
    assert ui_motion.motion_enabled() is True


def test_fade_fallback_still_lands_once(app):
    """The opacity helpers stay for surfaces with nothing to resize."""
    w = QWidget()
    w.resize(120, 60)
    w.show()
    fired = []
    ui_motion.fade_away(w, on_done=lambda: fired.append(1))
    _pump(600)
    assert len(fired) == 1
    assert w.graphicsEffect() is None          # no lingering effect
    w.deleteLater()


def test_window_morph_travels_and_lands_on_target(app):
    """A dialog arrives by growing into its rect, not by popping in."""
    dlg = QWidget()
    dlg.resize(600, 400)
    dlg.show()
    _pump(30)
    target = dlg.geometry()
    orig_min_w = dlg.minimumWidth()
    ui_motion.morph_window(dlg)
    _pump(30)
    early = dlg.geometry()
    _pump(600)
    assert early.width() < target.width() and early.height() < target.height()
    assert dlg.geometry() == target          # lands exactly on the real rect
    assert dlg.minimumWidth() == orig_min_w  # limits handed back
    dlg.deleteLater()


def test_window_morph_yields_to_a_refit(app):
    """A dialog that re-fits mid-morph keeps its own geometry (no snap-back)."""
    dlg = QWidget()
    dlg.resize(600, 400)
    dlg.show()
    _pump(30)
    ui_motion.morph_window(dlg)
    _pump(40)
    refit = QRect(80, 90, 520, 360)            # as if the content grew
    dlg.setGeometry(refit)
    _pump(600)
    assert dlg.geometry() == refit
    dlg.deleteLater()


def test_modern_dialog_morphs_on_show(app):
    """Every config dialog inherits this: it grows into its fitted rect."""
    from NGUI.dialogs.base_dialog import ModernDialog

    dlg = ModernDialog(None, title="motion probe")
    dlg.show()
    _pump(30)
    early_w = dlg.width()
    _pump(700)
    assert early_w < dlg.width()               # it travelled
    assert dlg.minimumWidth() > 0              # the dialog keeps its floor
    dlg.hide()
    dlg.deleteLater()


def test_notch_morphs_out_of_a_pill_and_back(app):
    from NGUI.widgets.agent_notch import AgentNotch, NOTCH_GLOW, NOTCH_WIDTH

    expect = NOTCH_WIDTH + 2 * NOTCH_GLOW
    n = AgentNotch()
    n.summon()
    _pump(40)
    mid = n.width()
    _pump(600)
    assert 8 < mid < expect and n.width() == expect
    n.retreat()
    _pump(600)
    assert n.isHidden()
    assert n.minimumWidth() == expect           # repinned, not left relaxed
    n.deleteLater()


def test_notch_capture_hide_stays_instant(app):
    """The capture path must not go through motion at all."""
    from NGUI.widgets.agent_notch import AgentNotch

    n = AgentNotch()
    n.summon()
    _pump(400)
    assert not n.isHidden()
    n.hide_for_capture()
    assert n.isHidden() and n._capture_hidden
    assert n not in ui_motion._running          # nothing animating a capture hide
    n.deleteLater()


def test_agent_bar_hangs_off_the_pointer_on_any_screen():
    """The bar hangs under the cursor arrow: centred, flips at edges, clamps."""
    from NGUI.widgets.agent_notch import _EDGE, _TAIL, anchor_pos

    size = (52, 52)
    # a monitor LEFT of the primary (negative origin) is no special case
    assert anchor_pos(size, (-1000, 400), QRect(-1920, 0, 1920, 1080)) \
        == (-1000 - 26, 400 + _TAIL)
    # bottom-right corner: flips above the pointer
    assert anchor_pos(size, (1910, 1070), QRect(0, 0, 1920, 1080)) \
        == (1920 - 52 - _EDGE, 1070 - 52 - _TAIL)
    # an implausible pointer reading still lands fully inside the screen
    x, y = anchor_pos(size, (5000, 5000), QRect(0, 0, 1920, 1080))
    assert 0 <= x <= 1920 - 52 and 0 <= y <= 1080 - 52


def test_selecting_another_agent_rethemes_bar_and_arrow(app):
    """Switching agent must repaint the bar, its ball AND the cursor arrow -
    the surfaces read the selection, nothing has to push it to them."""
    from NGUI.main_window import MainWindow
    from NGUI.widgets.agent_dot import AgentDot
    from NGUI.widgets.agent_notch import AgentNotch
    from NGUI.widgets.chain_avatar import chain_avatar_color

    class _Graph:
        slug = "alpha"

        def workspace_slug(self):
            return self.slug

    class _Window:
        pass

    class _Overlay:
        chain = ""

        def current_chain_seed(self):
            return self.chain

    w = _Window()
    w.graph_view = _Graph()
    w._agent_overlay = _Overlay()
    w._agent_notch = AgentNotch()
    w._agent_dot = AgentDot()
    w._agent_seed = lambda: MainWindow._agent_seed(w)

    MainWindow._sync_agent_identity(w)
    assert w._agent_notch._chain_seed == "alpha"
    assert w._agent_dot._base_color().hue() == chain_avatar_color("alpha").hue()

    # a selected COWORKER wins over the workspace it lives in
    w._agent_overlay.chain = "jobsearch"
    MainWindow._sync_agent_identity(w)
    assert w._agent_notch._chain_seed == "jobsearch"
    assert (w._agent_dot._base_color().hue()
            == chain_avatar_color("jobsearch").hue())

    # and the next coworker re-themes it again, inside the same workspace
    w._agent_overlay.chain = "jobs"
    MainWindow._sync_agent_identity(w)
    assert w._agent_notch._chain_seed == "jobs"
    assert (chain_avatar_color("jobsearch").hue()
            != chain_avatar_color("jobs").hue())

    w._agent_overlay.chain = ""          # no coworker picked: the workspace
    w.graph_view.slug = "beta"
    MainWindow._sync_agent_identity(w)
    assert w._agent_notch._chain_seed == "beta"
    assert w._agent_dot._base_color().hue() == chain_avatar_color("beta").hue()
    w._agent_notch.deleteLater()
    w._agent_dot.deleteLater()


def test_the_arrow_wears_the_selected_agents_colour(app):
    """Picking another agent re-themes the pointer; a live run still wins red."""
    from NGUI.widgets.agent_dot import DOT_EXECUTE_COLOR, AgentDot

    dot = AgentDot()
    dot.set_accent("#ff8800")
    assert dot._base_color().name() == "#ff8800"
    dot.set_accent("#22cc55")
    assert dot._base_color().name() == "#22cc55"
    dot.set_execute_mode(True)
    assert dot._base_color().name() == DOT_EXECUTE_COLOR
    dot.set_execute_mode(False)
    assert dot._base_color().name() == "#22cc55"   # back to the agent
    dot.deleteLater()


def test_the_cursor_arrow_wins_the_top_slot(app, monkeypatch):
    """The bar must never end up above the arrow: one ranked sweep, not a
    turn-taking contest between two keepers."""
    from PyQt5.QtWidgets import QWidget

    from NGUI.widgets import topmost

    raised = []
    bar, arrow = QWidget(), QWidget()
    bar.show()
    arrow.show()
    monkeypatch.setattr(topmost, "_raise", raised.append)
    monkeypatch.setattr(topmost, "_peers", {})
    topmost.keep_on_top(bar)
    topmost.keep_on_top(arrow, rank=topmost.CURSOR_RANK)

    topmost.reassert(bar)            # the BAR's own keeper fires first
    assert bar in raised and raised[-1] is arrow, "the arrow must end on top"

    raised.clear()
    topmost.reassert(arrow)          # and the arrow's keeper agrees
    assert raised[-1] is arrow
    bar.deleteLater()
    arrow.deleteLater()


def test_the_ball_rides_the_tail_of_the_cursor_arrow():
    """Compact: the ball trails the arrow, opposite its heading."""
    import math

    from NGUI.widgets.agent_dot import ARROW_TAIL
    from NGUI.widgets.agent_notch import orbit_pos

    size = (44, 44)
    area = QRect(0, 0, 1920, 1080)
    # travelling RIGHT (heading 0): the ball trails LEFT of the pointer
    x, y = orbit_pos(size, (500, 500), area, 0.0)
    assert x + size[0] <= 500 - ARROW_TAIL      # clear of the arrow's own tail
    assert abs((y + size[1] / 2) - 500) <= 1    # centred on the travel axis
    # travelling LEFT: it trails to the RIGHT, the same distance out
    x2, _ = orbit_pos(size, (500, 500), area, math.pi)
    assert x2 > 500 and abs((500 - (x + size[0])) - (x2 - 500)) <= 1
    # travelling DOWN: it trails straight UP
    _, y3 = orbit_pos(size, (500, 500), area, math.pi / 2)
    assert y3 + size[1] <= 500 - ARROW_TAIL
    # and it never leaves the screen
    x4, y4 = orbit_pos(size, (10, 1075), area, 0.0)
    assert 0 <= x4 <= 1920 - 44 and 0 <= y4 <= 1080 - 44


def test_agent_bar_wears_its_avatar_colour(app):
    """Each agent themes the bar: fog + face in its own hue, red while a run
    is live, back to the avatar hue when idle."""
    from NGUI.widgets.agent_notch import BAR_ALPHA, AgentNotch, bar_fill
    from NGUI.widgets.chain_avatar import chain_avatar_color

    n = AgentNotch()
    n.set_chain_avatar("researcher")
    assert n._fog.color().hue() == chain_avatar_color("researcher").hue()
    # ...and the FILL carries it too, not just the halo
    fill = bar_fill(chain_avatar_color("researcher"))
    assert fill.hue() == chain_avatar_color("researcher").hue()
    assert fill.value() < 90 and fill.alpha() == BAR_ALPHA
    assert f"rgba({fill.red()},{fill.green()},{fill.blue()}" in n._bar.styleSheet()

    n.set_execute(True)
    assert n._fog.color().name() == "#ef4444"    # state red overrides
    red = bar_fill(QColor("#ef4444"))
    assert f"rgba({red.red()},{red.green()},{red.blue()}" in n._bar.styleSheet()
    n.set_chain_avatar("form_filler")
    assert n._fog.color().name() == "#ef4444"    # still red while running

    n.set_execute(False)
    assert n._fog.color().hue() == chain_avatar_color("form_filler").hue()
    assert (chain_avatar_color("researcher").hue()
            != chain_avatar_color("form_filler").hue())
    n.deleteLater()


def test_the_bubble_is_a_bare_translucent_pattern(app):
    """Compact: no ring, no disc - only the half-see-through noise."""
    from PyQt5.QtGui import QImage

    from NGUI.widgets.agent_notch import (BUBBLE_ALPHA, BUBBLE_AVATAR_PX,
                                          AgentNotch)

    def centre_alpha(widget):
        img = widget._avatar.pixmap().toImage() \
            .convertToFormat(QImage.Format_ARGB32)
        px = BUBBLE_AVATAR_PX // 2
        return (img.pixel(px, px) >> 24) & 0xFF

    n = AgentNotch()
    n.summon()
    _pump(300)
    solid = centre_alpha(n)

    n.compact()
    _pump(30)
    qss = n._bar.styleSheet()
    assert "background: transparent" in qss and "border: none" in qss
    assert n._avatar.width() == BUBBLE_AVATAR_PX
    faded = centre_alpha(n)
    assert faded < solid and abs(faded / solid - BUBBLE_ALPHA) < 0.15

    n.expand()
    _pump(30)
    assert "background-color" in n._bar.styleSheet()   # the bar keeps its fill
    assert n._avatar.width() < BUBBLE_AVATAR_PX
    assert centre_alpha(n) >= solid - 12
    n.deleteLater()


def test_the_avatar_animates_while_it_is_shown(app):
    from NGUI.widgets.agent_notch import AVATAR_FRAME_MS, AgentNotch

    n = AgentNotch()
    n.summon()
    _pump(300)
    first = n._avatar.pixmap().toImage()
    _pump(AVATAR_FRAME_MS * 3)
    assert n._avatar.pixmap().toImage() != first, "the noise must breathe"
    assert n._t > 0, "the noise runs on a wall clock, not a frame counter"
    n.deleteLater()


def test_agent_bar_morphs_between_the_bar_and_the_bubble(app):
    """Compact/expand GLIDE between the two bodies instead of snapping size."""
    from NGUI.widgets.agent_notch import (BUBBLE_PX, NOTCH_GLOW, NOTCH_WIDTH,
                                          AgentNotch)

    bar_w = NOTCH_WIDTH + 2 * NOTCH_GLOW
    bubble_w = BUBBLE_PX + 2 * NOTCH_GLOW
    n = AgentNotch()
    n.summon()
    _pump(400)
    assert n.width() == bar_w

    n.compact()
    _pump(40)
    mid = n.width()
    _pump(400)
    assert n.is_compact()
    assert bubble_w < mid < bar_w, mid              # it travelled, not snapped
    assert not n.isHidden() and n.width() == bubble_w
    assert n._avatar.isVisible() and not n._input.isVisible()

    n.expand()
    _pump(40)
    mid = n.width()
    _pump(400)
    assert not n.is_compact() and n._input.isVisible()
    assert bubble_w < mid < bar_w, mid
    assert n.width() == bar_w
    n.deleteLater()


def test_action_bar_buttons_are_square(app):
    """Top action cards keep one square frame; only the height was pinned
    before, so the row layout stretched every button into a rectangle."""
    from PyQt5.QtWidgets import QSizePolicy

    from NGUI.widgets.actions_toolbar import (
        ActionsToolbar, _ACTION_BUTTON_H, _ACTION_ICON_PX)
    from NGUI.widgets.float_dock import BUTTON_ICON, BUTTON_SIZE

    assert _ACTION_BUTTON_H == BUTTON_SIZE
    assert _ACTION_ICON_PX == BUTTON_ICON

    host = QWidget()
    bar = ActionsToolbar(host, host)
    host.resize(900, 80)
    host.show()
    bar.resize(520, 60)
    bar.show()
    _pump(50)

    bar._content_frame.resize(520, 60)
    bar._content_frame.layout().activate()
    buttons = [btn for btn, _label in bar._label_buttons]
    assert len(buttons) == 8
    shapes = [
        (btn.width(), btn.height(), btn.minimumWidth(), btn.maximumWidth(),
         btn.minimumHeight(), btn.maximumHeight(),
         btn.sizeHint().width(), btn.sizeHint().height())
        for btn in buttons
    ]
    for shape, btn in zip(shapes, buttons):
        assert btn.width() == btn.height() == _ACTION_BUTTON_H, shapes
        assert btn.maximumWidth() == btn.maximumHeight() == _ACTION_BUTTON_H
        assert btn.sizePolicy().horizontalPolicy() == QSizePolicy.Fixed
        assert btn.sizePolicy().verticalPolicy() == QSizePolicy.Fixed

    bar.deleteLater()
    host.deleteLater()


def test_svg_icon_rasterizes_at_the_requested_scale(app):
    """A scaled request must render fresh SVG pixels, never upscale a bitmap."""
    from PyQt5.QtCore import QSize
    from PyQt5.QtGui import QIcon

    from NGUI.icons import SvgIconEngine

    svg = (b'<svg xmlns="http://www.w3.org/2000/svg" width="24" height="24" '
           b'viewBox="0 0 24 24"><path d="M4 4h16v16H4z" fill="#ffffff"/>'
           b'</svg>')
    engine = SvgIconEngine(svg)
    for scale in (1.0, 1.5, 2.0):
        pm = engine.scaledPixmap(QSize(22, 22), QIcon.Normal, QIcon.Off, scale)
        assert pm.width() == round(22 * scale)
        assert pm.height() == round(22 * scale)
        assert abs(pm.devicePixelRatio() - scale) < 1e-6
