"""Input node properties dialog.

One tab per mode the node can run in — Value (type/forward a value),
Question (ask the user), Decision (judge the value, route true/false) and
Speech (read the question out loud) — behind a shared Data input group, so
every combination shows up where it applies instead of stacked in one
column.  Built on ``ModernDialog`` — dark theme, scrollable content,
drag/resize.
"""

import ast
import json
import re

from PyQt5.QtCore import QTimer
from PyQt5.QtWidgets import (
    QVBoxLayout, QHBoxLayout, QLabel, QTextEdit,
    QDialogButtonBox, QLineEdit, QCheckBox, QGroupBox, QComboBox,
    QApplication, QPushButton, QWidget,
)
from .base_dialog import ModernDialog
from .engine_options import fill_kv_combo, kv_value, set_kv_value
from .tts_dialogs import TTSFieldsWidget
from ..i18n import _


def _parse_choices(raw):
    """Tolerant choices reader -> [{'label', 'value'}, ...].

    Stored chains may hold canonical JSON, a Python literal, or the old
    free-text comma/newline list; every shape loads into editor rows.
    """
    data = None
    if isinstance(raw, (list, tuple)):
        data = list(raw)
    elif raw is not None:
        text = str(raw).strip()
        if text:
            for _loader in (json.loads, ast.literal_eval):
                try:
                    data = _loader(text)
                    break
                except Exception:
                    data = None
            if data is None:
                # Split a newline/pipe block only on those separators (a comma
                # inside a label survives); a single line is comma split.
                sep = r"[\n|]+" if re.search(r"[\n|]", text) else r","
                data = [p for p in re.split(sep, text) if p.strip()]
    if isinstance(data, dict):
        data = list(data.items())
    out = []
    for item in (data or []):
        if isinstance(item, dict):
            label = str(item.get("label") or item.get("value") or "").strip()
            value = str(item.get("value") or item.get("label") or "").strip()
        elif isinstance(item, (list, tuple)) and len(item) == 2:
            label = str(item[0]).strip()
            value = str(item[1] or item[0]).strip()
        else:
            label = value = str(item).strip().strip('"\'').strip()
        if label:
            out.append({"label": label, "value": value or label})
    return out


