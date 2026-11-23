"""Perlin-noise avatars for chains / workspaces (coworkers).

Each seed hashes to its OWN noise recipe - frequency, octaves, persistence,
lacunarity, contrast, bias, offsets, rotation, shear, domain warp, ridged or
billowy, and its own hue - and the avatar is that noise painted inside a disc.
Same seed -> same avatar everywhere (coworker list, overlay header, agent bar);
different seeds read as different textures even at the agent bar's 26 px slot.

The noise is real 2-D Perlin (gradient noise with quintic interpolation), not
a hashed-cell grid: neighbouring pixels belong together, so the texture keeps
its character when it is scaled.  It is generated live in one vectorised numpy
pass (~0.5 ms at avatar size), so the pattern can be animated on a CLOCK
instead of stepping through pre-rendered frames.

Time is a float: pass the value from frame_at(seconds) and the texture flows
continuously - no frame index, no steps, no cache to thrash.

A *tint* re-maps the palette (the agent bar passes its executing red), so the
same texture also carries the run state.
"""

import base64
import functools
import hashlib
import math

import numpy as np
from PyQt5.QtCore import QBuffer, QIODevice, Qt
from PyQt5.QtGui import QColor, QIcon, QImage, QPixmap

# The palette is per seed (see _ramp): its own hue, dark end -> bright end.
# Only the red band is reserved - red means "executing" on the surfaces that
# show these avatars.
_RESERVED_HUE = (26, 334)

# One full drift loop, in "frames" (loop units) and in wall-clock seconds.
# The same seed always walks the same loop, so the motion is its identity too.
FRAMES = 8
LOOP_SECONDS = 4.5

# 2-D gradient set for the Perlin lattice (8 directions).
_GRAD = np.array(((1, 1), (-1, 1), (1, -1), (-1, -1),
                  (1, 0), (-1, 0), (0, 1), (0, -1)), dtype=np.float64)


def frame_at(seconds: float) -> float:
    """Loop position (in FRAMES units) for an avatar's running clock."""
    return (float(seconds) / LOOP_SECONDS) * FRAMES


def _bits(seed: str) -> int:
    try:
        return int(hashlib.md5(str(seed).encode("utf-8")).hexdigest(), 16)
    except Exception:
        return sum(ord(ch) for ch in str(seed))


def _params(seed: str) -> dict:
    """The seed's noise recipe: what makes this avatar recognisable.

    Every value is hashed out of the id, so two chains never share a recipe
    by accident and nothing changes between runs.
    """
    h = _bits(seed)

    def unit(shift, mod=1000):
        return ((h >> shift) % mod) / mod

    # An md5 is 128 bits: a shift past ~120 leaves one bit (or nothing), so the
    # late parameters - shear and rotation - came out CONSTANT for every agent.
    # Those read from a second hash instead, which has its own low bits.
    h2 = _bits(str(seed) + "|recipe")

    def unit2(shift, mod=1000):
        return ((h2 >> shift) % mod) / mod

    return {
        "freq": 1.6 + 3.4 * unit(3),        # blobs across the disc
        "octaves": 2 + (h >> 11) % 3,       # 2 .. 4 layers of detail
        "persistence": 0.40 + 0.32 * unit(17),
        "lacunarity": 1.7 + 0.9 * unit(101),  # how fast detail shrinks per layer
        "contrast": 1.1 + 1.8 * unit(31),   # how hard the mix flips ends
        "bias": 0.42 + 0.16 * unit(43),     # bright-leaning or dark-leaning
        "ox": 0.37 + 97.0 * unit(53),       # lattice offsets
        "oy": 0.71 + 89.0 * unit(61),
        "drift": 0.8 + 2.4 * unit(71),      # how far the texture wanders a loop
        "phase": 6.283185 * unit(91),       # where in the loop it starts
        # ── The generator itself, also per agent ──────────────────────
        # These are what make two agents read as different KINDS of noise
        # rather than the same cloud in two colours.
        "hue": _seed_hue(h),                # its own colour, red band excluded
        "ridge": unit(107) < 0.38,          # sharp crests instead of soft blobs
        "warp": 0.9 * max(0.0, unit(113) - 0.35),   # swirls the lattice
        "shear": -0.55 + 1.1 * unit2(9),    # bands <-> blobs (anisotropy)
        "rot": 3.141593 * unit2(21),        # lattice rotation
    }


def _seed_hue(h: int) -> float:
    """The seed's hue, 0..360, with the executing-red band pushed out."""
    hue = h % 360
    if hue < _RESERVED_HUE[0] or hue > _RESERVED_HUE[1]:
        hue = (hue + 62) % 360
    return float(hue)


