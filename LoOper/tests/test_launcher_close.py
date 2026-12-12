"""Launcher close latency: after the main window is up, the splash must
dissolve and the launcher must quit quickly.

The regression this pins: in ``launch()`` the ``ready_seen`` branch stops the
poll timer and calls ``splash.fade()`` -- but nothing schedules ``app.quit()``,
so ``app.exec_()`` keeps running until the 60 s ``QTimer.singleShot`` at the
bottom of launch() fires.  The splash window closes, but the process lingers.
"""

import importlib.util
import os
import sys
import time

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
    spec = importlib.util.spec_from_file_location("arrow_launcher_close", _LAUNCHER)
    module = importlib.util.module_from_spec(spec)
    saved = sys.argv
    sys.argv = [_LAUNCHER]
    try:
        spec.loader.exec_module(module)
    finally:
        sys.argv = saved
    return module


def test_ready_branch_fades_the_splash(launcher, app):
    """The ready branch must land the fade: timer stops and window closes."""
    splash = launcher.Splash()
    splash.show()
    splash.set_progress(100)
    splash.fade()
    splash._last -= 1.0
    splash._tick()
    assert not splash._timer.isActive(), "the fade must land and stop the timer"
    splash._timer.stop()
    splash.close()
    splash.deleteLater()


def test_launch_source_calls_quit_after_fade(launcher):
    """Source-level guard: launch() must schedule app.quit when ready."""
    src = open(_LAUNCHER, "r", encoding="utf-8").read()
    start = src.index("ready_seen = True")
    end = src.index("elif ready_seen", start)
    segment = src[start:end]
    assert "app.quit" in segment, "ready branch must schedule app.quit()"
