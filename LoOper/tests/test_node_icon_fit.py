"""The node card's glyph must fit INSIDE the card.

The icon engine rasterizes at the screen's DPR and tags the pixmap itself; the
canvas used to ask for twice the glyph's size and tag the result again, so on a
200% screen the glyph's LOGICAL size came out at 144 on a 96 card — bigger than
the node, covering its ports.

Run:  python -m pytest LoOper/tests/test_node_icon_fit.py
"""

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest  # noqa: E402


@pytest.fixture(scope="module")
def qapp():
    from PyQt5.QtWidgets import QApplication

    return QApplication.instance() or QApplication([])


def _node():
    from NodeGraphQt import NodeGraph

    from NGUI.nodes import InputNode

    graph = NodeGraph()
    graph.register_node(InputNode)
    return graph.create_node('input.InputNode', name='ask', pos=[0, 0])


@pytest.mark.parametrize('screen_dpr', [1.0, 1.5, 2.0])
def test_the_glyph_fits_in_the_card_at_any_screen_scale(qapp, monkeypatch,
                                                        screen_dpr):
    from types import SimpleNamespace

    from NGUI import icons
    from NGUI.graph_elements import node_button_bar as bar

    monkeypatch.setattr(icons, '_screen_dpr', lambda: screen_dpr)
    node = _node()
    card = node.view.boundingRect().width()

    manager = bar.NodeButtonBarManager(SimpleNamespace())
    try:
        manager._apply_node_icon(node)
    finally:
        manager._maintenance_timer.stop()

    glyph = node.view.icon_item.boundingRect()
    # 3/4 of the card, whatever the screen scale: the margin is what keeps the
    # ports (which sit ON the card's edge) visible.
    assert glyph.width() == pytest.approx(card * 0.75, abs=1.0), (glyph, card)
    assert glyph.height() == pytest.approx(card * 0.75, abs=1.0), (glyph, card)
    assert node.view.boundingRect().contains(glyph), (glyph, card)
