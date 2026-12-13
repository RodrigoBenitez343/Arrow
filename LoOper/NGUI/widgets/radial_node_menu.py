"""Radial node menu: the special-node cards, fanned around the cursor.

A right-click on the empty canvas pops this up instead of a flat QMenu: every
node type from the right-hand toolbar becomes a colored dot on a ring around
the cursor, drawn with the same glyph the toolbar card uses.  The dots burst
out of the cursor on open.  Hovering a dot expands it into the full card
(glyph + label) and pushes its neighbours aside — they ease outward and are
never covered by the card.  Pressing a card spawns that node type at the
right-click position and closes the menu.

``ponytail:`` one self-painting widget + one shared card list.  No child
widgets, no layouts, no QMenu subclassing.
"""

import logging
import math

from PyQt5.QtCore import (QEasingCurve, QPointF, QRect, QRectF, QSize, Qt,
                          QVariantAnimation)
from PyQt5.QtGui import QColor, QFont, QPainter, QPen, QPixmap
from PyQt5.QtWidgets import QWidget

from ..constants import ACCENT_COLOR, DANGER_COLOR, TEXT_COLOR
from ..dialogs.record_target import ask_record_target
from ..i18n import _
from .collapsible_toolbar import (CARD_FONT_PX, CARD_HEIGHT, CARD_ICON,
                                  CARD_RADIUS, get_node_icon,
                                  special_node_cards)
from .ui_motion import motion_enabled

logger = logging.getLogger(__name__)

#: Card method sentinel: the Record card opens a chooser instead of calling a
#: ``GraphViewWidget.add_*_node`` factory.
RECORD = "__record__"

#: Idle dot glyph size (the expanded card uses CARD_ICON, like the toolbar).
DOT_GLYPH = 18
#: Hover expansion, in ms.  Short enough to feel attached to the cursor.
EXPAND_MS = 110
#: Opening: the dots burst out of the cursor while the menu fades in.
OPEN_MS = 160
#: Clearance kept between an expanded card and the dots it pushes aside.
PUSH_GAP = 6
#: How far the two dots next to an open card drift outward out of its way.
PUSH_RADIAL = 11.0


