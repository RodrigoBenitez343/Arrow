"""Start-up splash = the cursor itself, tracing the app's name.

The launcher (``app_entry.py``) is loaded by path: it boots the GUI from a
plain module, so a normal import would start the splash.  These pin what the
splash must never lose: it draws the REAL
agent-mode pointer (the same painter the cursor widget uses, not a second
drifting copy), the pointer traces the word as thin pen strokes so the letters
build up left to right instead of appearing, the drawing advances with the
reported load and nothing fades behind it, and the whole surface goes away by
itself once the app is up.
"""

import importlib.util
import os
import sys

import pytest
from PyQt5.QtWidgets import QApplication

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))  # LoOper/
_LAUNCHER = os.path.join(_ROOT, "app_entry.py")


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


@pytest.fixture(scope="module")
def launcher(app):
    if _ROOT not in sys.path:
        sys.path.insert(0, _ROOT)
    spec = importlib.util.spec_from_file_location("arrow_launcher", _LAUNCHER)
    module = importlib.util.module_from_spec(spec)
    # The launcher's top-level guard re-execs any .py in argv[1] (that is how
    # the frozen build acts as an interpreter) - and argv[1] here is this test
    # file.  Load it as if no script had been passed.
    saved = sys.argv
    sys.argv = [_LAUNCHER]
    try:
        spec.loader.exec_module(module)
    finally:
        sys.argv = saved
    return module


@pytest.fixture
def splash(launcher):
    widget = launcher.Splash()
    yield widget
    widget._timer.stop()
    widget.close()
    widget.deleteLater()


def _ink(launcher, splash, progress):
    """Painted pixels after advancing to ``progress`` (whole percent)."""
    splash.set_progress(progress)
    splash._target = progress / 100.0
    splash._shown = progress / 100.0
    image = splash.grab().toImage()
    n = 0
    for y in range(0, image.height(), 2):
        for x in range(0, image.width(), 2):
            if image.pixelColor(x, y).alpha() > 40:
                n += 1
    return n


def test_the_splash_traces_the_name_with_pen_strokes(launcher, splash):
    """Thin strokes in writing order, and the pen is the cursor's own painter."""
    assert len(splash._strokes) > 1, "a filled word would be one shape"
    assert splash._total > 100.0

    # The pen goes down on the first letter and works through to the last one,
    # so the word is written in order instead of being scattered in.
    assert splash._strokes[0][0][0] < launcher.WORD_W * 0.35
    assert max(p[0] for p in splash._strokes[-1]) > launcher.WORD_W * 0.85
    for st in splash._strokes:
        for x, y in st:
            assert -0.01 <= x <= launcher.WORD_W + 0.01
            assert -0.01 <= y <= launcher.WORD_H + 0.01

    # Same function the AgentDot paints its head with - never a copy.
    assert launcher.paint_arrow.__module__.endswith("agent_dot")


def test_each_tick_adds_a_little_more_ink_and_never_takes_it_away(
        launcher, splash):
    early = _ink(launcher, splash, 20)
    half = _ink(launcher, splash, 55)
    full = _ink(launcher, splash, 100)
    assert 0 < early < half < full, (early, half, full)


def test_the_drawing_advances_with_the_load_and_never_rewinds(
        launcher, splash):
    splash.set_progress(40)
    assert splash._target == pytest.approx(0.40)

    for _ in range(60):                 # ~1 s of 60 fps ticks
        splash._last -= 0.016
        splash._tick()
    assert splash._shown == pytest.approx(0.40, abs=0.01)   # caught up, no jump

    splash.set_progress(100)
    for _ in range(60):
        splash._last -= 0.016
        splash._tick()
    assert splash._shown == pytest.approx(1.0, abs=0.01)

    # The paint path is the real one (strokes, halo, gradient, rotation): it
    # must not raise, exactly like the cursor's own paintEvent.
    splash.grab()


def test_the_ink_only_fades_once_the_app_is_up(splash):
    splash.set_progress(60)
    splash._last -= 1.0
    splash._tick()
    splash._last -= 1.0
    splash._tick()

    # A running load never dims what is already written.
    assert splash._alpha == 1.0
    assert splash._shown > 0.0

    splash.fade()                       # app is up: land, then dissolve
    assert splash._shown == 1.0
    splash._last -= 1.0
    splash._tick()

    assert splash._alpha <= 0.0         # the splash is gone
    assert splash._timer.isActive() is False    # and the window with it
