"""Human-like OS pointer movement for the paths that really click on screen.

Desktop sequences walk the pointer through a noisy Bezier before every click
(``base_bot.human_mouse_move``); a caller that drives the OS pointer directly
(``handle_ops``) uses this one glide so the feel cannot drift between them.

Web paths ARE callers: a web run shows the same app arrow, so web replay glides
this same pointer to the page point the action is about to hit
(``player/web/human_pointer.glide_os``) - the page cursor alone was a second,
foreign cursor inside the browser window.  The page's OWN pointer still travels
too, as trusted CDP moves from ``player/web/human_pointer.walk_to``, and both
reuse the duration constants below so they cannot drift apart.

``LOOPER_OS_CURSOR=off`` parks the pointer (the test suite pins it, so a
fake-driver run never hijacks the developer's mouse).
"""
from __future__ import annotations

import logging
import math
import os
import random
import time

logger = logging.getLogger(__name__)

# Glide parameters.  Hardware is never the ideal on paper: a real clock, a
# slow compositor and a 120 Hz display all change how this reads, so keep the
# knobs here instead of inlining magic numbers at every call site.
MIN_DURATION_S = 0.18   # shortest travel (a nearby button still reads as motion)
MAX_DURATION_S = 0.55   # longest travel - further reads as "scripted slow"
PIXELS_PER_SECOND = 1600.0  # distance -> duration

# One cubic, walked in real time.  The cursor arrow polls the pointer at ~60 Hz,
# so a path DELIVERED faster than that is invisible to it: the head only ever
# sees two arbitrary samples of the curve, which is exactly what made the
# playback arrow turn in sudden jerks while recording (a live stream of real
# hand movement) looked fine.
STEPS_PER_SECOND = 120.0


def moves_enabled() -> bool:
    """True when this run may move the real pointer."""
    return os.environ.get("LOOPER_OS_CURSOR", "").strip().lower() not in (
        "off", "0", "false", "no")


def pointer_position():
    """Where the real pointer is right now, or None (no pointer, locked session)."""
    try:
        import pyautogui
        pos = pyautogui.position()
        return float(pos[0]), float(pos[1])
    except Exception:
        return None


def duration_for(distance: float) -> float:
    """Travel time for a distance - the ONE curve desktop and web share."""
    return min(MAX_DURATION_S,
               max(MIN_DURATION_S, float(distance) / PIXELS_PER_SECOND))


def _ease(u: float) -> float:
    """Smoothstep: speed starts and ends at zero, with no step in between."""
    return u * u * (3.0 - 2.0 * u)


def glide_path(start, end):
    """Points of ONE continuous cubic Bezier from ``start`` to ``end``.

    Two separate moveTo legs (what this used to do) met at a midpoint with
    opposite ease curves: the pointer nearly stopped there and came out in a
    new direction, so the arrow tracking it had to turn on the spot.  A single
    cubic has continuous curvature, so the head has a direction to follow the
    whole way.
    """
    (x0, y0), (x1, y1) = (float(start[0]), float(start[1])), \
                         (float(end[0]), float(end[1]))
    dx, dy = x1 - x0, y1 - y0
    distance = math.hypot(dx, dy)
    if distance < 1.0:
        return [(x1, y1)]
    # Perpendicular bend: a fraction of the distance, so short hops stay
    # almost straight and long travel arcs the way a hand does - and BOTH
    # control points sit on the same side, which keeps the curvature from
    # flipping halfway.
    bend = random.uniform(-0.12, 0.12)
    c1 = (x0 + dx * 0.33 - dy * bend, y0 + dy * 0.33 + dx * bend)
    c2 = (x0 + dx * 0.66 - dy * bend, y0 + dy * 0.66 + dx * bend)
    steps = int(max(12, min(90, round(duration_for(distance) * STEPS_PER_SECOND))))
    points = []
    for i in range(1, steps + 1):
        t = _ease(i / steps)
        m = 1.0 - t
        points.append((
            m * m * m * x0 + 3 * m * m * t * c1[0] + 3 * m * t * t * c2[0] + t * t * t * x1,
            m * m * m * y0 + 3 * m * m * t * c1[1] + 3 * m * t * t * c2[1] + t * t * t * y1,
        ))
    points[-1] = (x1, y1)          # land exactly, no float drift
    return points


def glide_os_cursor(x: float, y: float) -> None:
    """Walk the real pointer to (x, y) along one curved, eased path, live.

    The points are stepped over ``duration_for(distance)`` instead of being
    fired as fast as Python can loop, so anything watching the pointer (the app
    arrow, an app's own hover handling) sees the curve, not two samples of it.
    Purely cosmetic: every caller has already decided WHICH element to act on by
    identity, so a coordinate a few pixels off only LOOKS off.  Never raises -
    a failsafe corner (pyautogui trips on one), a locked session or a headless
    display must not fail the action.
    """
    if not moves_enabled():
        return
    try:
        import pyautogui
    except Exception:  # pyautogui is optional for a pure-JS replay
        return
    try:
        x, y = float(x), float(y)
        # NEVER clamp to the primary screen: a browser on a monitor placed LEFT
        # of it sits at negative coordinates, and clamping dragged the pointer
        # to x=0 (measured: -748 -> 0) - i.e. onto the wrong display entirely.
        # The virtual desktop is the real bound, and the OS applies it itself.
        if not (math.isfinite(x) and math.isfinite(y)):
            return
        start_x, start_y = pyautogui.position()
        distance = math.hypot(x - start_x, y - start_y)
        if distance < 3:
            pyautogui.moveTo(x, y, _pause=False)
            return
        points = glide_path((start_x, start_y), (x, y))
        duration = duration_for(distance)
        started = time.perf_counter()
        for i, (px, py) in enumerate(points, start=1):
            pyautogui.moveTo(px, py, _pause=False)
            # Sleep to the point's SLOT on the clock, so a slow frame is caught
            # up instead of stretching the whole travel.
            ahead = started + duration * i / len(points) - time.perf_counter()
            if ahead > 0:
                time.sleep(ahead)
    except Exception as exc:  # no pointer, failsafe corner, ... - never fatal
        logger.debug("OS cursor glide skipped: %s", exc)
