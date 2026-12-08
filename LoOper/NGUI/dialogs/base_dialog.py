from PyQt5.QtWidgets import (QDialog, QVBoxLayout, QWidget, QLabel, QPushButton, 
                             QHBoxLayout, QGraphicsDropShadowEffect, QSizeGrip,
                             QScrollArea, QFrame, QTextBrowser, QComboBox, QSpinBox,
                             QDoubleSpinBox, QAbstractButton, QShortcut)
from PyQt5.QtCore import QRect, Qt, QPoint, QTimer, QSize
from PyQt5.QtGui import QColor, QFont, QCursor, QKeySequence
from ..constants import (DARK_GREY, MEDIUM_GREY, LIGHT_GREY, TEXT_COLOR, TEXT_SECONDARY, TEXT_MUTED,
                         CARD_BG, WELL_BG, CONTROL_BG, CONTROL_HOVER,
                         ACCENT_COLOR, ACCENT_HOVER, ACCENT_PRESSED, PICKER_ACCENT,
                         HAIRLINE, BLOCK_COLOR, BLOCK_HOVER, BTN_PRIMARY_TEXT, DANGER_COLOR,
                         RADIUS_SM, RADIUS_MD, RADIUS_LG, RADIUS_PILL,
                         DIALOG_W, DIALOG_MIN_W, DIALOG_MIN_H, DIALOG_MAX_H,
                         FLOAT_SHADOW_BLUR, FLOAT_SHADOW_OFFSET_Y, FLOAT_SHADOW_ALPHA,
                         DIALOG_SHADOW_MARGIN)
import os

from ..i18n import _
from ..icons import tabler_qicon
from ..widgets.ui_motion import morph_window


_USER_GUIDE_TOPIC_TO_HEADING = {
    "getting-started": "## Getting Started",
    "playback": "## Playback and Execution",
    "schedules": "## Schedules",
    "nodes": "## Node Types",
    "node-dialogs": "## Node Dialogs Reference",
    "sandboxing": "## Sandboxing",
    "sequence-dialog": "### Sequence Node Dialog",
    "conditional-dialog": "### Conditional Node Dialog",
    "llm-dialog": "### LLM Node Dialog",
    "chain-import-dialog": "### Chain Import Dialog",
    "code-node-dialog": "### Code Node Dialog",
    "context-node-dialog": "### Context Node Dialog",
    "tts-dialog": "### TTS Node Dialog",
    "form-filler-node": "### 7. Form Filler Node",
    "container-node": "### 8. Container (VM) Node",
}


def _extract_markdown_section(markdown_text, heading_line):
    if not heading_line:
        return markdown_text

    lines = markdown_text.splitlines()
    start_idx = None
    for i, line in enumerate(lines):
        if line.strip() == heading_line.strip():
            start_idx = i
            break

    if start_idx is None:
        return markdown_text

    current_level = len(heading_line) - len(heading_line.lstrip("#"))
    end_idx = len(lines)

    for j in range(start_idx + 1, len(lines)):
        candidate = lines[j].lstrip()
        if not candidate.startswith("#"):
            continue
        candidate_level = len(candidate) - len(candidate.lstrip("#"))
        if candidate_level <= current_level:
            end_idx = j
            break

    section = "\n".join(lines[start_idx:end_idx]).strip()
    return section if section else markdown_text


class UserGuideDialog(QDialog):
    def __init__(self, parent=None, topic="general", title="LoOper User Guide"):
        super().__init__(parent)
        self.setWindowTitle(title)
        self.resize(900, 700)

        layout = QVBoxLayout(self)
        self.browser = QTextBrowser()
        self.browser.setOpenExternalLinks(True)
        layout.addWidget(self.browser)

        guide_text = self._load_user_guide_markdown()
        heading = _USER_GUIDE_TOPIC_TO_HEADING.get(topic) if topic else None
        section_text = _extract_markdown_section(guide_text, heading) if guide_text else ""

        set_markdown = getattr(self.browser, "setMarkdown", None)
        if callable(set_markdown):
            set_markdown(section_text)
        else:
            self.browser.setPlainText(section_text)

    def _load_user_guide_markdown(self):
        # NGUI/dialogs -> LoOper/: the docs/ tree lives inside the package root.
        project_root = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
        guide_path = os.path.join(project_root, "docs", "USER_GUIDE.md")
        try:
            with open(guide_path, "r", encoding="utf-8") as f:
                return f.read()
        except Exception:
            return "LoOper/docs/USER_GUIDE.md not found."

    def showEvent(self, event):
        super().showEvent(event)
        # Same arrival morph as the config dialogs (queued, so the window is
        # already on screen at its final size before it grows into place).
        QTimer.singleShot(0, lambda: morph_window(self))

