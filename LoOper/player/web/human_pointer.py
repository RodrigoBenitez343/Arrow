"""Human-looking pointer TRAVEL for web replay - page cursor AND the real one.

A page reads one hop onto the element's centre as a bot: ``mousemove`` never
happened and the down/up landed on the exact same pixel every run.  So the
motion is made real in the page with ``Input.dispatchMouseEvent`` ``mouseMoved``
steps over CDP - trusted events (``isTrusted === true``), the very same ones
WebDriver sends - along a curved, eased, distance-timed path.

The REAL pointer travels too (``glide_os``): web replay shows the app's own
arrow, and that arrow rides the OS pointer, so a run has ONE cursor - the one
the user knows from desktop sequences - gliding over the page instead of a
page-only arrow of its own.  The screen point comes from the element geometry
reply, which already carries the window's client-area origin.

Everything here is best-effort: a fake driver, a dead page or a browser
without CDP must never fail the action it is decorating.
"""
from __future__ import annotations

import logging
import math
import random
import time

from .. import human_cursor

logger = logging.getLogger(__name__)

# One source for the feel: the desktop glide's own distance -> duration curve.
MIN_DURATION_S = human_cursor.MIN_DURATION_S
MAX_DURATION_S = human_cursor.MAX_DURATION_S
PIXELS_PER_SECOND = human_cursor.PIXELS_PER_SECOND

_STEP_S = 0.03           # ~33 moves/s: one event per trail sample, no burst
_MAX_STEPS = 12          # EVERY step is a WebDriver round trip, not a sleep
# Hard wall-clock budget on top of the walk's duration.  A browser that stops
# answering used to hold the replay thread for the HTTP read timeout (measured:
# 120 s on ONE Input.dispatchMouseEvent, while the user was pressing stop), so
# the walk gives up instead of waiting the browser out.
_WALK_BUDGET_S = 0.75
_ATTR = "_looper_page_pointer"   # last page point this run moved to

# A click that lands on the SAME pixel every run is a bot tell as well, and
# desktop clicks are jittered for exactly that reason
# (player/action_handlers CLICK_JITTER_MIN/MAX).  The aim point varies INSIDE
# the element, so the element-based ladder, scroll and frame semantics stay.
JITTER_RATIO = 0.18      # fraction of the element's half-size
JITTER_MAX_PX = 8.0      # never further out than this
JITTER_MIN_PX = 2.0      # ... and never a "still dead centre" 0 px offset
JITTER_MIN_SIZE = 18.0   # a smaller target: its centre IS the honest aim


def screen_point(geometry, x: float, y: float):
    """Physical screen point of a viewport CSS point, or None without geometry.

    ``geometry`` is an ``actions.target_geometry`` reply: the viewport rect (CSS
    px) plus the element's centre in PHYSICAL screen px.  Those two pin the
    window's client-area origin, so any point inside the rect converts with the
    same numbers the pointer walks with - no window-position guesswork.
    """
    if not geometry:
        return None
    point = geometry.get("point")
    if not point:
        return None
    rect = geometry.get("rect")
    if not rect:
        return float(point[0]), float(point[1])
    try:
        left, top, width, height = (float(v) for v in rect[:4])
        dpr = float(geometry.get("dpr") or 1.0) or 1.0
        origin_x = float(point[0]) / dpr - (left + width / 2.0)
        origin_y = float(point[1]) / dpr - (top + height / 2.0)
        return (origin_x + float(x)) * dpr, (origin_y + float(y)) * dpr
    except (TypeError, ValueError):
        return None


def page_point(geometry, x: float, y: float):
    """Viewport CSS point of a PHYSICAL screen point - inverse of ``screen_point``.

    Used to tell the walk where the pointer already IS: the page's pointer has
    no position until its first move, so a walk that assumes the origin dragged
    the drawn trail in from the page corner and travelled a path the real
    pointer never took.
    """
    if not geometry:
        return None
    point = geometry.get("point")
    rect = geometry.get("rect")
    if not point or not rect:
        return None
    try:
        left, top, width, height = (float(v) for v in rect[:4])
        dpr = float(geometry.get("dpr") or 1.0) or 1.0
        origin_x = float(point[0]) / dpr - (left + width / 2.0)
        origin_y = float(point[1]) / dpr - (top + height / 2.0)
        return float(x) / dpr - origin_x, float(y) / dpr - origin_y
    except (TypeError, ValueError):
        return None


def glide_os(x: float, y: float) -> None:
    """Walk the REAL pointer to a screen point (the app's arrow rides it).

    Blocking and cosmetic, exactly like the desktop path, so it is started on
    its own thread beside ``walk_to``; it stays parked when the OS glide is
    disabled (``LOOPER_OS_CURSOR=off``, i.e. the test suite).
    """
    human_cursor.glide_os_cursor(x, y)


def _last_point(driver) -> tuple[float, float]:
    """Where this run's page pointer rests (browser default: the origin)."""
    return getattr(driver, _ATTR, None) or (0.0, 0.0)


def _remember(driver, x: float, y: float) -> None:
    try:
        setattr(driver, _ATTR, (float(x), float(y)))
    except Exception:
        pass


def seed_point(driver, x: float, y: float) -> None:
    """Tell the walk where the page's pointer currently rests."""
    _remember(driver, x, y)


