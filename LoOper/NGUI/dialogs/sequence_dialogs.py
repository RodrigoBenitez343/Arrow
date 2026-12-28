# dialogs/sequence_dialogs.py

import json

from .base_dialog import ModernDialog
from PyQt5.QtWidgets import (QVBoxLayout, QHBoxLayout, QLabel, QLineEdit,
                             QDialogButtonBox, QCheckBox, QGroupBox, QPushButton,
                             QScrollArea, QWidget, QGridLayout, QComboBox)
from ..i18n import _


#: Per-step match strictness.  Keys are what the player reads
#: (action_handlers.MATCH_MODES plus 'exact'); 'high' is the default, so an
#: untouched step can never crawl down to a 0.65 lookalike.
STEP_MATCH_CHOICES = (
    ('exact', _("Exact - element match or identical pixels only")),
    ('high', _("High (0.85) - default")),
    ('medium', _("Medium (0.75)")),
    ('loose', _("Loose (0.65) - may click a lookalike")),
)
DEFAULT_STEP_MATCH = 'high'


class SequenceStepsDialog(ModernDialog):
    """Per-step match strictness for one recorded desktop sequence.

    A step's mode is a HARD threshold: only that one template check runs, and a
    miss fails the step (routing the sequence node's 'fallback' port).  The old
    replay cascade walked down to 0.65, so a step whose template had changed
    could click something merely similar.
    """

    def __init__(self, actions, current_steps=None, parent=None):
        super().__init__(parent, title=_("Steps"), help_topic="sequence-dialog")
        self._combos = {}

        self.content_layout.addWidget(QLabel(_(
            "The one confidence each step's template check must reach. Lower "
            "checks never run: a miss FAILS the step and routes the node's "
            "fallback port.")))

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        inner = QWidget()
        grid = QGridLayout(inner)
        grid.setContentsMargins(0, 0, 0, 0)
        current_steps = current_steps or {}
        for index, action in enumerate(actions or []):
            grid.addWidget(QLabel(self._step_label(index, action)), index, 0)
            combo = QComboBox()
            for key, label in STEP_MATCH_CHOICES:
                combo.addItem(label, key)
            mode = str(current_steps.get(str(index))
                       or current_steps.get(index)
                       or DEFAULT_STEP_MATCH)
            pos = combo.findData(mode)
            combo.setCurrentIndex(pos if pos >= 0 else combo.findData(DEFAULT_STEP_MATCH))
            grid.addWidget(combo, index, 1)
            self._combos[index] = combo
        scroll.setWidget(inner)
        self.content_layout.addWidget(scroll)

        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.button(QDialogButtonBox.Ok).setText(_("OK"))
        buttons.button(QDialogButtonBox.Cancel).setText(_("Cancel"))
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        self.content_layout.addWidget(buttons)

    def get_steps(self):
        """{step index as str: mode}, storing only NON-default steps."""
        return {str(i): combo.currentData() for i, combo in self._combos.items()
                if combo.currentData() != DEFAULT_STEP_MATCH}

    @staticmethod
    def _step_label(index, action):
        action = action if isinstance(action, dict) else {}
        element = action.get('element') or {}
        target = str(element.get('name') or '')
        if not target:
            coords = action.get('coordinates') or {}
            target = "(%s, %s)" % (coords.get('x', '?'), coords.get('y', '?'))
        return "#%d %s - %s" % (index + 1, action.get('type', '?'), target[:48])