# ---------------------------------------------------------------------------
# Hover help: the green element picker for dialog controls
# ---------------------------------------------------------------------------

# The same green as the desktop recorder's element picker (see
# NGUI/widgets/recording_overlay.py): a border-only box, a solid chip naming
# the control, and a dark panel carrying the text.
_HELP_BOX_QSS = f"background: transparent; border: 2px solid {PICKER_ACCENT};"
_HELP_CHIP_QSS = (
    f"background: {PICKER_ACCENT}; color: #00201a;"
    "padding: 1px 6px; border-radius: 3px; font: 11px monospace;"
)
_HELP_PANEL_QSS = (
    "background: rgba(0,32,26,0.92); color: #00e0b8;"
    "border: 1px solid rgba(0,224,184,0.55); border-radius: 6px;"
    "padding: 8px 12px; font: 11px monospace;"
)
_HELP_HINT = ("HOVER A CONTROL TO READ WHAT IT DOES \u2014 ESC OR ? CLOSES")
_HELP_POLL_MS = 30


def _control_name(widget):
    """Short name for the picker's chip: the control's own first text line."""
    getter = getattr(widget, "text", None)
    if callable(getter):
        try:
            first = (getter() or "").strip().splitlines()[0]
            if first:
                return first[:60]
        except Exception:
            pass
    return type(widget).__name__


def _control_options(widget):
    """Values a control accepts, read off the control itself so every dialog
    lists its options without authoring a word of help text."""
    try:
        if isinstance(widget, QComboBox):
            items = [widget.itemText(i) for i in range(widget.count())]
            return "options: " + ", ".join(items[:16]) if items else ""
        if isinstance(widget, (QSpinBox, QDoubleSpinBox)):
            return "range: %s - %s, step %s" % (
                widget.minimum(), widget.maximum(), widget.singleStep(),
            )
        if isinstance(widget, QAbstractButton) and widget.isCheckable():
            return "states: ON / OFF"
    except Exception:
        pass
    return ""


def _derived_help(widget):
    """Fallback usage text for a control that set no ``whatsThis``."""
    tip = (widget.toolTip() or "").strip()
    if tip:
        return tip
    getter = getattr(widget, "placeholderText", None)
    if callable(getter):
        try:
            placeholder = (getter() or "").strip()
            if placeholder:
                return placeholder
        except Exception:
            pass
    # The label the field is introduced by, in its parent's child order.
    parent = widget.parentWidget()
    if parent is not None:
        kids = [c for c in parent.children() if isinstance(c, QWidget)]
        try:
            index = kids.index(widget)
        except ValueError:
            index = -1
        for previous in reversed(kids[:index]):
            if isinstance(previous, QLabel):
                text = (previous.text() or "").strip()
                if text:
                    return text
    return ""


