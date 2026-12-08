"""Tabler icons as TRUE vector QIcons (any size, any device pixel ratio).

``pytablericons`` only hands back a PIL raster baked at one pixel size, so every
icon was frozen at the size it was created with: on another scale factor - or
when a widget asked for a larger icon - Qt upscaled that bitmap and the glyph
went pixelated (pygame even had to parse the SVG to make the raster).

The package ships the SVG sources it renders from, so this module keeps them as
vectors: a ``QIconEngine`` renders the path at whatever size and DPR the widget
asks for, which stays sharp through a monitor change, a scale change or a
plain resize.  The old raster path survives only as a loud fallback for a build
where QtSvg is unavailable.
"""
import logging
import os

from PyQt5.QtCore import QByteArray, QRectF, QSize, Qt
from PyQt5.QtGui import (
    QGuiApplication,
    QIcon,
    QIconEngine,
    QImage,
    QPainter,
    QPixmap,
)

from .constants import TEXT_COLOR

logger = logging.getLogger(__name__)

try:
    from PyQt5.QtSvg import QSvgRenderer
except Exception:  # pragma: no cover - QtSvg ships with PyQt5
    QSvgRenderer = None


#: name + colour -> recoloured SVG source, so a repainted button never re-reads
#: the package file.
_SVG_CACHE = {}


def _screen_dpr() -> float:
    try:
        screen = QGuiApplication.primaryScreen()
        return float(screen.devicePixelRatio()) if screen is not None else 1.0
    except Exception:
        return 1.0


def _icon_file(name):
    """The SVG file the Tabler enum *name* points at (None when unknown)."""
    from pytablericons import OutlineIcon
    icon = name if not isinstance(name, str) else getattr(OutlineIcon, name, None)
    if icon is None:
        return None, None
    import pytablericons
    return icon, os.path.join(os.path.dirname(pytablericons.__file__),
                              "icons", "outline", icon.value)


def _svg_source(name, color):
    """Recoloured SVG bytes for Tabler icon *name* (None when unknown)."""
    key = (name if isinstance(name, str) else getattr(name, "name", name), color)
    if key in _SVG_CACHE:
        return _SVG_CACHE[key]
    _icon, path = _icon_file(name)
    if not path or not os.path.exists(path):
        _SVG_CACHE[key] = None
        return None
    with open(path, "r", encoding="utf-8") as fh:
        svg = fh.read()
    # Tabler ships stroke="currentColor", which QSvgRenderer cannot resolve.
    svg = svg.replace("currentColor", color)
    data = svg.encode("utf-8")
    _SVG_CACHE[key] = data
    return data


class SvgIconEngine(QIconEngine):
    """Paints an SVG document at whatever size / DPR Qt asks for.

    ``pad`` shrinks the glyph inside its box (the node cards inset their icons
    by a couple of pixels), and travels with the engine so every size gets the
    same optical padding.
    """

    def __init__(self, svg, pad=0.0):
        super().__init__()
        self._svg = svg
        self._pad = float(pad)
        self._renderer = QSvgRenderer(QByteArray(svg)) if QSvgRenderer else None

    # -- QIconEngine ---------------------------------------------------
    def clone(self):
        return SvgIconEngine(self._svg, self._pad)

    def isNull(self):
        return self._renderer is None or not self._renderer.isValid()

    def paint(self, painter, rect, mode, state):
        if self._renderer is None or not self._renderer.isValid():
            return
        painter.setRenderHint(QPainter.Antialiasing, True)
        painter.setRenderHint(QPainter.SmoothPixmapTransform, True)
        pad = self._pad
        self._renderer.render(painter, QRectF(rect).adjusted(pad, pad, -pad, -pad))

    def _render_pixmap(self, size, scale):
        """Rasterize at the REQUESTED scale, never at a guessed one."""
        dpr = max(1.0, float(scale or 1.0))
        width = max(1, int(round(size.width() * dpr)))
        height = max(1, int(round(size.height() * dpr)))
        pixmap = QPixmap(width, height)
        pixmap.fill(Qt.transparent)
        if self._renderer is not None and self._renderer.isValid():
            painter = QPainter(pixmap)
            painter.setRenderHint(QPainter.Antialiasing, True)
            painter.setRenderHint(QPainter.SmoothPixmapTransform, True)
            pad = self._pad * dpr
            self._renderer.render(
                painter,
                QRectF(0, 0, width, height).adjusted(pad, pad, -pad, -pad))
            painter.end()
        try:
            pixmap.setDevicePixelRatio(dpr)
        except Exception:
            pass
        return pixmap

    def pixmap(self, size, mode, state):
        """Render at the screen's DPR and tag the result, so no upscaling."""
        return self._render_pixmap(size, _screen_dpr())

    def scaledPixmap(self, size, mode, state, scale):
        """Qt asks for a target monitor scale explicitly here."""
        return self._render_pixmap(size, scale)


