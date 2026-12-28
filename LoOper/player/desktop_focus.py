"""Keep the keyboard on the app a chain is driving.

Windows gives the keyboard to whichever window owns the FOREGROUND, so a
keystroke API that "succeeds" proves nothing: while this process still owns
the foreground (a window that just came back from the screen-access guard, a
prompt dialog that just closed) every character lands in Arrow instead of the
element the chain had focused.

Nothing here hides or moves a window - callers take the screen-access guard
for that (``player.execution_overlay_bus.bus.screen_access``).  These are only
the three checks around it:

* :func:`wait_for_foreground_handoff` - the app really lost the keyboard;
* :func:`current_foreign_window` - who has it now (0 when it is us);
* :func:`hand_back_foreground` - undo a pop-up that grabbed it.

Pure ctypes through ``platform_gate``: ``player`` stays importable without Qt.
"""
from __future__ import annotations

import logging
import os
import time

logger = logging.getLogger(__name__)


def _active_window():
    try:  # LoOper/ on sys.path: the app and the test suite both run that way
        from platform_gate import active_window
    except ImportError:  # imported as LoOper.*
        from LoOper.platform_gate import active_window
    return active_window()


def foreground_is_ours() -> bool:
    """True while THIS process owns the foreground window."""
    try:
        info = _active_window()
    except Exception:
        return False
    return bool(info and info.get('pid') == os.getpid())


def current_foreign_window() -> int:
    """HWND of the foreground window when it is NOT this app (else 0)."""
    try:
        info = _active_window()
        if not info or not info.get('handle'):
            return 0
        if info.get('pid') == os.getpid():
            return 0
        return int(info['handle'])
    except Exception:
        return 0


def wait_for_foreground_handoff(timeout=1.0, what="the desktop") -> bool:
    """Block (bounded) until the foreground window is NOT this app.

    Leaving the screen hands the foreground to Windows, which picks the next
    window in z-order - not necessarily the one being driven, and the switch
    is not instantaneous.  Typing or keying before it lands sends the input
    into Arrow: the log reports success, the target receives nothing.  The
    timeout keeps a stuck foreground from hanging the chain, and the warning
    makes the miss visible instead of silent.
    """
    deadline = time.monotonic() + float(timeout)
    while True:
        if not foreground_is_ours():
            return True
        if time.monotonic() >= deadline:
            logger.warning(
                "Arrow still owns the keyboard %.2fs after leaving the screen "
                "- %s will not receive the input", timeout, what)
            return False
        time.sleep(0.02)


def hand_back_foreground(hwnd) -> None:
    """Give the keyboard back to *hwnd* when this app took it."""
    if not hwnd:
        return
    if current_foreign_window():
        return          # it never moved, or the user already chose another app
    try:  # LoOper/ on sys.path: the app and the test suite both run that way
        from platform_gate import activate_window
    except ImportError:  # imported as LoOper.*
        from LoOper.platform_gate import activate_window
    try:
        activate_window(hwnd)
    except Exception:
        pass
