"""Pick which recorder the Record action should start.

Desktop sequences and web sessions are SEPARATE recorders and land in
different folders, so Record asks before it starts one instead of silently
defaulting to the desktop recorder.  Shared by the actions toolbar button and
the canvas radial menu's Record card, so both ask with the same wording.
"""

import logging

from PyQt5.QtWidgets import QMessageBox

from ..i18n import _

logger = logging.getLogger(__name__)


def ask_record_target(parent=None):
    """Return 'web', 'desktop', or None when the user cancelled."""
    try:
        box = QMessageBox(parent)
        box.setWindowTitle(_("Record"))
        box.setText(_("What do you want to record?"))
        web_btn = box.addButton(_("Web sequence"), QMessageBox.AcceptRole)
        desk_btn = box.addButton(_("Desktop sequence"), QMessageBox.AcceptRole)
        box.addButton(QMessageBox.Cancel)
        box.exec_()
        clicked = box.clickedButton()
        if clicked is web_btn:
            return 'web'
        if clicked is desk_btn:
            return 'desktop'
    except Exception as e:
        logger.error(f"Record prompt failed: {e}")
    return None
