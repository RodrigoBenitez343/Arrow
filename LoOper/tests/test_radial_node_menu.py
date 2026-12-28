"""The canvas radial menu: toolbar cards as dots on a ring around the cursor.

A right-click on the empty canvas must offer the special-node types as dots,
expand the hovered dot into its full card, and spawn the node type it stands
for at the right-click position.

Run:  python -m pytest LoOper/tests/test_radial_node_menu.py
"""

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest  # noqa: E402

from PyQt5.QtCore import QEvent, QPoint, QPointF, Qt  # noqa: E402
from PyQt5.QtGui import QMouseEvent  # noqa: E402


@pytest.fixture(scope="module")
def qapp():
    from PyQt5.QtWidgets import QApplication

    return QApplication.instance() or QApplication([])


class _GraphViewSpy:
    """Stands in for GraphViewWidget: records the factory call the menu makes."""

    def __init__(self):
        self.calls = []

    def window(self):
        return None                     # no QWidget host in a test

    def __getattr__(self, name):
        if name.startswith("add_") or name.startswith("record_"):
            def _factory(position=None):
                self.calls.append((name, position))
            return _factory
        raise AttributeError(name)


def _mouse(kind, pos, button=Qt.NoButton):
    return QMouseEvent(kind, QPointF(pos), button, button, Qt.NoModifier)


def _menu(gv, scene_pos=(140, 260)):
    from NGUI.widgets.radial_node_menu import RadialNodeMenu

    menu = RadialNodeMenu(gv, list(scene_pos))
    menu.show_at(QPoint(380, 280))
    return menu


def test_every_toolbar_card_is_a_dot_on_the_ring(qapp):
    from NGUI.widgets.collapsible_toolbar import special_node_cards

    cards = special_node_cards()
    menu = _menu(_GraphViewSpy())
    try:
        centers = menu._dot_centers()
        assert len(centers) == len(cards) > 10
        for c in centers:
            r = ((c.x() - menu._center.x()) ** 2
                 + (c.y() - menu._center.y()) ** 2) ** 0.5
            assert r == pytest.approx(menu.RING, abs=0.5)
        # evenly spread: no two dots share a position
        assert len({(round(c.x(), 2), round(c.y(), 2)) for c in centers}) == len(centers)
    finally:
        menu.close()


def test_hover_expands_the_dot_into_its_card(qapp):
    menu = _menu(_GraphViewSpy())
    try:
        target = 3
        menu.mouseMoveEvent(_mouse(QEvent.MouseMove,
                                   menu._dot_centers()[target].toPoint()))
        assert menu._hover == target
        assert menu._hover_t == pytest.approx(1.0)   # motion is off offscreen
        pos = menu._dot_centers()[target]
        dot = menu._item_rect(pos, 0.0)
        card = menu._item_rect(pos, 1.0)
        assert dot.width() == pytest.approx(menu.DOT)
        assert card.width() == pytest.approx(menu.CARD_W)
        assert card.height() == pytest.approx(menu.CARD_H)
        # leaving the ring collapses it again
        menu.leaveEvent(QEvent(QEvent.Leave))
        assert menu._hover == -1
    finally:
        menu.close()


def _covered_dots(menu):
    """Dots (unexpanded items) that sit under an open card: (dot, card) pairs."""
    positions = menu._dot_positions()
    drawn = [menu._paint_pos(i, positions) for i in range(len(menu._cards))]
    out = []
    for i in range(len(menu._cards)):
        if menu._item_scale(i) > 0.02:
            continue
        for j in range(len(menu._cards)):
            if i == j or menu._item_scale(j) < 0.98:
                continue
            card = menu._item_rect(drawn[j], menu._item_scale(j))
            inflated = card.adjusted(-menu.DOT / 2, -menu.DOT / 2,
                                     menu.DOT / 2, menu.DOT / 2)
            if inflated.contains(drawn[i]):
                out.append((i, j))
    return out


def test_no_dot_is_ever_left_under_an_open_card(qapp):
    menu = _menu(_GraphViewSpy())
    try:
        for target in range(len(menu._cards)):
            menu._hover, menu._prev, menu._hover_t = target, -1, 1.0
            assert _covered_dots(menu) == [], target
        # the reported bug: the PREVIOUS item keeps its slot and the new card
        # lands on top of it until the collapse finishes
        for prev in range(len(menu._cards)):
            for target in range(len(menu._cards)):
                if prev == target:
                    continue
                menu._hover, menu._prev, menu._hover_t = target, prev, 1.0
                assert _covered_dots(menu) == [], (prev, target)
    finally:
        menu.close()