class InputPropertiesDialog(ModernDialog):
    """Dialog for configuring Input node value + TTS (speak prompt) properties."""

    # Tab order, built in setup_ui() in this exact order.
    _TAB_VALUE, _TAB_QUESTION, _TAB_DECISION, _TAB_SPEECH = range(4)

    def __init__(self, parent=None, config=None):
        super().__init__(parent, title=_("Input Node Properties"), help_topic="node-dialogs")
        # The dialog is fitted to the CURRENT tab's content (see
        # _refit_to_current_tab); a stretched scroll area would keep the
        # tallest page's height and leave dead space on every short tab.
        try:
            self.scroll_area.setWidgetResizable(False)
        except Exception:
            pass
        self.setModal(True)
        # Wider than the old stack: the mode tabs + explanations read badly in a
        # narrow column (fields were full-bleed and help text wrapped to 4 lines).
        self.setMinimumSize(640, 320)
        self.config = config or {}
        self.setup_ui()
        self.load_config()

    def setup_ui(self):
        layout = self.content_layout

        # ── Data input — shared by every mode ──
        # The value itself is mode-independent: the tabs below only decide
        # HOW that value is produced and where it goes, so the data fields
        # stay visible whichever mode is open (Decision judges this value).
        data_group = QGroupBox(_("Data input (the value this node supplies)"))
        data_layout = QVBoxLayout(data_group)
        data_layout.setSpacing(6)

        data_layout.addWidget(QLabel(_("Instruction label (describes what to input):")))
        self.label_edit = QLineEdit()
        data_layout.addWidget(self.label_edit)

        data_layout.addWidget(QLabel(_("Default value (optional):")))
        self.default_edit = QLineEdit()
        data_layout.addWidget(self.default_edit)
        layout.addWidget(data_group)

        # ── One tab per mode ──
        # Shares the LLM dialog's shrink-to-current-page tab widget so a short
        # mode does not inherit the tallest mode's height.
        from .llm_dialogs import _ShrinkTabWidget
        self.tab_widget = _ShrinkTabWidget()
        self.tab_widget.currentChanged.connect(self._refit_to_current_tab)
        self._build_value_tab()
        self._build_question_tab()
        self._build_decision_tab()
        self._build_speech_tab()
        layout.addWidget(self.tab_widget)

        # ── Buttons ──
        button_box = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        ok_btn = button_box.button(QDialogButtonBox.Ok)
        cancel_btn = button_box.button(QDialogButtonBox.Cancel)
        if ok_btn:
            ok_btn.setText(_("OK"))
            ok_btn.setProperty("class", "primary")
        if cancel_btn:
            cancel_btn.setText(_("Cancel"))
        button_box.accepted.connect(self.accept)
        button_box.rejected.connect(self.reject)
        layout.addWidget(button_box)
        self._refit_to_current_tab()

    # ------------------------------------------------------------------
    # Mode tabs
    # ------------------------------------------------------------------

    def _tab_page(self, title, explanation):
        """Add a tab page with a one-line explanation of what the mode does."""
        page = QWidget()
        page_layout = QVBoxLayout(page)
        page_layout.setContentsMargins(16, 14, 16, 14)
        page_layout.setSpacing(10)
        hint = QLabel(explanation)
        hint.setWordWrap(True)
        hint.setStyleSheet("color: #8a8a8a; font-size: 11px;")
        page_layout.addWidget(hint)
        self.tab_widget.addTab(page, title)
        return page_layout

    def _build_value_tab(self):
        """Value mode: how the value is produced and where it is delivered."""
        layout = self._tab_page(_("Value"), _(
            "Supplies the value as-is: the LLM fills it when agent-modifiable, "
            "otherwise the default value is used (empty default = carry the "
            "upstream value).  Then it is typed on screen \u2014 or only "
            "forwarded downstream when passthrough is ON."
        ))

        self.agent_cb = QCheckBox(_("Agent-modifiable (LLM fills this field)"))
        self.agent_cb.setWhatsThis(_(
            "ON: in agent mode the system chain's LLM derives this value from\n"
            "the user request and the reasoning context.\n"
            "OFF: the value comes from the data input above instead."
        ))
        layout.addWidget(self.agent_cb)

        self.web_mode_cb = QCheckBox(_("Write target: browser page"))
        self.web_mode_cb.setWhatsThis(_(
            "ON: the value is written into the focused element of the chain's\n"
            "browser.  It never falls back to the desktop.\n"
            "OFF: the value is written on the desktop (the focused window).\n"
            "Not used in passthrough \u2014 passthrough writes nothing."
        ))
        layout.addWidget(self.web_mode_cb)

        self.passthrough_cb = QCheckBox(_("Data passthrough (no screen typing)"))
        self.passthrough_cb.setWhatsThis(_(
            "ON: this node only forwards the value to the LLM / Code /\n"
            "Conditional nodes it is connected to \u2014 nothing is typed anywhere.\n"
            "OFF: the resolved value is written to the write target above."
        ))
        layout.addWidget(self.passthrough_cb)
        # Passthrough types nothing, so web mode is meaningless there \u2014 keep
        # the two gates visually consistent.
        self.passthrough_cb.toggled.connect(
            lambda checked: self.web_mode_cb.setEnabled(not checked)
        )

    def _build_question_tab(self):
        """Question mode: ask the user for a fresh value."""
        layout = self._tab_page(_("Question"), _(
            "Asks the user for the value when a user prompt is set: in the "
            "agent overlay (agent mode) or a popup (manual mode).  An empty "
            "reply falls back to the default value."
        ))

        layout.addWidget(QLabel(_("User prompt (shown when agent asks for input):")))
        self.prompt_edit = QLineEdit()
        self.prompt_edit.setPlaceholderText(_("e.g. What should I search for on LinkedIn?"))
        layout.addWidget(self.prompt_edit)

        layout.addWidget(QLabel(_("Question mode:")))
        self.question_mode_combo = QComboBox()
        self.question_mode_combo.addItems(["text", "yes_no", "choice"])
        layout.addWidget(self.question_mode_combo)

        layout.addWidget(QLabel(_("Choices (when question mode is 'choice'):")))

        # Visual option editor — the user never types JSON by hand.  Each row
        # is one choice: label shown on the button, optional value returned to
        # the chain (empty = the label).
        self.choices_group = QWidget()
        self._choices_rows_layout = QVBoxLayout(self.choices_group)
        self._choices_rows_layout.setContentsMargins(0, 0, 0, 0)
        self._choices_rows_layout.setSpacing(6)
        layout.addWidget(self.choices_group)
        self._choice_rows = []

        choices_btns = QHBoxLayout()
        choices_btns.setSpacing(8)
        self.add_choice_btn = QPushButton(_("+ Add option"))
        self.add_choice_btn.clicked.connect(lambda: self._add_choice_row("", ""))
        choices_btns.addWidget(self.add_choice_btn)
        choices_btns.addStretch()
        layout.addLayout(choices_btns)

        self.route_answer_cb = QCheckBox(_("Route yes/no answers (true/false ports)"))
        self.route_answer_cb.setWhatsThis(_(
            "ON: with question mode yes/no, the user's answer itself drives the\n"
            "true/false output ports (yes -> true).  No input+conditional pair\n"
            "needed.  Ignored while Decision mode is ON (that judgement wins)."
        ))
        layout.addWidget(self.route_answer_cb)

        # One row, not a second card: a group box around three single-line
        # checkboxes only added padding.
        layout.addWidget(QLabel(_("Accepted input kinds:")))
        media_row = QHBoxLayout()
        media_row.setSpacing(18)
        self.accept_text_cb = QCheckBox(_("Text"))
        media_row.addWidget(self.accept_text_cb)
        self.accept_images_cb = QCheckBox(_("Images"))
        media_row.addWidget(self.accept_images_cb)
        self.accept_documents_cb = QCheckBox(_("Documents (text is extracted)"))
        media_row.addWidget(self.accept_documents_cb)
        media_row.addStretch()
        layout.addLayout(media_row)

        self.question_mode_combo.currentTextChanged.connect(self._sync_question_fields)

    def _build_decision_tab(self):
        """Decision mode: judge the value and route true/false."""
        layout = self._tab_page(_("Decision"), _(
            "Judges the value from Data input above (default value, agent fill "
            "or the user's answer) against the criterion and routes the "
            "true/false output ports.  While routing, nothing is typed on "
            "screen \u2014 the value is still stored for downstream nodes."
        ))

        self.decision_mode_cb = QCheckBox(_("Decision mode (the node itself decides)"))
        self.decision_mode_cb.setWhatsThis(_(
            "ON: the resolved value is judged against the criterion below by a\n"
            "small LLM turn (or the embedded Laya engine) and the node routes its\n"
            "true/false output ports.  No regex; unanswerable input takes the\n"
            "configured default branch (fail-closed by default).\n"
            "OFF: the node only supplies its value (Value / Question modes)."
        ))
        layout.addWidget(self.decision_mode_cb)

        criterion_label = QLabel(_("Criterion (natural language, e.g. 'The input asks for a product search'):"))
        criterion_label.setWordWrap(True)
        layout.addWidget(criterion_label)
        self.decision_criterion_edit = QLineEdit()
        layout.addWidget(self.decision_criterion_edit)

        # Evaluator + KV cache share one row: both are short dropdowns and
        # stacking them left a tall, sparse column.
        eval_row = QHBoxLayout()
        eval_row.setSpacing(12)
        eval_col = QVBoxLayout()
        eval_col.setSpacing(4)
        eval_col.addWidget(QLabel(_("Evaluator:")))
        self.decision_evaluator_combo = QComboBox()
        self.decision_evaluator_combo.addItems(["llm", "laya"])
        self.decision_evaluator_combo.setToolTip(_(
            "llm: one small true/false turn.\n"
            "laya: the embedded Laya engine (typed noul question, zero parsing);\n"
            "falls back to llm when the engine is unreachable."
        ))
        eval_col.addWidget(self.decision_evaluator_combo)
        eval_row.addLayout(eval_col, 1)

        kv_col = QVBoxLayout()
        kv_col.setSpacing(4)
        kv_col.addWidget(QLabel(_("Decision KV cache (llama.cpp only):")))
        self.decision_kv_combo = QComboBox()
        fill_kv_combo(self.decision_kv_combo)
        self.decision_kv_combo.setToolTip(_(
            "KV cache quantisation for the local llama.cpp engine (cache only, "
            "never the model weights). 'Auto' uses the global default."
        ))
        kv_col.addWidget(self.decision_kv_combo)
        eval_row.addLayout(kv_col, 2)
        layout.addLayout(eval_row)

        model_label = QLabel(_("Decision model (dropdown; blank = chain LLM node, else app default):"))
        model_label.setWordWrap(True)
        layout.addWidget(model_label)
        self.decision_model_combo = QComboBox()
        self.decision_model_combo.setEditable(True)
        self.decision_model_combo.setToolTip(_(
            "GGUF models from AI/models/, Ollama tags, and cloud provider\n"
            "models as \"provider:model\" (configure keys in AI Settings).\n"
            "Blank borrows the chain's LLM node model; with neither, the\n"
            "app default model is used."
        ))
        try:
            from .llm_dialogs import get_llamacpp_models
            _gguf = get_llamacpp_models() or []
            if _gguf:
                self.decision_model_combo.addItems([str(m) for m in _gguf])
            # Cloud / server providers as "<provider>:<model>" plus cached
            # Ollama tags \u2014 the gateway routes whatever is picked here.
            from AI.model_cache import get_cached_models
            names = list(get_cached_models() or [])
            try:
                from AI import byok
                names = byok.prefixed_model_names() + names
            except Exception:
                pass
            for name in dict.fromkeys([str(n) for n in names if n]):
                if self.decision_model_combo.findText(name) < 0:
                    self.decision_model_combo.addItem(name)
        except Exception:
            pass
        layout.addWidget(self.decision_model_combo)

        self.decision_default_cb = QCheckBox(_("Default branch when unanswerable: TRUE (fail-closed FALSE otherwise)"))
        layout.addWidget(self.decision_default_cb)

        # Only meaningful while Decision mode is ON.
        self._decision_fields = [
            self.decision_criterion_edit,
            self.decision_evaluator_combo,
            self.decision_model_combo,
            self.decision_kv_combo,
            self.decision_default_cb,
        ]
        self.decision_mode_cb.toggled.connect(self._sync_decision_fields)

    def _build_speech_tab(self):
        """Speech mode: read the question out loud."""
        layout = self._tab_page(_("Speech"), _(
            "Reads the question out loud when the agent asks for input: the "
            "static text below, or the user prompt (Question tab) when it "
            "is empty."
        ))

        self.tts_enabled_cb = QCheckBox(_("Speak this prompt"))
        self.tts_enabled_cb.setWhatsThis(_(
            "Speaks the static text below, or the user prompt (Question tab),\n"
            "when the agent asks for input in the overlay."
        ))
        layout.addWidget(self.tts_enabled_cb)

        layout.addWidget(QLabel(_("Text to speak (optional, overrides user prompt):")))
        self.tts_text_edit = QTextEdit()
        self.tts_text_edit.setMaximumHeight(70)
        layout.addWidget(self.tts_text_edit)

        self.tts_voice_fields = TTSFieldsWidget()
        layout.addWidget(self.tts_voice_fields)

    def _sync_question_fields(self, *_):
        """Show only the question options the chosen question mode uses."""
        mode = self.question_mode_combo.currentText()
        is_choice = mode == "choice"
        self.choices_group.setEnabled(is_choice)
        self.add_choice_btn.setEnabled(is_choice)
        self._sync_route_answer()

    def _sync_decision_fields(self, *_):
        """Decision settings only apply while Decision mode is ON."""
        on = self.decision_mode_cb.isChecked()
        for widget in self._decision_fields:
            widget.setEnabled(on)
        self._sync_route_answer()

    def _sync_route_answer(self):
        """Answer routing needs a yes/no question, and the node's own
        decision (when ON) takes precedence over it at runtime."""
        valid = self.question_mode_combo.currentText() == "yes_no"
        if not valid and self.route_answer_cb.isChecked():
            # Routing cannot exist without a yes/no question: uncheck it so
            # the true/false ports it owns are removed on apply instead of
            # lingering as half-working ports.
            self.route_answer_cb.setChecked(False)
        self.route_answer_cb.setEnabled(
            valid and not self.decision_mode_cb.isChecked()
        )

    def _add_choice_row(self, label="", value="", refit=True):
        """Append one visual choice row (label -> optional returned value)."""
        row = QWidget()
        row_layout = QHBoxLayout(row)
        row_layout.setContentsMargins(0, 0, 0, 0)
        row_layout.setSpacing(8)
        label_edit = QLineEdit()
        label_edit.setPlaceholderText(_("Option label (the button text)"))
        label_edit.setText(label)
        value_edit = QLineEdit()
        value_edit.setPlaceholderText(_("Value returned (optional — empty = label)"))
        value_edit.setText(value)
        remove_btn = QPushButton("×")
        remove_btn.setProperty("class", "danger")
        remove_btn.setFixedWidth(34)
        remove_btn.setToolTip(_("Remove this option"))
        entry = [row, label_edit, value_edit]
        remove_btn.clicked.connect(lambda *_: self._remove_choice_row(entry))
        row_layout.addWidget(label_edit, 3)
        row_layout.addWidget(value_edit, 2)
        row_layout.addWidget(remove_btn)
        self._choices_rows_layout.addWidget(row)
        self._choice_rows.append(entry)
        if refit:
            self._refit_to_current_tab()
        return entry

    def _remove_choice_row(self, entry):
        """Drop one choice row and re-fit the dialog to the shorter page."""
        try:
            if entry in self._choice_rows:
                self._choice_rows.remove(entry)
            entry[0].setParent(None)
            entry[0].deleteLater()
        except Exception:
            pass
        self._refit_to_current_tab()

    def _set_choices(self, raw):
        """Rebuild the editor rows from a stored choices value."""
        for entry in list(self._choice_rows):
            try:
                entry[0].setParent(None)
                entry[0].deleteLater()
            except Exception:
                pass
        self._choice_rows = []
        for item in _parse_choices(raw):
            self._add_choice_row(item["label"], item["value"], refit=False)

    def _choices_json(self):
        """Editor rows as the canonical JSON list stored on the node.

        Every consumer (executor parser, builder allowlist, chain JSON) reads
        one shape: a JSON list of {'label', 'value'} pairs; an empty row is
        skipped and an empty editor stores ``[]``.
        """
        out = []
        for _row, label_edit, value_edit in self._choice_rows:
            label = label_edit.text().strip()
            value = value_edit.text().strip()
            if not label and not value:
                continue
            out.append({"label": label or value, "value": value or label})
        return json.dumps(out, ensure_ascii=False)

    # ------------------------------------------------------------------
    # Fit to the current tab (same convention as the LLM dialog)
    # ------------------------------------------------------------------

    def _refit_to_current_tab(self, *_):
        """Re-fit the dialog to the tab that just became current.

        A plain tab widget forces the tallest page's height on every tab; the
        shrink tab widget reports only the current page.  The parent layout's
        CACHED size is dropped first so the fit reads the post-invalidate
        sizes, then the dialog is fitted on the next loop tick.
        """
        try:
            if self.tab_widget.currentWidget() is None:
                return
            self.tab_widget.updateGeometry()
            self.content_layout.invalidate()
            self.content_widget.updateGeometry()
            self.scroll_area.updateGeometry()
        except Exception:
            pass
        QTimer.singleShot(0, self._apply_fit)

    def _apply_fit(self):
        """Size the content AND the dialog to the current tab's content."""
        try:
            if self.tab_widget.currentWidget() is None:
                return
            hint = self.content_layout.sizeHint()
            # Chrome = everything around the scroll viewport (title bar, grip, borders).
            chrome = self.size() - self.scroll_area.viewport().size()
            width = max(640, hint.width() + max(chrome.width(), 34))
            height = max(300, hint.height() + max(chrome.height(), 60))
            scr = QApplication.primaryScreen()
            if scr is not None:
                avail = scr.availableGeometry()
                width = min(width, avail.width() - 60)
                height = min(height, avail.height() - 60)
            # Pin the content to the current tab AND to the dialog's width, so
            # the wider floor stretches the cards instead of leaving a blank
            # band beside a narrow content column.
            self.content_widget.setFixedSize(
                max(hint.width(), width - chrome.width()), hint.height())
            self.resize(width, height)
        except Exception:
            pass

    def showEvent(self, event):
        super().showEvent(event)
        self._refit_to_current_tab()

    def load_config(self):
        cfg = self.config
        self.label_edit.setText(cfg.get("label", ""))
        self.default_edit.setText(cfg.get("default_value", ""))
        self.prompt_edit.setText(cfg.get("user_prompt", ""))
        self.passthrough_cb.setChecked(bool(cfg.get("passthrough", False)))
        self.web_mode_cb.setChecked(bool(cfg.get("web_mode", False)))
        self.web_mode_cb.setEnabled(not bool(cfg.get("passthrough", False)))
        self.agent_cb.setChecked(bool(cfg.get("agent_modifiable", False)))

        self.decision_mode_cb.setChecked(bool(cfg.get("decision_mode", False)))
        self.decision_criterion_edit.setText(cfg.get("decision_criterion", "") or "")
        evaluator = str(cfg.get("decision_evaluator") or "llm").strip().lower()
        self.decision_evaluator_combo.setCurrentText(evaluator if evaluator in ("llm", "laya") else "llm")
        self.decision_model_combo.setCurrentText(cfg.get("decision_model", "") or "")
        set_kv_value(self.decision_kv_combo, cfg.get("decision_kv_type") or "")
        self.decision_default_cb.setChecked(bool(cfg.get("decision_default", False)))
        self.route_answer_cb.setChecked(bool(cfg.get("route_on_answer", False)))

        qmode = str(cfg.get("question_mode") or "text").strip().lower()
        self.question_mode_combo.setCurrentText(qmode if qmode in ("text", "yes_no", "choice") else "text")
        self._set_choices(cfg.get("choices", "[]") or "[]")

        self.accept_text_cb.setChecked(bool(cfg.get("accept_text", True)))
        self.accept_images_cb.setChecked(bool(cfg.get("accept_images", False)))
        self.accept_documents_cb.setChecked(bool(cfg.get("accept_documents", False)))

        self.tts_enabled_cb.setChecked(bool(cfg.get("tts_enabled", False)))
        self.tts_text_edit.setPlainText(cfg.get("tts_text", "") or "")
        self.tts_voice_fields.load_config({
            "language": cfg.get("tts_language", "en"),
            "voice_model": cfg.get("tts_voice_model", ""),
            "speed": cfg.get("tts_speed", 1.0),
            "speaker_id": cfg.get("tts_speaker_id"),
        })

        # Field enable states follow the loaded mode flags.
        self._sync_question_fields()
        self._sync_decision_fields()

        # Open on the mode the node is actually configured for.
        if self.decision_mode_cb.isChecked():
            self.tab_widget.setCurrentIndex(self._TAB_DECISION)
        elif self.prompt_edit.text().strip():
            self.tab_widget.setCurrentIndex(self._TAB_QUESTION)

    def get_config(self):
        """Return the current dialog state as a node config dict."""
        config = self.tts_voice_fields.get_config()
        config.update({
            "label": self.label_edit.text(),
            "default_value": self.default_edit.text(),
            "user_prompt": self.prompt_edit.text(),
            "passthrough": self.passthrough_cb.isChecked(),
            "web_mode": self.web_mode_cb.isChecked(),
            "agent_modifiable": self.agent_cb.isChecked(),
            "decision_mode": self.decision_mode_cb.isChecked(),
            "decision_criterion": self.decision_criterion_edit.text(),
            "decision_evaluator": self.decision_evaluator_combo.currentText(),
            "decision_model": self.decision_model_combo.currentText().strip(),
            "decision_kv_type": kv_value(self.decision_kv_combo),
            "decision_default": self.decision_default_cb.isChecked(),
            "question_mode": self.question_mode_combo.currentText(),
            "choices": self._choices_json(),
            "route_on_answer": self.route_answer_cb.isChecked(),
            "accept_text": self.accept_text_cb.isChecked(),
            "accept_images": self.accept_images_cb.isChecked(),
            "accept_documents": self.accept_documents_cb.isChecked(),
            "tts_enabled": self.tts_enabled_cb.isChecked(),
            "tts_text": self.tts_text_edit.toPlainText(),
        })
        return config
