"""Desktop conditional dialog: one type selector, one visible condition page.

The dialog used to stack every desktop condition group (code + LLM + presence +
layout match + OCR + loop), so the author read six forms to edit one check.  It
now mirrors Web Mode: a type selector picks the condition and only that page is
shown - and, because a conditional node carries ONE condition, only that page's
block is returned by ``get_config()``.

Run:  python -m pytest LoOper/tests/test_conditional_dialog_types.py
"""

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest  # noqa: E402


@pytest.fixture(scope="module")
def qapp():
    from PyQt5.QtWidgets import QApplication

    app = QApplication.instance() or QApplication([])
    return app


# (type key, config the node carries, expected selector index, emitted key)
CASES = [
    ("code", {"code_condition": {"code": "result = True", "timeout": 5.0}},
     0, "code_condition"),
    ("llm", {"llm_condition": {"engine": "ollama", "model": "", "prompt": "Is it ok?"}},
     1, "llm_condition"),
    ("presence", {"presence_triggers": [{"image_path": "a.png", "confidence": 0.8,
                                         "timeout": 5.0}]},
     2, "presence_triggers"),
    ("layout_match", {"layout_match_conditionals": [{"image_path": "b.png",
                                                     "confidence": 0.8}]},
     3, "layout_match_conditionals"),
    ("ocr", {"ocr_triggers": [{"target_text": "Hello", "confidence": 0.8,
                               "timeout": 5.0}]},
     4, "ocr_triggers"),
    ("loop", {"pre_conditional_loops": [{"type": "while_present", "max_iterations": 3,
                                         "condition": {"trigger_type": "presence"}}]},
     5, "pre_conditional_loops"),
]


def _visible_pages(dlg):
    return [i for i in range(dlg.desktop_stack.count())
            if dlg.desktop_stack.widget(i).isVisible()]


@pytest.mark.parametrize("name,config,index,emitted", CASES, ids=[c[0] for c in CASES])
def test_dialog_opens_on_the_nodes_type_with_one_page_visible(qapp, name, config, index, emitted):
    from NGUI.dialogs.conditional_dialogs import AdvancedConditionalDialog

    dlg = AdvancedConditionalDialog(None, 0, [], config)
    dlg.show()
    qapp.processEvents()
    try:
        assert dlg.desktop_type_combo.currentIndex() == index
        assert _visible_pages(dlg) == [index]
        assert sorted(k for k in dlg.get_config() if k != "description") == [emitted]
    finally:
        dlg.close()


def test_switching_type_drops_the_previous_block(qapp):
    """A hidden page must not win the node's apply order."""
    from NGUI.dialogs.conditional_dialogs import AdvancedConditionalDialog

    dlg = AdvancedConditionalDialog(
        None, 0, [], {"code_condition": {"code": "result = True", "timeout": 5.0}})
    dlg.show()
    qapp.processEvents()
    try:
        dlg.desktop_type_combo.setCurrentIndex(2)
        qapp.processEvents()
        assert _visible_pages(dlg) == [2]
        assert "code_condition" not in dlg.get_config()
    finally:
        dlg.close()


def test_web_mode_hides_the_desktop_selector_and_stack(qapp):
    from NGUI.dialogs.conditional_dialogs import AdvancedConditionalDialog

    dlg = AdvancedConditionalDialog(
        None, 0, [], {"web_condition": {"condition_type": "text_present"}})
    dlg.show()
    qapp.processEvents()
    try:
        assert dlg.web_group.isVisible()
        assert not dlg.desktop_type_row.isVisible()
        assert not dlg.desktop_stack.isVisible()
        assert sorted(dlg.get_config()) == ["description", "web_condition"]
    finally:
        dlg.close()
