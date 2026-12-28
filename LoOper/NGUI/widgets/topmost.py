"""Keep a floating surface really on top of the desktop.

Qt's ``WindowStaysOnTopHint`` puts a window IN Windows' topmost band, it does
not keep it FIRST in that band: another always-on-top window - a modal dialog
of ours, another app's popup, the shell - can land above it, which is how the
agent arrow and the agent bar end up hidden under a folder, a modal or a menu.

So the surfaces re-raise themselves on a slow timer through the platform's own
topmost call (``platform_gate.raise_topmost``: SetWindowPos(HWND_TOPMOST) on
Windows).  Slow on purpose - it only has to win back the band after someone
else took it, not fight a repaint at 60 fps.

Two surfaces cannot both be "always on top": with one keeper each, the bar and
the cursor arrow took turns beating each other every tick.  So the keepers
share ONE sweep, in rank order - highest rank raised last, hence on top - and
the cursor arrow is the highest rank: whoever fires, the arrow ends up above
the bar it is dragging.
"""

import weakref

from PyQt5.QtCore import QTimer

REASSERT_MS = 700        # how often a visible surface takes the top slot back
CURSOR_RANK = 10         # the arrow: above every other registered surface

_peers = {}              # weakref(widget) -> rank (higher = raised later = on top)


def _platform_raise(handle) -> bool:
    try:  # LoOper/ on sys.path: the app and the test suite both run that way
        from platform_gate import raise_topmost
    except ImportError:  # imported as LoOper.*
        from LoOper.platform_gate import raise_topmost
    try:
        return bool(raise_topmost(int(handle)))
    except Exception:
        return False


def _raise(widget) -> None:
    """Raise one surface, once (no-op while it is hidden)."""
    if widget is None or widget.isHidden():
        return
    try:
        widget.raise_()
    except Exception:
        pass
    _platform_raise(widget.winId())


def reassert(widget=None) -> None:
    """Re-raise every registered surface, lowest rank first.

    *widget* is raised first as well, for callers that are not registered.
    Because the sweep always ends with the highest rank, the cursor arrow is
    above the agent bar after ANY keeper fires - no turn-taking.
    """
    if widget is not None:
        _raise(widget)
    for ref, _rank in sorted(list(_peers.items()), key=lambda kv: kv[1]):
        peer = ref()
        if peer is None:
            _peers.pop(ref, None)
            continue
        _raise(peer)


def keep_on_top(widget, rank=0, interval_ms=REASSERT_MS) -> QTimer:
    """Timer that keeps *widget* on top; start/stop it with the surface.

    *rank* orders the registered surfaces (see the module docstring).
    """
    try:
        _peers[weakref.ref(widget)] = int(rank)
    except TypeError:
        pass                      # not weak-referenceable: raise it on its own
    timer = QTimer(widget)
    timer.setInterval(int(interval_ms))
    timer.timeout.connect(lambda: reassert(widget))
    return timer