def test_the_open_card_pushes_its_neighbours_out(qapp):
    menu = _menu(_GraphViewSpy())
    try:
        target = 0                                   # straight up
        centre = menu._center
        d0 = (menu._dot_positions()[target + 1].y()
              - centre.y())                          # resting radius, y only
        menu._hover, menu._hover_t = target, 1.0
        pushed = menu._dot_positions()[target + 1]
        assert (pushed.y() - centre.y()) < d0        # eased further out
        # two steps away the ring is left alone
        far = menu._dot_positions()[(target + 5) % len(menu._cards)]
        assert far.y() == pytest.approx(menu._dot_centers()[(target + 5) % len(menu._cards)].y())
    finally:
        menu.close()


def test_wheel_to_the_next_card_leaves_no_dot_behind_it(qapp):
    menu = _menu(_GraphViewSpy())
    try:
        menu.wheelEvent(_wheel_event(menu))              # hover 0, prev cleared
        assert (menu._hover, menu._prev) == (0, -1)
        for _ in range(len(menu._cards)):
            menu.wheelEvent(_wheel_event(menu, up=False))
            assert _covered_dots(menu) == [], menu._hover
    finally:
        menu.close()


def _wheel_event(menu, up=True):
    from PyQt5.QtGui import QWheelEvent

    return QWheelEvent(QPointF(menu.rect().center()), QPointF(0, 0),
                       QPoint(0, 0), QPoint(0, 120 if up else -120),
                       Qt.NoButton, Qt.NoModifier, Qt.NoScrollPhase, False)


def test_wheel_walks_the_ring_and_enter_spawns_the_selected(qapp):
    from PyQt5.QtGui import QKeyEvent, QWheelEvent

    from NGUI.widgets.collapsible_toolbar import special_node_cards

    gv = _GraphViewSpy()
    menu = _menu(gv, scene_pos=[140, 260])
    n = len(special_node_cards())

    def wheel(up=True):
        return QWheelEvent(QPointF(menu.rect().center()), QPointF(0, 0),
                           QPoint(0, 0), QPoint(0, 120 if up else -120),
                           Qt.NoButton, Qt.NoModifier, Qt.NoScrollPhase, False)

    try:
        menu.wheelEvent(wheel())                        # first notch: top card
        assert menu._hover == 0
        assert menu._hover_t == pytest.approx(1.0)      # instant, no animation
        menu.wheelEvent(wheel(up=False))                # scroll down: next card
        assert menu._hover == 1
        menu.wheelEvent(wheel(up=False))
        assert menu._hover == 2
        menu.wheelEvent(wheel())                        # scroll up: previous card
        assert menu._hover == 1
        menu._set_hover(0, animate=False)
        menu.wheelEvent(wheel())                        # wraps backwards
        assert menu._hover == n - 1
        assert gv.calls == []                           # scrolling never spawns

        menu._set_hover(2, animate=False)               # the Code card
        enter = QKeyEvent(QEvent.KeyPress, Qt.Key_Return, Qt.NoModifier)
        menu.keyPressEvent(enter)
        assert gv.calls == [(menu._cards[2][3], [140, 260])]
    finally:
        menu.close()


