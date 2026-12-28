"""Perlin-noise chain avatars: unique per chain, stable, tintable, in palette.

The System-chain (coworker) list and the agent bar both derive their avatar
from the chain id via chain_avatar_qicon; this pins the contract that makes
chains distinguishable in the bar's 26 px slot.
"""

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest  # noqa: E402
from PyQt5.QtCore import QBuffer, QIODevice  # noqa: E402
from PyQt5.QtGui import QColor, QImage  # noqa: E402
from PyQt5.QtWidgets import QApplication  # noqa: E402

from NGUI.widgets.chain_avatar import chain_avatar_qicon, chain_avatar_svg  # noqa: E402


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


def _digest(pixmap):
    buf = QBuffer()
    buf.open(QIODevice.WriteOnly)
    pixmap.save(buf, "PNG")
    return bytes(buf.data())


def test_same_seed_is_deterministic(app):
    a = chain_avatar_qicon("researcher", 26).pixmap(26, 26)
    b = chain_avatar_qicon("researcher", 26).pixmap(26, 26)
    assert _digest(a) == _digest(b)


def test_different_chains_are_distinguishable(app):
    a = chain_avatar_qicon("researcher", 26).pixmap(26, 26)
    b = chain_avatar_qicon("form_filler", 26).pixmap(26, 26)
    assert not a.isNull() and not b.isNull()
    assert _digest(a) != _digest(b)


def test_state_tint_changes_the_pattern(app):
    plain = chain_avatar_qicon("researcher", 26).pixmap(26, 26)
    red = chain_avatar_qicon("researcher", 26, "#ef4444").pixmap(26, 26)
    assert _digest(plain) != _digest(red)


def test_the_pattern_breathes_through_frames(app):
    """The avatar is always alive: consecutive frames move, the loop wraps."""
    from NGUI.widgets.chain_avatar import FRAMES

    f0 = _digest(chain_avatar_qicon("researcher", 32, None, 0).pixmap(32, 32))
    f1 = _digest(chain_avatar_qicon("researcher", 32, None, 1).pixmap(32, 32))
    fend = _digest(chain_avatar_qicon("researcher", 32, None, FRAMES).pixmap(32, 32))
    assert f0 != f1, "the texture must move between frames"
    assert f0 == fend, "the loop must wrap deterministically"


def _ink_bbox(pixmap):
    """Bounding box of everything painted (the disc and its texture)."""
    img = pixmap.toImage().convertToFormat(QImage.Format_ARGB32)
    xs, ys = [], []
    for y in range(img.height()):
        for x in range(img.width()):
            if (img.pixel(x, y) >> 24) & 0xFF > 24:
                xs.append(x)
                ys.append(y)
    assert xs, "avatar drew nothing at all"
    return min(xs), min(ys), max(xs), max(ys)


def test_svg_is_vector_and_stable(app):
    svg = chain_avatar_svg("researcher")
    assert svg.startswith("<svg") and "viewBox" in svg
    assert svg == chain_avatar_svg("researcher")


def test_avatars_are_centred_discs(app):
    """The noise is painted inside a disc centred in its pixmap: the agent
    bubble is concentric, so an off-centre disc reads as a drift."""
    size = 64
    for seed in ("researcher", "form_filler", "workspace-demo"):
        pm = chain_avatar_qicon(seed, size).pixmap(size, size)
        img = pm.toImage()
        x0, y0, x1, y1 = _ink_bbox(pm)
        assert abs((x0 + x1) / 2 - (size - 1) / 2) <= 1, (seed, x0, x1)
        assert abs((y0 + y1) / 2 - (size - 1) / 2) <= 1, (seed, y0, y1)
        assert (img.pixel(0, 0) >> 24) & 0xFF < 32          # corners: outside
        assert (img.pixel(size // 2, size // 2) >> 24) & 0xFF > 200


def test_each_agent_gets_its_own_generator_parameters():
    """Every recipe field must actually vary between agents.

    An md5 is 128 bits, so the parameters that were read from shifts near 128
    (shear, rotation) came out CONSTANT: every agent was the same cloud in a
    different colour.
    """
    from NGUI.widgets.chain_avatar import _params

    seeds = ("researcher", "form_filler", "workspace-demo", "alpha", "beta",
             "jobsearch", "linkedin")
    for key, spread in (("shear", 0.3), ("rot", 0.5), ("lacunarity", 0.1),
                        ("freq", 0.5), ("persistence", 0.05)):
        values = [_params(seed)[key] for seed in seeds]
        assert max(values) - min(values) > spread, (key, values)
    assert len({_params(seed)["ridge"] for seed in seeds}) == 2


def _hue_gap(a, b):
    gap = abs(a - b) % 360
    return min(gap, 360 - gap)


def test_every_avatar_is_painted_in_its_own_hue(app):
    """No fixed palette: the pattern follows the seed's identity colour, and
    the reserved red (the executing state) is never an idle avatar."""
    from NGUI.widgets.chain_avatar import chain_avatar_color

    size = 48
    hues = {}
    for seed in ("researcher", "form_filler", "workspace-demo", "alpha"):
        want = chain_avatar_color(seed).hue()
        assert 26 <= want <= 334, (seed, want)   # never the executing red
        img = chain_avatar_qicon(seed, size).pixmap(size, size) \
            .toImage().convertToFormat(QImage.Format_ARGB32)
        painted = []
        for y in range(size):
            for x in range(size):
                c = img.pixel(x, y)
                if (c >> 24) & 0xFF < 200:
                    continue
                col = QColor(c)
                if col.value() < 40 or col.hue() < 0:
                    continue                    # the dark rim: too dim to read
                painted.append(col.hue())
        assert painted, seed
        close = sum(1 for h in painted if _hue_gap(h, want) <= 24)
        assert close > 0.85 * len(painted), (seed, want)
        hues[seed] = want
    assert len(set(hues.values())) >= 3, hues       # not one palette for all