class RadialNodeMenu(QWidget):
    """Frameless popup: node-type dots on a ring, hovered one becomes a card."""

    RING = 92          # cursor-to-dot distance
    DOT = 34           # idle dot diameter
    CARD_W = 116       # expanded card (same height as the toolbar card)
    CARD_H = CARD_HEIGHT
    GUTTER = 30        # left column the card's glyph is centred in (toolbar look)
    GLYPH = CARD_ICON
    EXTENT = 196       # half the window: ring + card + push + margin

    def __init__(self, graph_view, click_scene_pos=None):
        # Owned by the main window (not a parentless popup): an unparented
        # Qt.Popup is placed by the platform in PRIMARY-screen coordinates, so
        # on a multi-monitor setup it landed on the primary display instead of
        # the one the window lives on.  Qt.Popup still makes this a window, so
        # setGeometry() keeps taking global screen coordinates.
        parent = graph_view.window() if graph_view is not None else None
        super().__init__(parent, Qt.Popup | Qt.FramelessWindowHint
                         | Qt.NoDropShadowWindowHint)
        self.graph_view = graph_view
        # Raw scene position (QPointF or [x, y]): the GraphViewWidget factories
        # normalize it themselves (_resolve_creation_pos).
        self._scene_pos = click_scene_pos
        self._cards = self._menu_cards()
        self._hover = -1
        self._prev = -1
        self._hover_t = 0.0       # 0 = dot, 1 = full card
        self._open_t = 1.0        # 0 = still at the cursor, 1 = ring deployed
        self._anim = None
        self._open_anim = None
        self._center = QPointF(self.EXTENT, self.EXTENT)
        self.setAttribute(Qt.WA_TranslucentBackground)
        self.setAttribute(Qt.WA_DeleteOnClose)
        self.setMouseTracking(True)
        self._glyphs = []
        for _label, ntype, _color, _method, _tip in self._cards:
            pm = get_node_icon(ntype, 96).pixmap(QSize(96, 96))
            try:
                pm.setDevicePixelRatio(1.0)   # source image only, see DraggableButton
            except Exception:
                pass
            self._glyphs.append(pm)
        self._font = QFont()
        self._font.setPixelSize(CARD_FONT_PX)
        self._font.setWeight(QFont.DemiBold)

    # -- cards -------------------------------------------------------------
    def _menu_cards(self):
        """The toolbar's special-node cards, except Web: this menu offers
        RECORDING there, so the user picks a web session or a desktop sequence
        in the chooser instead of receiving a web node outright."""
        cards = []
        for label, ntype, color, method, tip in special_node_cards():
            if ntype == "web_sequence":
                cards.append((_("Record"), "record", DANGER_COLOR, RECORD,
                              _("Record a Web or Desktop Sequence")))
            else:
                cards.append((label, ntype, color, method, tip))
        return cards

    # -- placement ---------------------------------------------------------
    def show_at(self, anchor):
        """Open with the hub EXACTLY under *anchor* — the mouse tip.

        ``winId()`` runs BEFORE the geometry on purpose: a window whose native
        handle is only created inside ``show()`` ignores the position set
        beforehand and lands at Windows' default spot (~150,288 — the primary
        screen), which is what parked this menu on the main display while the
        app sat on another monitor.  Creating the handle first makes the
        placement stick (measured: requested 2460,200 -> real HWND 2460,200).
        """
        self.winId()
        size = self.EXTENT * 2
        x = anchor.x() - self.EXTENT
        y = anchor.y() - self.EXTENT
        self.setGeometry(QRect(x, y, size, size))
        self._center = QPointF(anchor.x() - x, anchor.y() - y)
        self.show()
        self.raise_()
        self.setFocus()                   # wheel / Enter act on the menu
        self._animate_open()

    def _animate_open(self):
        """Burst the dots out of the cursor; a no-op when motion is off."""
        if not motion_enabled():
            self._open_t = 1.0
            return
        self._open_t = 0.0
        anim = QVariantAnimation(self)
        anim.setDuration(OPEN_MS)
        anim.setStartValue(0.0)
        anim.setEndValue(1.0)
        anim.setEasingCurve(QEasingCurve.OutCubic)
        anim.valueChanged.connect(self._on_open_value)
        self._open_anim = anim
        anim.start()

    def _on_open_value(self, value):
        self._open_t = float(value)
        self.update()

    def _open_scale(self):
        """Ring radius factor: dots start at the cursor and fly outward."""
        return 0.25 + 0.75 * self._open_t

    def _dot_centers(self):
        """Undeformed ring positions (before any card pushes dots aside)."""
        n = max(1, len(self._cards))
        r = self.RING * self._open_scale()
        out = []
        for i in range(n):
            a = -math.pi / 2 + 2 * math.pi * i / n   # first dot straight up
            out.append(QPointF(self._center.x() + r * math.cos(a),
                               self._center.y() + r * math.sin(a)))
        return out

    def _item_rect(self, pos, t):
        # The dots grow with the menu, so the burst does not start as a blob
        # of full-size dots piled on the cursor.
        k = 0.55 + 0.45 * self._open_t
        w = (self.DOT + (self.CARD_W - self.DOT) * t) * k
        h = (self.DOT + (self.CARD_H - self.DOT) * t) * k
        return QRectF(pos.x() - w / 2.0, pos.y() - h / 2.0, w, h)

    # -- layout: the open card pushes its neighbours ------------------------
    def _item_scale(self, i):
        """How far item *i* is expanded right now: 0 = dot, 1 = full card."""
        if i == self._hover:
            return self._hover_t
        if i == self._prev:
            return max(0.0, 1.0 - self._hover_t)
        return 0.0

    def _open_cards(self):
        """(index, rect) for each card on screen: the hovered one growing and
        the previous one still collapsing."""
        rigid = self._dot_centers()
        cards = []
        for idx in (self._hover, self._prev):
            if 0 <= idx < len(rigid):
                cards.append((idx, self._item_rect(rigid[idx],
                                                   self._item_scale(idx))))
        return cards

    def _pushed(self, pos, card):
        """Nearest way out of *card* (plus clearance) along the shorter axis.

        Continuous in the card size, so a growing card slides the dots aside
        smoothly instead of jumping — and never covers one.
        """
        hw = card.width() / 2.0 + self.DOT / 2.0 + PUSH_GAP
        hh = card.height() / 2.0 + self.DOT / 2.0 + PUSH_GAP
        dx = pos.x() - card.center().x()
        dy = pos.y() - card.center().y()
        ox = hw - abs(dx)
        oy = hh - abs(dy)
        if ox <= 0 or oy <= 0:
            return pos                     # already clear of this card
        if ox <= oy:
            return QPointF(card.center().x() + (hw if dx >= 0 else -hw), pos.y())
        return QPointF(pos.x(), card.center().y() + (hh if dy >= 0 else -hh))

    def _dot_positions(self):
        """Where every item sits when it reads as a DOT: on the ring, nudged
        outward, then pushed clear of every card (each card at its own slot).

        A card is drawn at its slot, a dot is drawn here; the expansion
        blends between the two (``_paint_pos``), so a dot that is swallowed
        by an opening card has already slid out of it when the card lands.
        """
        rigid = self._dot_centers()
        cards = self._open_cards()
        if not cards:
            return rigid
        out = list(rigid)
        for i, pos in enumerate(rigid):
            dx, dy = self._radial_shift(i, len(rigid))
            pos = QPointF(pos.x() + dx, pos.y() + dy)
            # Two cards can be open at once (one collapsing): a single pass
            # can push a dot out of one card straight into the other, so
            # settle the pushes until the dot is clear of both.
            for _ in range(3):
                nudged = False
                for idx, card in cards:
                    if idx == i:
                        continue                       # a card never pushes itself
                    target = self._pushed(pos, card)
                    if target == pos:
                        continue
                    pos = target
                    nudged = True
                if not nudged:
                    break
            out[i] = pos
        return out

    def _paint_pos(self, i, positions):
        """Dot position -> card slot, blended by how expanded item *i* is."""
        scale = self._item_scale(i)
        if scale <= 0.0:
            return positions[i]
        rigid = self._dot_centers()[i]
        if scale >= 1.0:
            return rigid
        d = positions[i]
        return QPointF(d.x() + (rigid.x() - d.x()) * scale,
                       d.y() + (rigid.y() - d.y()) * scale)

    def _radial_shift(self, i, n):
        """Elastic nudge: a dot next to an open card eases outward, the ones
        two steps away barely move.  Summed over the open cards (the growing
        one and the one still collapsing), so a hover change never jumps."""
        dx = dy = 0.0
        a = -math.pi / 2 + 2 * math.pi * i / n
        for idx, ramp in ((self._hover, self._hover_t),
                          (self._prev, max(0.0, 1.0 - self._hover_t))):
            if idx < 0 or ramp <= 0.0:
                continue
            steps = abs(i - idx) % n
            steps = min(steps, n - steps)          # shortest way round
            fall = max(0.0, 1.0 - steps / 2.0)     # only the immediate neighbours
            amount = fall * ramp * PUSH_RADIAL
            dx += math.cos(a) * amount
            dy += math.sin(a) * amount
        return dx, dy

    # -- painting ----------------------------------------------------------
    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        p.setRenderHint(QPainter.SmoothPixmapTransform)
        p.setRenderHint(QPainter.TextAntialiasing)
        p.setOpacity(self._open_t)          # fades in while the dots fly out
        # Aiming guide: the orbit the dots sit on + a hub at the cursor.
        orbit = float(self.RING * self._open_scale())
        p.setBrush(Qt.NoBrush)
        p.setPen(QPen(QColor(255, 255, 255, 18), 1))
        p.drawEllipse(self._center, orbit, orbit)
        p.setPen(Qt.NoPen)
        p.setBrush(QColor(255, 255, 255, 60))
        p.drawEllipse(self._center, 2.5, 2.5)
        positions = self._dot_positions()
        for i in range(len(self._cards)):
            self._paint_item(p, i, self._item_scale(i),
                             self._paint_pos(i, positions))
        p.end()

    def _paint_item(self, p, i, t, pos):
        label, _ntype, color, _method, _tip = self._cards[i]
        c = pos
        rect = self._item_rect(pos, t)
        radius = (self.DOT / 2.0) * (1.0 - t) + CARD_RADIUS * t
        p.setPen(QPen(QColor(ACCENT_COLOR if t > 0.5 else "#ffffff22"), 1))
        p.setBrush(QColor(color))
        p.drawRoundedRect(rect, radius, radius)
        # Glyph: centred in the dot, pinned to the card's left gutter once
        # expanded, so the hovered item reads exactly like its toolbar card.
        side = DOT_GLYPH + (self.GLYPH - DOT_GLYPH) * t
        gx = (c.x() - side / 2.0) * (1.0 - t) \
            + (rect.left() + (self.GUTTER - side) / 2.0) * t
        pm = self._glyphs[i]
        if pm is not None and not pm.isNull():
            p.drawPixmap(QRectF(gx, c.y() - side / 2.0, side, side),
                         pm, QRectF(pm.rect()))
        if t > 0.001:
            p.setOpacity(t)
            p.setPen(QPen(QColor(TEXT_COLOR)))
            p.setFont(self._font)
            p.setClipRect(rect)
            p.drawText(rect, Qt.AlignCenter, label)
            p.setClipping(False)
            p.setOpacity(1.0)

    # -- hover / click -----------------------------------------------------
    def _hit(self, pos):
        """Index under *pos*: the expanded card first, then the nearest dot."""
        positions = self._dot_positions()
        if 0 <= self._hover < len(self._cards):
            card = self._item_rect(self._paint_pos(self._hover, positions),
                                   self._hover_t)
            if card.contains(QPointF(pos)):
                return self._hover
        best, best_d = -1, (self.DOT * 0.9) ** 2
        for i, c in enumerate(positions):
            d = (c.x() - pos.x()) ** 2 + (c.y() - pos.y()) ** 2
            if d < best_d:
                best, best_d = i, d
        return best

    def _set_hover(self, idx, animate=True):
        if idx == self._hover:
            return
        self._prev = self._hover
        self._hover = idx
        if self._anim is not None:
            self._anim.stop()
            self._anim.deleteLater()
            self._anim = None
        if not animate or not motion_enabled():
            self._hover_t = 1.0 if idx >= 0 else 0.0
            self._prev = -1                # no transition ran: nothing to fade
            self.update()
            return
        self._hover_t = 0.0        # every transition restarts dot -> card
        anim = QVariantAnimation(self)
        anim.setDuration(EXPAND_MS)
        anim.setStartValue(0.0)
        anim.setEndValue(1.0)
        anim.setEasingCurve(QEasingCurve.OutCubic)
        anim.valueChanged.connect(self._on_hover_value)
        self._anim = anim
        anim.start()

    def _on_hover_value(self, value):
        self._hover_t = float(value)
        if self._hover_t >= 1.0:
            # The collapse has landed: that item is a plain dot again (it must
            # stop being exempt from the open card's push).
            self._prev = -1
        self.update()

    def mouseMoveEvent(self, event):
        self._set_hover(self._hit(event.pos()))

    def leaveEvent(self, event):
        self._set_hover(-1)
        super().leaveEvent(event)

    def mousePressEvent(self, event):
        if event.button() == Qt.LeftButton:
            # A click ANYWHERE confirms the current selection: after a wheel
            # pick the card is not under the pointer, so a click on the empty
            # part of the ring must still spawn it.
            idx = self._hit(event.pos())
            if idx < 0:
                idx = self._hover
            if idx >= 0:
                self._spawn(idx)
        # Any other press (incl. right-click) just dismisses, like a QMenu.
        self.close()

    def wheelEvent(self, event):
        """Wheel steps through the cards: pick fast, without aiming."""
        if not self._cards:
            return
        step = 1 if event.angleDelta().y() < 0 else -1
        if self._hover < 0:
            self._set_hover(0)            # first notch enters the ring
        else:
            # No expansion animation: a fast scroll must feel immediate.
            self._set_hover((self._hover + step) % len(self._cards),
                            animate=False)
        event.accept()

    def keyPressEvent(self, event):
        if event.key() == Qt.Key_Escape:
            self.close()
            return
        if event.key() in (Qt.Key_Return, Qt.Key_Enter, Qt.Key_Space):
            if 0 <= self._hover < len(self._cards):
                self._spawn(self._hover)
            return
        super().keyPressEvent(event)

    def _spawn(self, idx):
        """Add the node this card stands for, at the right-click position."""
        _label, _ntype, _color, method, _tip = self._cards[idx]
        graph_view, scene_pos = self.graph_view, self._scene_pos
        self.close()                       # dismiss before any node dialog opens
        try:
            if method == RECORD:
                self._record(graph_view, scene_pos)
            else:
                getattr(graph_view, method)(scene_pos)
        except Exception:
            logger.exception("Radial node menu: %s failed", method)

    def _record(self, graph_view, scene_pos):
        """Ask web-or-desktop, then start that recorder."""
        kind = ask_record_target(graph_view.window() or graph_view)
        if kind == "web":
            # Records the session AND drops its node where the user clicked.
            graph_view.add_new_web_sequence(scene_pos)
        elif kind == "desktop":
            # Records the sequence, and the node lands where the user clicked
            # once the recording ends (ESC finishes it).
            graph_view.record_sequence_at(scene_pos)