def test_wheel_pick_is_confirmed_by_a_click_anywhere(qapp):
    from NGUI.widgets.collapsible_toolbar import special_node_cards

    gv = _GraphViewSpy()
    menu = _menu(gv, scene_pos=[140, 260])
    try:
        menu.wheelEvent(_wheel_event(menu))
        menu.wheelEvent(_wheel_event(menu, up=False))     # selection: card 1
        assert menu._hover == 1
        # click on empty canvas of the menu, far from that card
        empty = menu.rect().center() - QPoint(0, menu.RING // 2)
        assert not menu._item_rect(menu._dot_centers()[1], 1.0).contains(
            QPointF(empty))
        menu.mousePressEvent(_mouse(QEvent.MouseButtonPress, empty, Qt.LeftButton))
        assert gv.calls == [(special_node_cards()[1][3], [140, 260])]
    finally:
        menu.close()


def test_a_click_without_a_selection_spawns_nothing(qapp):
    gv = _GraphViewSpy()
    menu = _menu(gv)
    try:
        menu.mousePressEvent(_mouse(QEvent.MouseButtonPress,
                                    menu.rect().center(), Qt.LeftButton))
        assert gv.calls == []
        assert not menu.isVisible()
    finally:
        menu.close()


def test_the_web_card_is_replaced_by_record(qapp):
    from NGUI.widgets.collapsible_toolbar import special_node_cards
    from NGUI.widgets.radial_node_menu import RECORD

    menu = _menu(_GraphViewSpy())
    try:
        assert len(menu._cards) == len(special_node_cards())
        assert "web_sequence" not in [card[1] for card in menu._cards]
        record = menu._cards[-1]
        assert (record[0], record[1], record[3]) == ("Record", "record", RECORD)
    finally:
        menu.close()


def test_record_card_asks_then_starts_the_chosen_recorder(qapp, monkeypatch):
    from NGUI.widgets import radial_node_menu as rnm

    for kind, expected in (("web", ("add_new_web_sequence", [140, 260])),
                           ("desktop", ("record_sequence_at", [140, 260])),
                           (None, None)):              # None = cancelled
        gv = _GraphViewSpy()
        menu = _menu(gv, scene_pos=[140, 260])
        monkeypatch.setattr(rnm, "ask_record_target", lambda parent=None: kind)
        try:
            menu._spawn(len(menu._cards) - 1)          # the Record card
        finally:
            menu.close()
        assert gv.calls == ([expected] if expected else []), kind


def test_the_recorded_sequence_is_inserted_when_the_recording_ends(qapp, tmp_path):
    """ESC ends the desktop recording; the node then lands on the canvas at
    the spot the user right-clicked."""
    from NGUI.graph_view import GraphViewWidget

    made = tmp_path / "demo.json"
    made.write_text('{"actions": []}', encoding="utf-8")

    class _Ops:
        def __init__(self):
            self.calls = []

        def add_sequence_from_file(self, path, pos=None):
            self.calls.append((path, pos))

    gv = GraphViewWidget.__new__(GraphViewWidget)    # no canvas needed
    gv.sequences_folder = str(tmp_path)
    gv.node_operations = _Ops()
    gv._pending_sequence_insert_pos = [120, 240]

    gv.finish_recorded_sequence("demo")
    assert gv.node_operations.calls == [(str(made), [120, 240])]
    assert gv._pending_sequence_insert_pos is None

    # A recording started from anywhere else (no pending spot) inserts nothing.
    gv.finish_recorded_sequence("demo")
    assert len(gv.node_operations.calls) == 1


def test_a_finished_recording_restores_the_window_then_inserts(qapp):
    import types

    from NGUI.main_window import MainWindow

    order = []
    fake = types.SimpleNamespace(
        _restore_window=lambda: order.append('restore'),
        graph_view=types.SimpleNamespace(
            finish_recorded_sequence=lambda name='': order.append(name)))

    MainWindow._on_recording_finished(fake, 'demo')
    assert order == ['restore', 'demo']      # window back first, then the node


def test_open_is_animated_unless_motion_is_off(qapp, monkeypatch):
    from NGUI.widgets import radial_node_menu as rnm

    monkeypatch.setattr(rnm, "motion_enabled", lambda: True)
    menu = _menu(_GraphViewSpy())
    try:
        assert menu._open_t == pytest.approx(0.0)    # starts at the cursor
        ring = menu._dot_centers()[0]
        assert (ring - menu._center).manhattanLength() < menu.RING * 0.3
    finally:
        menu.close()


def test_pressing_a_dot_spawns_that_node_type_at_the_click(qapp):
    from NGUI.widgets.collapsible_toolbar import special_node_cards

    gv = _GraphViewSpy()
    menu = _menu(gv, scene_pos=[140, 260])
    target = 0
    method = special_node_cards()[target][3]
    try:
        menu.mousePressEvent(_mouse(QEvent.MouseButtonPress,
                                    menu._dot_centers()[target].toPoint(),
                                    Qt.LeftButton))
        assert gv.calls == [(method, [140, 260])]
        assert not menu.isVisible()
    finally:
        menu.close()
