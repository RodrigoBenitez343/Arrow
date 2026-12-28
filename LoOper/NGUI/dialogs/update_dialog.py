"""Updates: the peer release channel, shown while it works.

Not a button with a spinner.  The channel is a network of machines, so this
dialog shows the funnel as it happens, in the app's own dialog shell
(``ModernDialog``) and vocabulary:

* a stat card - version running here, live connections, what this machine can
  seed, and the peer's role;
* every release the channel advertises, with which ones THIS machine holds and
  a download for any of them (not only the newest);
* the peer's own decisions as a live log (who connected, what the channel
  offers, what was downloaded or seeded here).

Reuses ``updater.check_for_update`` / ``updater.list_versions`` /
``updater.download_version`` (all Qt-free) and ``updater_ui.install_release``
(the prompt + msiexec hand-off), so the launch check and this dialog share one
code path.
"""

import functools
import logging
import time

from PyQt5.QtCore import QThread, Qt, QTimer, pyqtSignal
from PyQt5.QtGui import QColor, QTextCharFormat, QTextCursor
from PyQt5.QtWidgets import (
    QAbstractItemView,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QPlainTextEdit,
    QPushButton,
    QSplitter,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from .base_dialog import ModernDialog
from ..constants import (
    ACCENT_COLOR,
    BLOCK_COLOR,
    BLOCK_HOVER,
    DANGER_COLOR,
    HAIRLINE,
    MEDIUM_GREY,
    RADIUS_MD,
    TEXT_COLOR,
    TEXT_MUTED,
)
from ..i18n import _
from ..icons import tabler_qicon

try:  # LoOper/ on sys.path: the app and the test suite both run that way
    from LoOper.version import APP_VERSION
except ImportError:
    from version import APP_VERSION

try:
    from updater import check_for_update, download_version, list_versions, peer_state, recent_events
except ImportError:
    from LoOper.updater import (
        check_for_update,
        download_version,
        list_versions,
        peer_state,
        recent_events,
    )

try:
    from updater_ui import install_release
except ImportError:
    from LoOper.updater_ui import install_release

logger = logging.getLogger("looper.update_dialog")


def _guarded(fn):
    """Never let a slot raise.

    PyQt5 turns an unhandled exception inside a slot into qFatal: the WHOLE app
    aborts. That is what a click on "List releases" did - one release with an
    empty notes field raised IndexError here and took the session with it.
    A bad row must cost a status line, not the user's work.
    """

    @functools.wraps(fn)
    def wrapper(self, *args, **kwargs):
        try:
            return fn(self, *args, **kwargs)
        except Exception as e:  # noqa: BLE001 - this is the last line of defence
            logger.exception("update dialog: %s failed", fn.__name__)
            try:
                self._set_status(
                    _("Updates: {name} failed: {error}").format(
                        name=fn.__name__, error=e), error=True)
            except Exception:
                pass
            return None

    return wrapper

# A funnel line nobody can pick out of forty is not a log.  These are the same
# semantic colours the rest of the UI uses for the same three meanings.
WARN_COLOR = "#fbbf24"
INFO_COLOR = "#c9cdd4"
_LEVEL_COLORS = {"warn": WARN_COLOR, "warning": WARN_COLOR,
                 "error": DANGER_COLOR, "critical": DANGER_COLOR}

# The release table and the card share the dialog theme's planes: a card fill
# (BLOCK_COLOR) with a hairline border, rows in the raised plane (MEDIUM_GREY).
_CARD_QSS = f"""
    QFrame {{
        background-color: {BLOCK_COLOR};
        border: 1px solid {HAIRLINE};
        border-radius: {RADIUS_MD}px;
    }}
"""

_TABLE_QSS = f"""
    QTableWidget {{
        background-color: {MEDIUM_GREY};
        color: {TEXT_COLOR};
        gridline-color: {HAIRLINE};
        border: 1px solid {HAIRLINE};
        border-radius: {RADIUS_MD}px;
        selection-background-color: {BLOCK_HOVER};
    }}
    QTableWidget::item {{
        padding: 8px;
        border-bottom: 1px solid {HAIRLINE};
    }}
    QTableWidget::item:selected {{
        background-color: {BLOCK_HOVER};
    }}
    QHeaderView::section {{
        background-color: {BLOCK_COLOR};
        color: {TEXT_COLOR};
        padding: 8px;
        border: 1px solid {HAIRLINE};
        font-weight: 600;
    }}
"""


class _Worker(QThread):
    """Runs one Qt-free updater call off the GUI thread."""

    done = pyqtSignal(dict)

    def __init__(self, fn, parent=None):
        super().__init__(parent)
        self._fn = fn

    def run(self) -> None:
        try:
            self.done.emit(self._fn())
        except Exception as e:  # never let a worker kill the dialog
            self.done.emit({"status": "error", "error": str(e)})


class UpdateDialog(ModernDialog):
    """Peer channel: what it offers, who is connected, what this machine seeds."""

    def __init__(self, parent=None):
        super().__init__(parent, title=_("Updates"), maximizable=True)
        # A table plus a log is read at a size; it must not be squeezed to its
        # content hint (that is what made the old dialog a small plain box).
        self._auto_fit = False
        self._min_w, self._min_h = 880, 620
        self.setMinimumSize(self._min_w, self._min_h)
        avail = self._available_geometry()
        if avail is not None:
            self.resize(max(920, int(avail.width() * 0.64)),
                        max(660, int(avail.height() * 0.78)))
        else:
            self.resize(960, 700)

        self._thread = None
        self._result = None
        self._versions = []
        self._last_seq = 0

        self._build()

        # The peer logs to the shared buffer from any thread; polling it here is
        # simpler and safer than marshalling a signal per line.
        self._timer = QTimer(self)
        self._timer.timeout.connect(self._pump)
        self._timer.start(400)
        self._pump()

    # ------------------------------------------------------------------ UI
    def _stat(self, row, caption):
        """One caption + value pair for the stat card."""
        box = QWidget()
        box.setStyleSheet("background: transparent;")
        lay = QVBoxLayout(box)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(2)
        label = QLabel(caption)
        label.setStyleSheet(
            f"color: {TEXT_MUTED}; font-size: 10px; font-weight: 600; "
            "letter-spacing: 1px;")
        value = QLabel("-")
        value.setStyleSheet(
            f"color: {TEXT_COLOR}; font-size: 15px; font-weight: 600;")
        lay.addWidget(label)
        lay.addWidget(value)
        row.addWidget(box)
        return value

    def _build(self):
        caption = QLabel(_(
            "Every running install is a peer: this machine seeds the releases "
            "it holds and can pull any release the channel offers."))
        caption.setWordWrap(True)
        caption.setStyleSheet(f"color: {TEXT_MUTED};")
        self.content_layout.addWidget(caption)

        card = QFrame()
        card.setStyleSheet(_CARD_QSS)
        stats = QHBoxLayout(card)
        stats.setContentsMargins(16, 12, 16, 12)
        stats.setSpacing(24)
        self._running = self._stat(stats, _("RUNNING"))
        self._role = self._stat(stats, _("ROLE"))
        self._connected = self._stat(stats, _("CONNECTED"))
        self._holding = self._stat(stats, _("SEEDING HERE"))
        stats.addStretch(1)
        self.content_layout.addWidget(card)

        self._status = QLabel("")
        self._status.setWordWrap(True)
        self._status.setStyleSheet(f"color: {TEXT_COLOR};")
        self.content_layout.addWidget(self._status)

        body = QSplitter(Qt.Vertical)
        body.setChildrenCollapsible(False)

        self._table = QTableWidget(0, 5)
        self._table.setHorizontalHeaderLabels([
            _("Version"), _("Published"), _("Notes"), _("Build"), _("Held here")])
        self._table.setStyleSheet(_TABLE_QSS)
        self._table.setWordWrap(False)
        self._table.setMinimumHeight(150)
        self._table.verticalHeader().setVisible(False)
        self._table.verticalHeader().setDefaultSectionSize(38)
        # The theme fills rows from the plane colour; alternation would fight it.
        self._table.setAlternatingRowColors(False)
        self._table.setShowGrid(False)
        self._table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self._table.setSelectionMode(QAbstractItemView.SingleSelection)
        self._table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self._table.itemDoubleClicked.connect(lambda *_: self._on_install())
        header = self._table.horizontalHeader()
        header.setMinimumSectionSize(60)
        header.setSectionResizeMode(0, QHeaderView.ResizeToContents)
        header.setSectionResizeMode(1, QHeaderView.ResizeToContents)
        header.setSectionResizeMode(2, QHeaderView.Stretch)
        header.setSectionResizeMode(3, QHeaderView.ResizeToContents)
        header.setSectionResizeMode(4, QHeaderView.ResizeToContents)
        body.addWidget(self._table)

        self._log = QPlainTextEdit()
        self._log.setReadOnly(True)
        self._log.setMaximumBlockCount(2000)
        # Text is aligned in columns, so this is the one place a mono face is
        # right; the base dialog theme paints the well behind it.
        self._log.setStyleSheet(
            "QPlainTextEdit { font-family: Consolas, 'Cascadia Mono', monospace;"
            " font-size: 11px; }")
        self._log.setMinimumHeight(120)
        body.addWidget(self._log)
        body.setStretchFactor(0, 3)
        body.setStretchFactor(1, 2)
        body.setSizes([320, 200])
        self.content_layout.addWidget(body, 1)
        # The dialog must never depend on a window wider than the screen: the
        # content holder shrinks to the viewport instead of forcing a scrollbar.
        self.content_widget.setMinimumWidth(0)
        body.setMinimumWidth(0)

        frame = QFrame()
        frame.setStyleSheet(_CARD_QSS)
        row = QHBoxLayout(frame)
        row.setContentsMargins(10, 8, 10, 8)
        row.setSpacing(10)

        self._check_btn = QPushButton(_("Check for updates"))
        self._check_btn.setIcon(tabler_qicon("REFRESH", 16))
        self._check_btn.setProperty("class", "primary")
        self._check_btn.clicked.connect(self._on_check)
        row.addWidget(self._check_btn)

        self._versions_btn = QPushButton(_("List releases"))
        self._versions_btn.setIcon(tabler_qicon("LIST", 16))
        self._versions_btn.clicked.connect(self._on_versions)
        row.addWidget(self._versions_btn)

        row.addStretch(1)

        self._install_btn = QPushButton(_("Download and install"))
        self._install_btn.setIcon(tabler_qicon("DOWNLOAD", 16))
        self._install_btn.clicked.connect(self._on_install)
        row.addWidget(self._install_btn)

        close_btn = QPushButton(_("Close"))
        close_btn.setIcon(tabler_qicon("X", 16))
        close_btn.clicked.connect(self.accept)
        row.addWidget(close_btn)

        self.content_layout.addWidget(frame)

    # -- live view ----------------------------------------------------------
    def _pump(self) -> None:
        try:
            lines = recent_events(300)
            fresh = [line for line in lines if int(line.get("seq") or 0) > self._last_seq]
            for line in fresh:
                self._last_seq = max(self._last_seq, int(line.get("seq") or 0))
                stamp = time.strftime("%H:%M:%S", time.localtime(line.get("at") or 0))
                level = (line.get("level") or "info").lower()
                self._append_log(
                    f"{stamp} {level[:3].upper()} {line.get('text') or ''}", level)
            if fresh:
                bar = self._log.verticalScrollBar()
                bar.setValue(bar.maximum())

            state = peer_state()
            self._running.setText(APP_VERSION)

            if state.get("alive") is False:
                role, color = _("not running"), DANGER_COLOR
            elif state.get("joined") is False:
                role, color = _("off the channel"), DANGER_COLOR
            elif state.get("writable"):
                role, color = _("publisher"), TEXT_COLOR
            else:
                role, color = _("reader"), TEXT_COLOR
            if role != getattr(self, "_role_text", ""):
                # Repainting the label's stylesheet each tick would reset it
                # four times a second for no reason.
                self._role_text = role
                self._role.setText(role)
                self._role.setStyleSheet(
                    f"color: {color}; font-size: 15px; font-weight: 600;")

            # A bare count is not information: the short key of each live peer
            # is what tells you whether the other machine is really there, and
            # what it said it holds is what makes the count worth reading.
            ids = state.get("peer_ids") or []
            remotes = state.get("remotes") or []
            connected = int(state.get("peers") or 0)
            self._connected.setText(str(connected))
            held_lines = []
            for entry in remotes:
                key = str(entry.get("key") or "?")
                versions = ", ".join(entry.get("versions") or []) or _("nothing")
                held_lines.append(f"{key}: {versions}")
            self._connected.setToolTip(
                _("Live connections: %s") % (", ".join(ids) if ids else _("none"))
                + "\n" + _("%d address(es) announced by the DHT") % int(state.get("known") or 0)
                + (("\n" + _("What they hold: ") + "; ".join(held_lines))
                   if held_lines else ""))

            holding = [v.get("version", "?") for v in state.get("seeding") or []]
            # Two names fit the card; the tooltip carries the rest, so a machine
            # seeding many releases cannot widen the whole dialog.
            shown = ", ".join(holding[:2])
            if len(holding) > 2:
                shown += _(" +%d") % (len(holding) - 2)
            self._holding.setText(shown or _("nothing yet"))
            self._holding.setToolTip(
                _("Releases this machine can hand to others: %s")
                % (", ".join(holding) if holding else _("none")))
        except Exception:
            pass

    def _append_log(self, text, level="info"):
        """One coloured line; QPlainTextEdit needs a format per insert."""
        fmt = QTextCharFormat()
        fmt.setForeground(QColor(_LEVEL_COLORS.get(level, INFO_COLOR)))
        cursor = self._log.textCursor()
        cursor.movePosition(QTextCursor.End)
        cursor.insertText(text + "\n", fmt)

    def _set_status(self, text, error=False):
        self._status.setText(text)
        self._status.setStyleSheet(
            f"color: {DANGER_COLOR if error else TEXT_COLOR};")

    def _busy(self, busy: bool) -> None:
        for btn in (self._check_btn, self._versions_btn, self._install_btn):
            btn.setEnabled(not busy)

    def _start(self, fn, on_done) -> None:
        if self._thread is not None and self._thread.isRunning():
            return
        self._busy(True)
        self._thread = _Worker(fn, self)
        self._thread.done.connect(on_done)
        self._thread.start()

    # -- actions ------------------------------------------------------------
    def _on_check(self) -> None:
        self._status.setText(_("Checking the peer channel..."))
        self._start(lambda: check_for_update(APP_VERSION), self._on_check_done)

    @_guarded
    def _on_check_done(self, result: dict) -> None:
        self._result = result
        self._busy(False)
        status = result.get("status")
        if status == "current":
            self._status.setText(
                _("You're up to date ({version}) - {peers} peer(s) connected.").format(
                    version=result.get("version") or APP_VERSION,
                    peers=result.get("peers", 0)))
        elif status == "available":
            self._status.setText(
                _("Arrow {version} downloaded and ready to install "
                  "({peers} peer(s) connected).").format(
                      version=result.get("version") or "?",
                      peers=result.get("peers", 0)))
        else:
            self._set_status(
                _("Update check failed: {error}").format(
                    error=result.get("error") or _("unknown error")), error=True)
        # The worker is still finishing on its own thread; queue the listing so
        # _start() does not see it as running and skip it.
        QTimer.singleShot(0, self._on_versions)

    @_guarded
    def _on_versions(self) -> None:
        self._start(list_versions, self._on_versions_done)

    @_guarded
    def _on_versions_done(self, result: dict) -> None:
        self._busy(False)
        if result.get("status") != "ok":
            self._set_status(
                _("Could not list the channel: {error}").format(
                    error=result.get("error") or "?"), error=True)
            return
        self._versions = result.get("versions") or []
        self._fill_table()
        if not self._versions:
            self._status.setText(_("The channel advertises no releases yet."))

    @_guarded
    def _fill_table(self) -> None:
        self._table.setRowCount(0)
        for info in self._versions:
            version = info.get("version") or "?"
            published = info.get("publishedAt") or 0
            # Date only: the minute a release went out is not worth a column
            # wide enough to push the rest of the row off the window.
            try:
                when = (time.strftime("%Y-%m-%d", time.localtime(published / 1000))
                        if published else "-")
            except (ValueError, OSError, OverflowError):
                when = "-"
            # A release is a file LIST now, so the row says its size and how
            # many files it carries instead of naming one installer.
            count = int(info.get("files") or 0)
            megabytes = int((info.get("bytes") or 0) / 1048576)
            build = (f"{megabytes} MB, {count} files" if megabytes else
                     (f"{count} files" if count else "-"))
            # `"".splitlines()` is empty, and `[0]` on it raised IndexError -
            # inside a slot, which aborts the whole app in PyQt5. A release
            # published without notes is normal.
            note_lines = (info.get("notes") or "").strip().splitlines()
            notes = note_lines[0] if note_lines else "-"
            seeded = bool(info.get("seeded"))
            running = bool(info.get("running"))
            held_by = [str(k) for k in (info.get("held_by") or [])]
            if running and seeded:
                availability = _("running")
            elif seeded:
                availability = _("yes")
            elif held_by:
                availability = _("from %s") % ", ".join(held_by[:2])
            else:
                availability = _("no")

            row = self._table.rowCount()
            self._table.insertRow(row)
            cells = [
                version if version != APP_VERSION else f"{version} ({_('running')})",
                when,
                notes[:120],
                build,
                availability,
            ]
            for column, text in enumerate(cells):
                item = QTableWidgetItem(text)
                if column == 2:
                    item.setToolTip(notes)
                elif column == 3:
                    item.setToolTip(_("{count} file(s) in this release").format(count=count))
                elif column == 4:
                    # What this machine can hand out is the point of the table:
                    # colour it, do not leave it as another grey word. Either
                    # way, the tooltip names the peers that hold it.
                    item.setToolTip(
                        _("Held by peers: %s")
                        % (", ".join(held_by) if held_by else _("nobody connected")))
                    item.setForeground(
                        QColor(ACCENT_COLOR) if seeded
                        else QColor(TEXT_COLOR if held_by else TEXT_MUTED))
                if version == APP_VERSION:
                    font = item.font()
                    font.setBold(True)
                    item.setFont(font)
                self._table.setItem(row, column, item)

    @_guarded
    def _on_install(self) -> None:
        row = self._table.currentRow()
        if row < 0:
            self._status.setText(_("Select a release in the list first."))
            return
        item = self._table.item(row, 0)
        version = (item.text(0) if item is not None else "").split(" ")[0]
        if version in ("", APP_VERSION):
            self._status.setText(_("That is the version already running."))
            return
        self._status.setText(_("Downloading {version} from the peers...").format(
            version=version))
        self._start(lambda: download_version(version), self._on_download_done)

    @_guarded
    def _on_download_done(self, result: dict) -> None:
        self._busy(False)
        if result.get("status") != "downloaded":
            self._set_status(_("Download failed: {error}").format(
                error=result.get("error") or "?"), error=True)
            return
        self._status.setText(_("Arrow {version} is ready to install.").format(
            version=result.get("version")))
        install_release(result)
        self.accept()

    def closeEvent(self, event) -> None:
        try:
            self._timer.stop()
        except Exception:  # noqa: BLE001 - closing must never fail
            pass
        super().closeEvent(event)