class SequencePropertiesDialog(ModernDialog):
    """Dialog for editing sequence properties"""
    
    def __init__(self, sequence_config, parent=None, sequence_path=None):
        super().__init__(parent, title=_("Sequence Properties"), help_topic="sequence-dialog")
        
        # Recorded steps power the per-step match selector below.
        self._actions = self._load_actions(sequence_path)
        self._step_match = dict(sequence_config.get('step_match') or {})
        
        # Use content_layout from ModernDialog
        _content_layout = self.content_layout
        _card = QGroupBox(_("Sequence Properties"))
        _card_layout = QVBoxLayout(_card)
        _card_layout.setContentsMargins(0, 0, 0, 0)
        _card_layout.setSpacing(8)
        self.layout = _card_layout

        self.loop_count_label = QLabel(_("Loop Count:"))
        self.loop_count_input = QLineEdit(str(sequence_config.get('loop_count', 1)))
        self.layout.addWidget(self.loop_count_label)
        self.layout.addWidget(self.loop_count_input)
        
        self.extra_delay_label = QLabel(_("Extra Delay (s):"))
        self.extra_delay_input = QLineEdit(str(sequence_config.get('extra_delay', 1.0)))
        self.layout.addWidget(self.extra_delay_label)
        self.layout.addWidget(self.extra_delay_input)

        # Desktop execution: click drift - each click lands a random distance
        # from the matched centre instead of the identical pixel every time.
        self.click_drift_label = QLabel(_("Click Drift (px, min-max):"))
        self.click_drift_label.setToolTip(
            _("Random offset applied to each click so it never lands on the exact "
              "same pixel. Set both to 0 to click the match centre precisely.")
        )
        self.layout.addWidget(self.click_drift_label)
        click_drift_layout = QHBoxLayout()
        self.click_drift_min_input = QLineEdit(str(sequence_config.get('click_drift_min', 5.0)))
        self.click_drift_max_input = QLineEdit(str(sequence_config.get('click_drift_max', 10.0)))
        click_drift_layout.addWidget(self.click_drift_min_input)
        click_drift_layout.addWidget(self.click_drift_max_input)
        self.layout.addLayout(click_drift_layout)

        # What this sequence DOES — the orchestrator reads it when the node is
        # used as a mini brain (label + structural hint are the fallback).
        self.description_label = QLabel(_("Description (what this sequence does):"))
        self.description_input = QLineEdit(str(sequence_config.get('description', '') or ''))
        self.description_input.setPlaceholderText(
            _("e.g. Open the LinkedIn jobs page and click the first result"))
        self.layout.addWidget(self.description_label)
        self.layout.addWidget(self.description_input)

        use_app_opened = sequence_config.get('use_app_opened', True)
        self.use_app_opened_checkbox = QCheckBox(_("Use recorded app context (open/focus app)"))
        self.use_app_opened_checkbox.setChecked(bool(use_app_opened))
        self.layout.addWidget(self.use_app_opened_checkbox)

        # Repeating sets keep listing rows that are scrolled out of the list;
        # without this the set stops at the rows that were on screen (or, worse,
        # clicks where those rows WOULD be).  On = wheel the list until the next
        # row is visible.
        self.auto_scroll_checkbox = QCheckBox(_(
            "Auto-scroll repeating sets (scroll the list to rows that are out of view)"))
        self.auto_scroll_checkbox.setChecked(
            bool(sequence_config.get('auto_scroll_repeat', True)))
        self.layout.addWidget(self.auto_scroll_checkbox)

        # Each toggle puts ITS OWN execution port on the node (see
        # SequenceNode.update_output_ports) - the desktop twin of the web
        # sequence's 'entity_exhausted' toggle.  Untoggled = no port and the
        # node always continues on its base 'output'.
        branch_group = QGroupBox(_("Branch ports (each toggle adds a port)"))
        branch_layout = QVBoxLayout(branch_group)
        branch_layout.setContentsMargins(0, 0, 0, 0)
        branch_layout.setSpacing(8)
        enabled_branches = sequence_config.get('branch_items') or []
        self.branch_checks = {}
        for key, label in (
            ('entity_exhausted', _(
                "entity_exhausted — taken when the repeating set has no "
                "element left to click (untoggled: 'output' always runs)")),
            ('fallback', _(
                "fallback — taken when a step fails (no match, error, or its "
                "fallback sequence ran) (untoggled: 'output' always runs)")),
        ):
            cb = QCheckBox(label)
            cb.setToolTip(label)
            cb.setChecked(key in enabled_branches)
            branch_layout.addWidget(cb)
            self.branch_checks[key] = cb
        branch_note = QLabel(_(
            "Priority per run: 'fallback', then 'entity_exhausted', else "
            "'output'. A port only exists while its toggle is on."))
        branch_note.setWordWrap(True)
        branch_layout.addWidget(branch_note)
        self.layout.addWidget(branch_group)

        # Per-step match strictness: the replay ladder is capped per step, so a
        # step whose template changed fails instead of clicking a lookalike.
        steps_group = QGroupBox(_("Step matching"))
        steps_layout = QVBoxLayout(steps_group)
        steps_layout.setContentsMargins(0, 0, 0, 0)
        steps_layout.setSpacing(8)
        self._step_summary = QLabel(self._describe_steps())
        self._step_summary.setWordWrap(True)
        steps_layout.addWidget(self._step_summary)
        steps_button = QPushButton(_("Steps…"))
        steps_button.setEnabled(bool(self._actions))
        steps_button.setToolTip(_(
            "Set each recorded step's match threshold (exact or a confidence). "
            "A miss fails the step instead of trying lower confidence."))
        steps_button.clicked.connect(self._open_steps)
        steps_layout.addWidget(steps_button)
        self.layout.addWidget(steps_group)
        
        _content_layout.addWidget(_card)
        self.layout = _content_layout

        self.button_box = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        # Localize button texts
        ok_btn = self.button_box.button(QDialogButtonBox.Ok)
        cancel_btn = self.button_box.button(QDialogButtonBox.Cancel)
        if ok_btn:
            ok_btn.setText(_("OK"))
        if cancel_btn:
            cancel_btn.setText(_("Cancel"))
        self.button_box.accepted.connect(self.accept)
        self.button_box.rejected.connect(self.reject)
        self.layout.addWidget(self.button_box)
        
    def get_properties(self):
        """Get the properties from the dialog"""
        drift_min = self._drift_value(self.click_drift_min_input.text(), 5.0)
        drift_max = self._drift_value(self.click_drift_max_input.text(), 10.0)
        if drift_max < drift_min:
            drift_min, drift_max = drift_max, drift_min
        return {
            'loop_count': int(self.loop_count_input.text()),
            'extra_delay': float(self.extra_delay_input.text()),
            'use_app_opened': bool(self.use_app_opened_checkbox.isChecked()),
            'auto_scroll_repeat': bool(self.auto_scroll_checkbox.isChecked()),
            'click_drift_min': drift_min,
            'click_drift_max': drift_max,
            'branch_items': [k for k, cb in self.branch_checks.items()
                             if cb.isChecked()],
            'step_match': dict(self._step_match),
            'description': self.description_input.text().strip(),
        }

    def _load_actions(self, sequence_path):
        """Recorded steps of the sequence file, or [] when it is not readable."""
        if not sequence_path:
            return []
        try:
            with open(sequence_path, 'r', encoding='utf-8') as handle:
                return list(json.load(handle).get('actions') or [])
        except Exception:
            return []

    def _open_steps(self):
        dialog = SequenceStepsDialog(self._actions, self._step_match, self)
        try:
            if dialog.exec_() == dialog.Accepted:
                self._step_match = dialog.get_steps()
                self._step_summary.setText(self._describe_steps())
        finally:
            dialog.deleteLater()

    def _describe_steps(self):
        if not self._actions:
            return _("No recorded steps found for this sequence.")
        strict = sum(1 for mode in self._step_match.values() if mode != DEFAULT_STEP_MATCH)
        return _(
            "{total} steps · {tuned} tuned · the rest use the default High "
            "(0.85). Each step runs one check; a miss fails it."
        ).format(total=len(self._actions), tuned=strict)

    @staticmethod
    def _drift_value(text, default):
        """Parse a drift field; unparseable input keeps the default, negatives clamp to 0."""
        try:
            return max(0.0, float(text))
        except (TypeError, ValueError):
            return default