class HoverHelp(QWidget):
    """Green element picker for a dialog: outline the hovered control and pin
    its usage text beside it - the desktop picker's look, inside the dialog.

    The cursor is POLLED rather than tracked with mouse events: a child only
    receives move events while a button is held (or with mouse tracking on),
    and this must follow the cursor over every control.  The overlay is
    click-through, so the dialog stays usable while it is up, and its own
    widgets are skipped when hit-testing so hovering the panel does not
    retarget the picker.
    """

    def __init__(self, parent):
        super().__init__(parent)
        self.setAttribute(Qt.WA_TransparentForMouseEvents)
        self.setAttribute(Qt.WA_NoSystemBackground)

        self._box = QFrame(self)
        self._box.setStyleSheet(_HELP_BOX_QSS)
        self._chip = QLabel(self)
        self._chip.setStyleSheet(_HELP_CHIP_QSS)
        self._panel = QLabel(self)
        self._panel.setStyleSheet(_HELP_PANEL_QSS)
        self._panel.setWordWrap(True)
        self._hint = QLabel(_HELP_HINT, self)
        self._hint.setStyleSheet(_HELP_PANEL_QSS)
        for widget in (self._box, self._chip, self._panel, self._hint):
            widget.hide()

        self._timer = QTimer(self)
        self._timer.setInterval(_HELP_POLL_MS)
        self._timer.timeout.connect(self._follow)

    # ------------------------------------------------------------------ API

    def start(self):
        """Cover the dialog and begin following the cursor."""
        host = self.parentWidget()
        if host is not None:
            self.setGeometry(host.rect())
        self.show()
        self.raise_()
        self._hint.adjustSize()
        self._place_hint()
        self._hint.show()
        self._timer.start()
        self._follow()

    def stop(self):
        """Stop both the poll and every mark."""
        self._timer.stop()
        self._clear()
        self._hint.hide()
        self.hide()

    # --------------------------------------------------------------- internal

    def _own(self, widget):
        """True for this overlay's own widgets (they must never be targets)."""
        return widget in (self, self._box, self._chip, self._panel, self._hint)

    def _widget_at(self, widget, pos):
        """Deepest visible child of *widget* at *pos*, overlay widgets skipped."""
        for child in reversed(widget.children()):
            if not isinstance(child, QWidget) or child.isWindow():
                continue
            if self._own(child) or not child.isVisible():
                continue
            geometry = child.geometry()
            if geometry.contains(pos):
                return self._widget_at(child, pos - geometry.topLeft())
        return widget

    def _help_for(self, widget):
        """Usage text + options for *widget*, walking up to the nearest entry."""
        host = self.parentWidget()
        node = widget
        while node is not None and node is not host:
            text = (node.whatsThis() or "").strip()
            options = _control_options(node)
            if text:
                return "%s\n\n%s" % (text, options) if options else text
            if options:
                return options
            node = node.parentWidget()
        return _derived_help(widget)

    def _place_hint(self):
        self._hint.move(max(0, self.width() - self._hint.width() - 12), 12)

    def _follow(self):
        """Poll the cursor, retarget the picker, draw the marks."""
        host = self.parentWidget()
        if host is None:
            return
        if self.size() != host.size():
            self.setGeometry(host.rect())
            self._place_hint()
        pos = host.mapFromGlobal(QCursor.pos())
        if not self.rect().contains(pos):
            self._clear()
            return
        # Reading the callout must not retarget it.
        if self._panel.geometry().contains(pos) or self._chip.geometry().contains(pos):
            return
        target = self._widget_at(host, pos)
        text = self._help_for(target) if target is not host else ""
        if not text:
            self._clear()
            return
        self._draw(target, text)

    def _draw(self, target, text):
        # The overlay is NOT an ancestor of the control, so the control's rect
        # is taken in the dialog's space and shifted into the overlay's.
        host = self.parentWidget()
        top_left = target.mapTo(host, QPoint(0, 0)) - self.pos()
        rect = QRect(top_left, target.size())

        self._box.setGeometry(rect)
        self._box.show()

        self._chip.setText(_control_name(target))
        self._chip.adjustSize()
        self._chip.move(max(0, rect.left()),
                        max(0, rect.top() - self._chip.height() - 2))
        self._chip.show()

        self._panel.setText(text)
        self._panel.setFixedWidth(max(240, min(rect.width(), int(self.width() * 0.7))))
        self._panel.adjustSize()
        x = max(0, min(rect.left(), self.width() - self._panel.width()))
        y = rect.bottom() + 6
        if y + self._panel.height() > self.height():
            y = max(0, rect.top() - self._panel.height() - 6)
        self._panel.move(x, y)
        self._panel.show()

    def _clear(self):
        self._box.hide()
        self._chip.hide()
        self._panel.hide()


def _panel_qss(radius):
    """The frameless panel's frame: rounded and hairline-bordered normally,
    square and borderless while the dialog fills the screen."""
    border = 0 if radius <= 0 else 1
    return f"""
        #ModernDialogContainer {{
            background-color: {DARK_GREY};
            border: {border}px solid {HAIRLINE};
            border-radius: {radius}px;
        }}
    """


def _title_bar_qss(radius):
    """The title bar, its top corners following the panel's radius."""
    return f"""
        QWidget {{
            background-color: {DARK_GREY};
            border-top-left-radius: {max(0, radius - 1)}px;  /* Match container radius minus border */
            border-top-right-radius: {max(0, radius - 1)}px;
            border-bottom: 1px solid {HAIRLINE};
        }}
    """


def _title_icon_qss(hover_bg="rgba(255, 255, 255, 0.10)", hover_color=None):
    """A 30px round title-bar icon button (maximize / close)."""
    return f"""
        QPushButton {{
            color: {TEXT_COLOR};
            background: transparent;
            border: none;
            border-radius: 15px; /* Half of 30px size */
            font-size: 14px;
            padding: 0px;
            margin: 0px;
            min-width: 30px;
            max-width: 30px;
            min-height: 30px;
            max-height: 30px;
        }}
        QPushButton:hover {{
            background-color: {hover_bg};
            color: {hover_color or TEXT_COLOR};
        }}
    """