@functools.lru_cache(maxsize=256)
def _perm(seed: str) -> tuple:
    """Deterministic 512-entry permutation table (a seeded Fisher-Yates)."""
    h = _bits(seed) or 1
    p = list(range(256))
    for i in range(255, 0, -1):
        h = (h * 6364136223846793005 + 1442695040888963407) & ((1 << 64) - 1)
        j = (h >> 33) % (i + 1)
        p[i], p[j] = p[j], p[i]
    return tuple(p + p)


@functools.lru_cache(maxsize=256)
def _perm_np(seed: str):
    """The seed's permutation table as a read-only int64 array."""
    arr = np.asarray(_perm(seed), dtype=np.int64)
    arr.flags.writeable = False
    return arr


def _noise_field(perm, x, y):
    """2-D Perlin gradient noise over whole arrays, roughly in [-1, 1]."""
    xi0 = np.floor(x)
    yi0 = np.floor(y)
    xf = x - xi0
    yf = y - yi0
    xi = xi0.astype(np.int64) & 255
    yi = yi0.astype(np.int64) & 255
    u = xf * xf * xf * (xf * (xf * 6.0 - 15.0) + 10.0)
    v = yf * yf * yf * (yf * (yf * 6.0 - 15.0) + 10.0)
    aa = perm[perm[xi] + yi]
    ba = perm[perm[xi + 1] + yi]
    ab = perm[perm[xi] + yi + 1]
    bb = perm[perm[xi + 1] + yi + 1]

    def dot(hh, dx, dy):
        g = _GRAD[hh & 7]
        return g[..., 0] * dx + g[..., 1] * dy

    x1 = dot(aa, xf, yf) + u * (dot(ba, xf - 1.0, yf) - dot(aa, xf, yf))
    x2 = dot(ab, xf, yf - 1.0) + u * (dot(bb, xf - 1.0, yf - 1.0)
                                      - dot(ab, xf, yf - 1.0))
    return x1 + v * (x2 - x1)


def _ramp(seed: str, tint):
    """(dark, light) ends of the mix: the seed's own hue, or a tinted one."""
    if tint is None:
        hue = _params(seed)["hue"]
        return (QColor.fromHsv(int(hue), 205, 58),
                QColor.fromHsv(int((hue + 22) % 360), 215, 242))
    base = QColor(tint)
    return base.darker(240), base.lighter(125)


def _render(seed: str, size: int, tint_name, frame: float = 0.0) -> QImage:
    """The avatar at *frame*: per-seed Perlin inside a feathered disc.

    *frame* is a FLOAT position on the seed's loop (frame_at(seconds)): the
    lattice offsets orbit, the frequency breathes and the balance between dark
    blue and cyan shifts, so the avatar looks alive without ever losing its
    identity.  Fractional values are the whole point - the animation advances
    by a sliver of the loop, so the flow has no visible steps.

    Not cached: every animated call is a new position (see _still for the
    handful of surfaces that only ever draw frame 0).
    """
    size = max(8, int(size))
    lo, hi = _ramp(seed, QColor(tint_name) if tint_name else None)
    p = _params(seed)
    perm = _perm_np(seed)
    idx = np.arange(size, dtype=np.float64)
    mid = (size - 1) / 2.0
    radius = size / 2.0 - 0.5
    dist = np.hypot(idx[None, :] - mid, idx[:, None] - mid)
    edge = radius - dist

    angle = 6.283185 * ((float(frame) / FRAMES) % 1.0) + p["phase"]
    f0 = p["freq"] * (1.0 + 0.12 * math.cos(angle))
    ox = p["ox"] + p["drift"] * math.cos(angle)
    oy = p["oy"] + p["drift"] * math.sin(angle)
    bias = p["bias"] + 0.08 * math.sin(angle * 2.0)

    grid_x = idx[None, :] / size - 0.5
    grid_y = idx[:, None] / size - 0.5
    # Rotation + shear: this agent's lattice is its own (bands, blobs, diagonal
    # grain), not everyone else's cloud at a different angle.
    cos_r, sin_r = math.cos(p["rot"]), math.sin(p["rot"])
    grid_x, grid_y = (grid_x * cos_r - grid_y * sin_r,
                      (grid_x * sin_r + grid_y * cos_r) * (1.0 + p["shear"]))
    if p["warp"] > 0.02:
        # Domain warp: the blobs curl instead of sitting on a regular lattice.
        warp_x = _noise_field(perm, grid_x * 2.1 + 5.3, grid_y * 2.1 - 3.7)
        warp_y = _noise_field(perm, grid_x * 2.1 - 7.1, grid_y * 2.1 + 9.2)
        grid_x = grid_x + p["warp"] * warp_x
        grid_y = grid_y + p["warp"] * warp_y
    total = np.zeros((size, size))
    amp = 1.0
    norm = 0.0
    f = f0
    for layer in range(p["octaves"]):
        # Each octave drifts a little out of step with the others, so the
        # detail flows THROUGH the blobs instead of the whole face sliding as
        # one piece: that is what separates motion from a moving picture.
        slide = 1.0 + 0.35 * math.sin(angle * 3.0 + layer)
        total += amp * _noise_field(perm, grid_x * f * slide + ox,
                                    grid_y * f * slide + oy)
        norm += amp
        amp *= p["persistence"]
        f *= p["lacunarity"]

    n = total / norm
    if p["ridge"]:
        # Ridged noise: |n| folded over, so the field gets crests and valleys
        # instead of rounded blobs.  Same seed -> same mountain range.
        n = 1.0 - 2.0 * np.abs(n)
    t = 0.5 + 0.5 * np.clip(n * p["contrast"], -1.0, 1.0)
    t = np.clip(t + (bias - 0.5), 0.0, 1.0)
    # Dark rim: the face is lit from the middle, so it still reads as a disc
    # (and keeps the dark-blue end of the palette visible).
    shade = 0.55 + 0.45 * (1.0 - np.clip(dist / radius, 0.0, 1.0) ** 2)

    def channel(base, span):
        return np.clip((base + span * t) * shade, 0.0, 255.0).astype(np.uint32)

    alpha = (np.clip(edge + 0.5, 0.0, 1.0) * 255.0).astype(np.uint32)
    # Format_ARGB32 packs 0xAARRGGBB - r in the high colour byte.
    argb = ((alpha << 24) | (channel(lo.red(), hi.red() - lo.red()) << 16)
            | (channel(lo.green(), hi.green() - lo.green()) << 8)
            | channel(lo.blue(), hi.blue() - lo.blue()))
    # Written into the QImage's own buffer (no borrowed bytes to outlive).
    img = QImage(size, size, QImage.Format_ARGB32)
    view = img.bits()
    view.setsize(argb.nbytes)
    memoryview(view).cast("B")[:] = argb.tobytes()
    return img