def svg_qicon(svg, size=16, pad=0.0) -> QIcon:
    """A QIcon backed by raw SVG bytes: sharp at every size and DPI."""
    if isinstance(svg, str):
        svg = svg.encode("utf-8")
    return QIcon(SvgIconEngine(svg, pad))


def tabler_qicon(name, size=16, color=None, pad=0) -> QIcon:
    """Tabler outline icon *name* (e.g. "REFRESH") as a VECTOR QIcon.

    *name* may also be an ``OutlineIcon`` member, which is what the node-card
    helpers pass in.
    """
    if color is None:
        color = TEXT_COLOR
    if QSvgRenderer is None:
        logger.warning(
            "QtSvg is missing: Tabler icons fall back to a fixed-size raster")
        return _raster_tabler_qicon(name, size, color)
    try:
        svg = _svg_source(name, color)
        if not svg:
            logger.warning("no SVG source for Tabler icon %r", name)
            return QIcon()
        return QIcon(SvgIconEngine(svg, pad))
    except Exception:
        logger.warning("tabler_qicon(%r) could not load its vector source",
                       name, exc_info=True)
        return _raster_tabler_qicon(name, size, color)


def _raster_tabler_qicon(name, size=16, color=None):
    """Fallback only: bake one bitmap size (pixelated when scaled)."""
    if color is None:
        color = TEXT_COLOR
    try:
        from pytablericons import TablerIcons, OutlineIcon
        enum = name if not isinstance(name, str) else getattr(OutlineIcon, name, None)
        if enum is None:
            return QIcon()
        img = TablerIcons.load(enum, size=int(size), color=color)
        try:
            return QIcon(img.toqpixmap())
        except Exception:
            rgba = img.convert("RGBA")
            data = rgba.tobytes("raw", "RGBA")
            qimg = QImage(data, rgba.width, rgba.height, QImage.Format_RGBA8888)
            return QIcon(QPixmap.fromImage(qimg))
    except Exception:
        logger.debug("raster tabler icon (%s) failed", name, exc_info=True)
        return QIcon()


#: points of a solid triangle per direction, in a 14x14 box
_TRIANGLE_POINTS = {
    "LEFT": "11,1 3,7 11,13",
    "RIGHT": "3,1 11,7 3,13",
    "UP": "1,11 7,3 13,11",
    "DOWN": "1,3 7,11 13,3",
}


def triangle_qicon(direction, size=14, color=None) -> QIcon:
    """Solid triangle toggle glyph as a vector (was a baked 14px bitmap)."""
    if color is None:
        color = TEXT_COLOR
    points = _TRIANGLE_POINTS.get(str(direction).upper(), _TRIANGLE_POINTS["DOWN"])
    svg = (
        '<svg xmlns="http://www.w3.org/2000/svg" width="14" height="14" '
        'viewBox="0 0 14 14"><polygon points="%s" fill="%s"/></svg>'
        % (points, color)
    )
    return svg_qicon(svg, size)