class ModernDialog(QDialog):
    def __init__(self, parent=None, title="Dialog", help_topic="general",
                 show_help_button=True, maximizable=False):
        super().__init__(parent)
        self.setWindowFlags(Qt.FramelessWindowHint | Qt.Dialog)
        self.setAttribute(Qt.WA_TranslucentBackground)
        self.help_topic = help_topic
        # Green hover-help picker; None while it is closed.
        self._help_overlay = None
        # Geometry from before the maximize, or None while not maximized.
        self._saved_geometry = None
        
        # Initialize drag position
        self.old_pos = None
        
        # Main layout for the whole dialog (including shadow margin)
        # We use a distinct name to avoid conflict if subclasses try to access 'layout'
        self.root_layout = QVBoxLayout(self)
        # Transparent room around the panel so its soft shadow is visible.
        self.root_layout.setContentsMargins(DIALOG_SHADOW_MARGIN, DIALOG_SHADOW_MARGIN,
                                            DIALOG_SHADOW_MARGIN, DIALOG_SHADOW_MARGIN)
        
        # Container widget (the actual visible window)
        self.container = QWidget()
        self.container.setObjectName("ModernDialogContainer")
        self.container.setStyleSheet(_panel_qss(RADIUS_LG))
        
        # Soft cyan degrade under the panel (the same float treatment as the
        # graph's floating bars), so the dialog reads as lifted off the desktop.
        shadow = QGraphicsDropShadowEffect(self)
        shadow.setBlurRadius(FLOAT_SHADOW_BLUR)
        shadow.setOffset(0, FLOAT_SHADOW_OFFSET_Y)
        _shadow_color = QColor(ACCENT_COLOR)
        _shadow_color.setAlpha(FLOAT_SHADOW_ALPHA)
        shadow.setColor(_shadow_color)
        self._shadow = shadow
        self.container.setGraphicsEffect(shadow)
        
        self.root_layout.addWidget(self.container)
        
        # Container layout
        self.container_layout = QVBoxLayout(self.container)
        # Ensure padding inside the container respects the border radius
        self.container_layout.setContentsMargins(1, 1, 1, 1) 
        self.container_layout.setSpacing(0)
        
        # Title bar
        self.title_bar = QWidget()
        self.title_bar.setFixedHeight(40)
        self.title_bar.setStyleSheet(_title_bar_qss(RADIUS_LG))
        
        title_layout = QHBoxLayout(self.title_bar)
        title_layout.setContentsMargins(15, 0, 15, 0) # Increased right margin to avoid corner clip
        
        self.title_label = QLabel(title)
        self.title_label.setFont(QFont("Segoe UI", 10))
        self.title_label.setStyleSheet(
            f"color: {TEXT_COLOR}; border: none; background: transparent; font-weight: 600;"
        )

        self.help_btn = None
        if show_help_button:
            self.help_btn = QPushButton("?")
            self.help_btn.setCheckable(True)
            self.help_btn.setToolTip(
                "Hover help: hover a control to read what it does and which "
                "values it accepts (ESC closes)"
            )
            self.help_btn.setFixedSize(30, 30)
            self.help_btn.setCursor(Qt.PointingHandCursor)
            # A push button inside a dialog is auto-default, so a focused title
            # bar button quietly becomes the dialog's default button and Enter
            # activates it instead of OK.  It must never take focus.
            self.help_btn.setAutoDefault(False)
            self.help_btn.setFocusPolicy(Qt.NoFocus)
            self.help_btn.setStyleSheet(f"""
                QPushButton {{
                    color: {TEXT_COLOR};
                    background: transparent;
                    border: none;
                    border-radius: 15px;
                    font-size: 14px;
                    padding: 0px;
                    margin: 0px;
                    min-width: 30px;
                    max-width: 30px;
                    min-height: 30px;
                    max-height: 30px;
                }}
                QPushButton:hover, QPushButton:checked {{
                    background-color: {ACCENT_COLOR};
                    color: {DARK_GREY};
                }}
            """)
            self.help_btn.toggled.connect(self._on_help_toggled)

        # ESC closes the picker - and only the picker - while it is up; with
        # the picker closed ESC keeps the dialog's own reject behaviour.
        self._help_esc = QShortcut(QKeySequence(Qt.Key_Escape), self)
        self._help_esc.setContext(Qt.WidgetWithChildrenShortcut)
        self._help_esc.activated.connect(self.close_help)
        self._help_esc.setEnabled(False)

        # Maximize / restore, next to the ✕.  A frameless dialog gets no
        # system maximize, so this button (and a title-bar double-click) sets
        # the rect itself - see toggle_maximized().
        self.max_btn = None
        if maximizable:
            self.max_btn = QPushButton()
            self.max_btn.setIcon(tabler_qicon("MAXIMIZE", 16))
            self.max_btn.setIconSize(QSize(16, 16))
            self.max_btn.setFixedSize(30, 30)
            self.max_btn.setCursor(Qt.PointingHandCursor)
            self.max_btn.setToolTip(_("Maximize / Restore"))
            # Same default-button trap as the ✕: it must never take Enter.
            self.max_btn.setAutoDefault(False)
            self.max_btn.setFocusPolicy(Qt.NoFocus)
            self.max_btn.setStyleSheet(_title_icon_qss())
            # clicked(bool) must not be read as "restore": drop the argument.
            self.max_btn.clicked.connect(lambda: self.toggle_maximized())
        
        self.close_btn = QPushButton()
        self.close_btn.setIcon(tabler_qicon("X", 16))
        self.close_btn.setIconSize(QSize(16, 16))
        self.close_btn.setFixedSize(30, 30)
        self.close_btn.setCursor(Qt.PointingHandCursor)
        # The ✕ is wired to reject().  A push button inside a dialog is
        # auto-default, so a focused ✕ becomes the dialog's default button and
        # Enter activates it: a submitted answer (or a half-edited node
        # config) is thrown away instead of accepted.  It must never take
        # focus nor the default role - Enter always belongs to OK.
        self.close_btn.setAutoDefault(False)
        self.close_btn.setFocusPolicy(Qt.NoFocus)
        # Ensure button stays on top and doesn't get clipped
        self.close_btn.raise_() 
        self.close_btn.setStyleSheet(_title_icon_qss())
        self.close_btn.clicked.connect(self.reject)
        
        title_layout.addWidget(self.title_label)
        title_layout.addStretch()
        if self.help_btn is not None:
            title_layout.addWidget(self.help_btn, 0, Qt.AlignVCenter)
        if self.max_btn is not None:
            title_layout.addWidget(self.max_btn, 0, Qt.AlignVCenter)
        title_layout.addWidget(self.close_btn, 0, Qt.AlignVCenter) # Explicitly center vertically
        
        self.container_layout.addWidget(self.title_bar)
        
        # Content area (Scrollable)
        self.scroll_area = QScrollArea()
        self.scroll_area.setWidgetResizable(True)
        self.scroll_area.setFrameShape(QFrame.NoFrame)
        self.scroll_area.setStyleSheet(f"""
            QScrollArea {{
                background-color: {DARK_GREY};
                border: none;
            }}
            QScrollBar:vertical {{
                border: none;
                background: {DARK_GREY};
                width: 10px;
                margin: 0px 0px 0px 0px;
            }}
            QScrollBar::handle:vertical {{
                background: #3a3f47;
                min-height: 20px;
                border-radius: 6px;
            }}
            QScrollBar::handle:vertical:hover {{ background: #4a5058; }}
            QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {{
                height: 0px;
            }}
            QScrollBar:horizontal {{
                border: none;
                background: {DARK_GREY};
                height: 10px;
                margin: 0px 0px 0px 0px;
            }}
            QScrollBar::handle:horizontal {{
                background: #3a3f47;
                min-width: 20px;
                border-radius: 6px;
            }}
            QScrollBar::handle:horizontal:hover {{ background: #4a5058; }}
            QScrollBar::add-line:horizontal, QScrollBar::sub-line:horizontal {{
                width: 0px;
            }}
        """)
        self.scroll_area.setHorizontalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        self.scroll_area.setVerticalScrollBarPolicy(Qt.ScrollBarAsNeeded)

        self.content_widget = QWidget()
        self.content_widget.setStyleSheet(f"""
            QWidget {{
                background-color: {DARK_GREY};
                color: {TEXT_COLOR};
            }}
            QLabel {{
                color: {TEXT_COLOR};
                background: transparent;
            }}
            QLineEdit, QSpinBox, QDoubleSpinBox, QComboBox {{
                background-color: {CONTROL_BG};
                color: {TEXT_COLOR};
                border: 1px solid {HAIRLINE};
                border-radius: {RADIUS_SM}px;
                padding: 7px 10px;
                selection-background-color: {ACCENT_COLOR};
                selection-color: {BTN_PRIMARY_TEXT};
            }}
            QTextEdit, QPlainTextEdit, QListWidget, QTableWidget {{
                background-color: {WELL_BG};
                color: {TEXT_COLOR};
                border: 1px solid {HAIRLINE};
                border-radius: {RADIUS_SM}px;
                padding: 8px;
                selection-background-color: {ACCENT_COLOR};
                selection-color: {BTN_PRIMARY_TEXT};
            }}
            QLineEdit:focus, QSpinBox:focus, QDoubleSpinBox:focus, QComboBox:focus, QTextEdit:focus, QPlainTextEdit:focus, QListWidget:focus {{
                border: 1px solid {ACCENT_COLOR};
            }}
            QComboBox::drop-down {{ border: none; width: 22px; }}
            QComboBox QAbstractItemView {{
                background-color: {MEDIUM_GREY};
                border: 1px solid {HAIRLINE};
                border-radius: {RADIUS_SM}px;
                selection-background-color: {ACCENT_COLOR};
                selection-color: {BTN_PRIMARY_TEXT};
                outline: none;
            }}
            QGroupBox {{
                background-color: {CARD_BG};
                font-weight: 600;
                border: 1px solid {HAIRLINE};
                border-radius: {RADIUS_MD}px;
                margin-top: 24px;
                padding: 14px;
            }}
            QGroupBox::title {{
                subcontrol-origin: margin;
                subcontrol-position: top left;
                left: 2px;
                padding: 0 4px;
                color: {TEXT_SECONDARY};
                font-size: 12px;
            }}
            QCheckBox, QRadioButton {{ color: {TEXT_COLOR}; spacing: 8px; background: transparent; }}
            QCheckBox::indicator, QRadioButton::indicator {{
                width: 16px; height: 16px;
                border: 1px solid rgba(255, 255, 255, 0.28);
                background: transparent;
            }}
            QCheckBox::indicator {{ border-radius: 4px; }}
            QRadioButton::indicator {{ border-radius: 8px; }}
            QCheckBox::indicator:checked, QRadioButton::indicator:checked {{
                background-color: {ACCENT_COLOR};
                border-color: {ACCENT_COLOR};
            }}
            QPushButton {{
                background-color: {CONTROL_BG};
                color: {TEXT_COLOR};
                border: 1px solid {HAIRLINE};
                border-radius: {RADIUS_PILL}px;
                padding: 9px 20px;
                font-weight: 500;
                font-size: 13px;
            }}
            QPushButton:hover {{
                background-color: {CONTROL_HOVER};
                border: 1px solid rgba(255, 255, 255, 0.14);
            }}
            QPushButton:pressed {{ background-color: {BLOCK_HOVER}; }}
            QPushButton:disabled {{ color: {TEXT_MUTED}; border-color: rgba(255, 255, 255, 0.06); }}
            /* Primary/Action Button Style */
            QPushButton[class="primary"] {{
                background-color: {ACCENT_COLOR};
                color: {BTN_PRIMARY_TEXT};
                border: none;
                font-weight: 600;
            }}
            QPushButton[class="primary"]:hover {{
                background-color: {ACCENT_HOVER};
            }}
            QPushButton[class="primary"]:pressed {{
                background-color: {ACCENT_PRESSED};
            }}
            /* Destructive Button Style */
            QPushButton[class="danger"] {{
                background-color: transparent;
                color: {DANGER_COLOR};
                border: 1px solid {DANGER_COLOR};
            }}
            QPushButton[class="danger"]:hover {{ background-color: rgba(239, 68, 68, 0.14); }}
            
            QTabWidget::pane {{
                border: 1px solid {HAIRLINE};
                background-color: {MEDIUM_GREY};
                border-radius: {RADIUS_MD}px;
                top: -1px;
            }}
            QTabBar::tab {{
                background: transparent;
                color: {TEXT_MUTED};
                padding: 8px 16px;
                margin-right: 4px;
                border-radius: {RADIUS_SM}px;
            }}
            QTabBar::tab:selected {{
                background-color: {BLOCK_COLOR};
                color: {TEXT_COLOR};
            }}
            QTabBar::tab:hover {{
                color: {TEXT_COLOR};
            }}
        """)
        
        # Child classes should add their layout to self.content_layout
        self.content_layout = QVBoxLayout(self.content_widget)
        self.content_layout.setContentsMargins(20, 20, 20, 20)
        self.content_layout.setSpacing(10)
        
        self.scroll_area.setWidget(self.content_widget)
        self.container_layout.addWidget(self.scroll_area)
        
        # Resize grip
        grip_layout = QHBoxLayout()
        grip_layout.setContentsMargins(0, 0, 5, 5)
        grip_layout.addStretch()
        self.size_grip = QSizeGrip(self)
        self.size_grip.setFixedSize(20, 20)
        self.size_grip.setStyleSheet("background: transparent;")
        grip_layout.addWidget(self.size_grip)
        self.container_layout.addLayout(grip_layout)

        # Consistent geometry: the dialog sizes to its own content on first
        # show. These are instance attrs so a dialog can raise its floor / set
        # an initial width; the width itself always follows the content.
        self._std_w = DIALOG_W          # initial width before the first fit
        self._min_w = 400               # permissive floor: small dialogs shrink
        self._min_h = DIALOG_MIN_H
        self._auto_fit = True
        self._fitted = False
        self.setMinimumWidth(self._min_w)
        self.resize(self._std_w, self._min_h)

    # -- description ---------------------------------------------------

    def add_description(self, text=''):
        """A read/write box for the node's OWN description.

        The Builder fills it (``player/builder``) with the full sentence it
        derived for that node; the user reads and edits it here.  It sits
        above the button row when the dialog ended its content with one, so
        every node editor carries it without touching its own layout.
        """
        from PyQt5.QtWidgets import QDialogButtonBox, QTextEdit
        from ..i18n import _

        box = QWidget()
        layout = QVBoxLayout(box)
        layout.setContentsMargins(0, 4, 0, 0)
        layout.setSpacing(4)
        layout.addWidget(QLabel(
            _("Description (what this node does — filled by the Builder):")))
        self.description_edit = QTextEdit()
        self.description_edit.setMaximumHeight(90)
        self.description_edit.setPlainText(str(text or ''))
        layout.addWidget(self.description_edit)

        count = self.content_layout.count()
        last = self.content_layout.itemAt(count - 1) if count else None
        widget = last.widget() if last is not None else None
        if isinstance(widget, QDialogButtonBox):
            self.content_layout.insertWidget(count - 1, box)
        else:
            self.content_layout.addWidget(box)
        return self.description_edit

    def description(self):
        """The description text in the box ('' when the dialog has none)."""
        edit = getattr(self, 'description_edit', None)
        return edit.toPlainText().strip() if edit is not None else ''

    def showEvent(self, event):
        super().showEvent(event)
        # Soft white->cyan glow on every interactive element (once, after the
        # subclass has built its content).
        if not getattr(self, "_glow_done", False):
            self._glow_done = True
            try:
                from ..glow import attach_glow_tree
                attach_glow_tree(self)
            except Exception:
                pass
        if getattr(self, "_auto_fit", False) and not getattr(self, "_fitted", False):
            self._fitted = True
            QTimer.singleShot(0, self._fit_to_content)
        else:
            QTimer.singleShot(0, lambda: self._clamp_and_center())
        # Arrival morph, queued AFTER the fit above so it animates into the rect
        # the fit decided (a dialog that pops at full size is the graph-mode
        # flicker).  A later re-fit wins: the morph yields to it.
        QTimer.singleShot(0, self._morph_arrival)

    def _morph_arrival(self):
        """Grow into place on every show — one morph per appearance."""
        morph_window(self)

    def _available_geometry(self):
        """Screen area (minus the taskbar) this dialog may occupy."""
        screen = None
        try:
            screen = self.screen()
        except Exception:
            screen = None
        if screen is None:
            try:
                from PyQt5.QtWidgets import QApplication
                screen = QApplication.primaryScreen()
            except Exception:
                screen = None
        return screen.availableGeometry() if screen is not None else None

    def _clamp_and_center(self, width=None, height=None):
        """Keep the dialog on the available screen and center it, so it is
        never too big to fit nor left hanging off-screen (and never so small
        that its controls are clipped)."""
        try:
            avail = self._available_geometry()
            if avail is None:
                return
            if self.is_maximized_panel():
                # A re-show must not shrink a maximized panel to 92 %.
                self.setGeometry(avail)
                return
            max_w = max(320, int(avail.width() * 0.92))
            max_h = max(240, int(avail.height() * 0.92))
            # Allow shrinking below the design minimum on small screens.
            # Honour any minimum a subclass raised explicitly (its own
            # setMinimumWidth/Height), else the per-dialog floor.
            self.setMinimumSize(min(self.minimumWidth() or self._min_w, max_w),
                                min(self.minimumHeight() or self._min_h, max_h))
            w = self.width() if width is None else width
            h = self.height() if height is None else height
            w = min(max(w, min(self._min_w, max_w)), max_w)
            h = min(max(h, min(self._min_h, max_h)), max_h)
            self.resize(w, h)
            self.move(avail.left() + (avail.width() - w) // 2,
                      avail.top() + (avail.height() - h) // 2)
        except Exception:
            pass

    def _fit_to_content(self):
        """Size the dialog to its OWN content (not a fixed geometry): the width
        follows the content between the per-dialog floor and its standard max,
        the height follows the content, and both are bounded by the screen."""
        try:
            avail = self._available_geometry()
            try:
                self.content_widget.adjustSize()
                hint = self.content_widget.sizeHint()
                content_w = hint.width()
                content_h = hint.height()
            except Exception:
                content_w, content_h = self._min_w, DIALOG_MIN_H
            margin = self.root_layout.contentsMargins().top()
            # Root margins (both sides) + container border / scrollbar slack.
            chrome_w = 2 * margin + 6
            chrome_h = (self.title_bar.height() or 40) + 2 * margin + 28
            # Width follows the content (never below the dialog's floor); the
            # screen is the only upper bound, so a dialog is exactly as wide as
            # its content needs - no shared fixed geometry.
            width = max(content_w + chrome_w, self._min_w)
            height = min(max(content_h + chrome_h, self._min_h), DIALOG_MAX_H)
            if avail is not None:
                width = min(width, int(avail.width() * 0.92))
                height = min(height, int(avail.height() * 0.92))
            self._clamp_and_center(width, height)
        except Exception:
            pass

    # ------------------------------------------------- maximize / restore

    def is_maximized_panel(self):
        """True while the dialog fills the screen (its own maximize, not the
        window manager's - a frameless window never gets one)."""
        return self._saved_geometry is not None

    def toggle_maximized(self, on=None):
        """Fill the available screen, or go back to the rect from before.

        *on* forces the target state (None toggles).  While maximized the
        transparent shadow margin is folded away and the panel corners are
        squared, so the panel really reaches the screen edges instead of
        floating 24 px inside them.  Returns True when now maximized.
        """
        want = (self._saved_geometry is None) if on is None else bool(on)
        if want and self._saved_geometry is None:
            self._saved_geometry = QRect(self.geometry())
            avail = self._available_geometry()
            if avail is not None:
                self.setGeometry(avail)
        elif not want and self._saved_geometry is not None:
            saved, self._saved_geometry = self._saved_geometry, None
            self.setGeometry(saved)
        self._sync_panel_frame()
        return self._saved_geometry is not None

    def _sync_panel_frame(self):
        """Margins / corners / icon for the current maximize state."""
        maximized = self._saved_geometry is not None
        margin = 0 if maximized else DIALOG_SHADOW_MARGIN
        self.root_layout.setContentsMargins(margin, margin, margin, margin)
        radius = 0 if maximized else RADIUS_LG
        self.container.setStyleSheet(_panel_qss(radius))
        self.title_bar.setStyleSheet(_title_bar_qss(radius))
        # A full-screen panel is sized by the screen, not by the grip.
        try:
            self.size_grip.setVisible(not maximized)
        except Exception:
            pass
        # A full-screen drop shadow costs a full-screen blur per repaint.
        try:
            self._shadow.setEnabled(not maximized)
        except Exception:
            pass
        if self.max_btn is not None:
            self.max_btn.setIcon(tabler_qicon(
                "RESTORE" if maximized else "MAXIMIZE", 16))
            self.max_btn.setToolTip(
                _("Restore") if maximized else _("Maximize"))

    def mousePressEvent(self, event):
        if event.button() == Qt.LeftButton and not self.is_maximized_panel():
            # Map event pos to title bar coordinates
            title_bar_pos = self.title_bar.mapFrom(self, event.pos())
            if self.title_bar.rect().contains(title_bar_pos):
                self.old_pos = event.globalPos()
        super().mousePressEvent(event)

    def mouseDoubleClickEvent(self, event):
        """Double-clicking the title bar maximizes / restores."""
        if (event.button() == Qt.LeftButton and self.max_btn is not None
                and self.title_bar.rect().contains(
                    self.title_bar.mapFrom(self, event.pos()))):
            self.old_pos = None
            self.toggle_maximized()
            return
        super().mouseDoubleClickEvent(event)

    def mouseMoveEvent(self, event):
        if self.old_pos and not self.is_maximized_panel():
            delta = event.globalPos() - self.old_pos
            self.move(self.pos() + delta)
            self.old_pos = event.globalPos()
        super().mouseMoveEvent(event)

    # ------------------------------------------------- hover help ("?")

    def _on_help_toggled(self, on):
        if on:
            self.open_help()
        else:
            self.close_help()

    def open_help(self):
        """Show the green hover-help picker: hover any control to read what it
        does and which values it accepts."""
        if self._help_overlay is not None:
            return
        self._help_overlay = HoverHelp(self)
        self._help_overlay.start()
        self._help_esc.setEnabled(True)

    def close_help(self):
        """Hide the picker (ESC, or the "?" button clicked again)."""
        overlay, self._help_overlay = self._help_overlay, None
        if overlay is not None:
            overlay.stop()
            overlay.deleteLater()
        self._help_esc.setEnabled(False)
        if self.help_btn is not None and self.help_btn.isChecked():
            self.help_btn.setChecked(False)

    def mouseReleaseEvent(self, event):
        self.old_pos = None
        super().mouseReleaseEvent(event)
        
    def setWindowTitle(self, title):
        if hasattr(self, 'title_label'):
            self.title_label.setText(title)
        super().setWindowTitle(title)