@functools.lru_cache(maxsize=256)
def _still(seed: str, size: int, tint_name) -> QImage:
    """Frame 0 for the surfaces that do not animate (lists, headers, export)."""
    return _render(seed, size, tint_name, 0.0)


def chain_avatar_color(seed: str) -> QColor:
    """The seed's theme colour: its own hue (anywhere but the state red).

    The agent bar paints its fog and fill with this, so the surface and the
    face are the same identity.  Kept bright enough to read as a glow.
    """
    return QColor.fromHsv(int(round(_params(seed)["hue"])), 200, 235)


def chain_avatar_svg(seed: str, size: int = 96) -> str:
    """Standalone SVG (the rendered avatar embedded) for HTML views / export."""
    buf = QBuffer()
    buf.open(QIODevice.WriteOnly)
    _still(seed, int(size), None).save(buf, "PNG")
    data = base64.b64encode(bytes(buf.data())).decode("ascii")
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {size} {size}"'
        f' width="{size}" height="{size}">'
        f'<image width="{size}" height="{size}" href="data:image/png;base64,'
        f'{data}"/></svg>'
    )


def chain_avatar_qicon(seed: str, size: int = 18, color=None,
                       frame: float = 0.0) -> QIcon:
    """Render chain *seed*'s noise avatar as a QIcon.

    *color* re-maps the palette (the agent bar passes its executing red) so the
    same texture still carries the idle/executing signal; None keeps the
    dark-blue -> cyan avatar palette.  *frame* is a position on the seed's
    animation loop (see FRAMES / frame_at) - fractional values are what make
    the live animation smooth; 0 is the still every other surface shows.
    """
    tint = QColor(color).name() if color is not None else None
    img = (_still(seed, int(size), tint) if not frame
           else _render(seed, int(size), tint, float(frame)))
    return QIcon(QPixmap.fromImage(img))


if __name__ == "__main__":
    # Self-check: deterministic, per-seed distinct, disc-shaped, themed.
    import os

    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PyQt5.QtWidgets import QApplication

    _app = QApplication([])
    _a = _render("alpha", 32, None)
    assert _a.size().width() == 32
    assert _a.pixel(0, 0) >> 24 == 0, "corners must stay outside the disc"
    assert _a.pixel(16, 16) >> 24 > 200, "the disc must be painted"
    _again = _render("alpha", 32, None)      # bound: bits() borrows the buffer
    assert bytes(_again.bits().asstring(32 * 32 * 4)) == \
        bytes(_a.bits().asstring(32 * 32 * 4)), "same seed must not drift"
    assert _render("alpha", 32, None) != _render("beta", 32, None)
    assert chain_avatar_color("alpha").hue() != chain_avatar_color("beta").hue()
    # The loop: the flow is continuous (fractional positions move it), frame 0
    # is stable, and a full loop wraps cleanly.
    assert _render("alpha", 32, None, 0.0) != _render("alpha", 32, None, 1.0)
    assert _render("alpha", 32, None, 0.0) != _render("alpha", 32, None, 0.25)
    assert _render("alpha", 32, None, FRAMES) == _render("alpha", 32, None, 0.0)
    print("chain_avatar self-check OK")