def aim_point(rect) -> tuple[float, float]:
    """A point INSIDE ``rect`` for the pointer to land on, never dead centre.

    Desktop clicks are jittered (``action_handlers``); doing the same here keeps
    a replayed click from being the exact same pixel every pass.  Small targets
    keep their centre - a random offset on a 12 px icon would miss it.
    """
    try:
        x, y, w, h = (float(v) for v in rect[:4])
    except Exception:
        return 0.0, 0.0
    cx, cy = x + w / 2.0, y + h / 2.0
    if w < JITTER_MIN_SIZE or h < JITTER_MIN_SIZE:
        return cx, cy
    limit = min(JITTER_MAX_PX, max(JITTER_MIN_PX, JITTER_RATIO * min(w, h) / 2.0))
    limit = min(limit, w / 2.0 - 1.0, h / 2.0 - 1.0)
    if limit <= 0:
        return cx, cy
    return (min(max(cx + random.uniform(-limit, limit), x + 1.0), x + w - 1.0),
            min(max(cy + random.uniform(-limit, limit), y + 1.0), y + h - 1.0))


def _ease_in_out(t: float) -> float:
    return 2 * t * t if t < 0.5 else 1 - pow(-2 * t + 2, 2) / 2


def offset_steps(dx: float, dy: float, steps: int = 8) -> list[tuple[int, int]]:
    """Split a drag offset into eased steps that always sum to exactly (dx, dy).

    A drag that teleports from press to drop is as scripted as a teleporting
    click - and HTML5 / DnD-library targets that poll ``pointermove`` never see
    the gesture at all.  Each step is a delta for ActionChains.move_by_offset,
    so the last one lands on the recorded drop point exactly.
    """
    steps = max(1, min(24, int(steps or 1)))
    out: list[tuple[int, int]] = []
    sent_x = sent_y = 0      # whole pixels already handed to the driver
    for i in range(1, steps + 1):
        e = _ease_in_out(i / steps)
        target_x = int(round(dx if i == steps else dx * e))
        target_y = int(round(dy if i == steps else dy * e))
        step = (target_x - sent_x, target_y - sent_y)
        sent_x, sent_y = target_x, target_y
        if step != (0, 0):
            out.append(step)
    return out or [(int(round(dx)), int(round(dy)))]


def _send(driver, x: float, y: float) -> bool:
    """One trusted mouseMoved at viewport (x, y). False when CDP is unusable."""
    try:
        driver.execute_cdp_cmd("Input.dispatchMouseEvent", {
            "type": "mouseMoved",
            "x": int(round(x)),
            "y": int(round(y)),
            "button": "none",
            "buttons": 0,
        })
        return True
    except Exception as exc:
        logger.debug("Page pointer move unavailable: %s", exc)
        return False


def walk_to(driver, x: float, y: float, duration=None, speed: float = 1.0) -> float:
    """Travel the page's pointer to (x, y) along a curved, eased path.

    ``duration`` (seconds, already speed-scaled) paces the walk when the caller
    has one - the in-page overlay reports how long ITS cursor takes, and the
    two must move together or the drawn cursor arrives somewhere the page never
    saw it go.  Without one the desktop curve decides: distance / px-per-second,
    clamped.

    Returns the seconds spent walking (0.0 when the page could not be moved).
    Never raises.
    """
    try:
        speed = max(0.01, float(speed or 1.0))
        x1, y1 = float(x), float(y)
        x0, y0 = _last_point(driver)
        distance = math.hypot(x1 - x0, y1 - y0)
        if distance < 1.0:
            _send(driver, x1, y1)
            _remember(driver, x1, y1)
            return 0.0
        if duration is None:
            duration = min(MAX_DURATION_S,
                           max(MIN_DURATION_S, distance / PIXELS_PER_SECOND))
            duration /= speed
        duration = max(0.0, float(duration))
        steps = int(min(_MAX_STEPS, max(2, round(duration / _STEP_S)))) if duration \
            else 2
        step_s = duration / steps if duration else 0.0
        # A jittered midpoint is the "noisy hand": the same control-point bias
        # human_cursor uses for the OS glide.
        cx = (x0 + x1) / 2 + random.uniform(-0.12, 0.12) * distance
        cy = (y0 + y1) / 2 + random.uniform(-0.08, 0.08) * distance

        spent = 0.0
        deadline = time.monotonic() + duration + _WALK_BUDGET_S
        for step in range(1, steps + 1):
            if time.monotonic() > deadline:
                logger.debug("Page pointer walk cut short: the browser stopped "
                             "answering (%d of %d steps)", step - 1, steps)
                return spent
            e = _ease_in_out(step / steps)
            m = 1 - e
            px = m * m * x0 + 2 * m * e * cx + e * e * x1
            py = m * m * y0 + 2 * m * e * cy + e * e * y1
            if not _send(driver, px, py):
                return 0.0  # no CDP: the action runs exactly as before
            _remember(driver, px, py)
            if step_s:
                time.sleep(step_s)
                spent += step_s
        _send(driver, x1, y1)  # land exactly on the aim point
        _remember(driver, x1, y1)
        return spent
    except Exception as exc:  # never fatal: movement is cosmetic to the action
        logger.debug("Page pointer walk skipped: %s", exc)
        return 0.0
