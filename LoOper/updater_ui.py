"""GUI glue for the peer auto-updater.

The check itself is Qt-free (see updater.py).  This module owns the two halves
that touch the GUI:

  * ``start_background_check()`` - run the check on a worker thread.  Called
    from ``LoOper/main.py`` before the QApplication exists (the worker needs no
    Qt), so the check starts as early as possible.
  * ``start_update_poller(parent)`` - install a QTimer on the GUI thread that
    surfaces the worker's result once the QApplication exists.  Called from
    ``NGUI/app.py`` right after the QApplication is created, because a Qt
    signal/timer must live in the GUI thread with a running event loop.
"""

import logging
import os
import subprocess
import sys
import tempfile
import threading

try:  # LoOper/ on sys.path: the app and the test suite both run that way
    from updater import (check_for_update, log_line, prune_downloads,
                         start_supervisor)
except ImportError:  # imported as LoOper.updater_ui
    from LoOper.updater import (check_for_update, log_line, prune_downloads,
                                start_supervisor)

logger = logging.getLogger("looper.updater_ui")

_RESULT = None
_RESULT_LOCK = threading.Lock()
# Bumped per result so the poller can tell a NEW answer from the one it already
# handled - the launch check and every recheck land in the same slot.
_RESULT_SEQ = 0
# Keep the poller timer alive; a bare local would be garbage-collected and stop.
_POLLERS = []

# A single launch check is not enough: it often fires before any peer is awake,
# and that gap used to leave the machine "broken" for the whole session (one
# check, one answer, nothing after it).  A failed check is retried on backoff;
# once the build is current, a slow poll keeps it that way.
RECHECK_ERRORS_S = (120, 300, 900, 1800)
RECHECK_CURRENT_S = 6 * 3600


def _worker() -> None:
    global _RESULT, _RESULT_SEQ
    try:
        result = check_for_update()
    except Exception as e:
        result = {"status": "error", "error": str(e)}
    with _RESULT_LOCK:
        _RESULT = result
        _RESULT_SEQ += 1


def start_background_check() -> None:
    """Kick off the peer check on a daemon thread (no Qt required)."""
    # A launch is the one moment an installed release is provably spent: the
    # update ran, the app restarted, and the files staged under
    # release-download/ are only taking disk. Retrying on the next launch is
    # what makes an install that cannot delete them (a file still locked) heal
    # instead of leaking a release per update.
    try:
        prune_downloads()
    except Exception as e:
        logger.warning("Updater: could not clear staged releases: %s", e)
    # Every running install is a peer.  The supervisor keeps one peer alive for
    # the whole session whether or not a check runs or succeeds, so opening the
    # dialog is never what makes this machine share its release.
    try:
        start_supervisor()
    except Exception as e:
        logger.error("Updater: peer supervisor did not start: %s", e)
    if not getattr(sys, "frozen", False) and os.environ.get("ARROW_UPDATER_DEV") != "1":
        logger.info(
            "Updater: dev mode - peer check skipped (set ARROW_UPDATER_DEV=1 to force)"
        )
        return
    threading.Thread(target=_worker, daemon=True).start()


def start_update_poller(parent) -> None:
    """GUI-thread timer: surface each worker result and schedule the next check.

    The timer never stops.  A result is handled once, then the next check is
    queued: fast backoff while the funnel is failing, a slow poll when the
    running build is the current one (which also keeps this machine seeding).
    """
    from PyQt5.QtCore import QTimer

    timer = QTimer(parent)
    seen = [0]
    misses = [0]

    def requeue() -> None:
        threading.Thread(target=_worker, daemon=True).start()

    def schedule(delay_s, why) -> None:
        log_line("info", f"next check in {max(1, int(delay_s // 60))} min ({why})")
        QTimer.singleShot(int(delay_s * 1000), requeue)

    def poll() -> None:
        with _RESULT_LOCK:
            seq, result = _RESULT_SEQ, _RESULT
        if result is None or seq == seen[0]:
            return
        seen[0] = seq
        _handle_result(result)
        if result.get("status") == "error":
            delay = RECHECK_ERRORS_S[min(misses[0], len(RECHECK_ERRORS_S) - 1)]
            misses[0] += 1
            schedule(delay, result.get("error") or "check failed")
        else:
            misses[0] = 0
            schedule(RECHECK_CURRENT_S, "periodic")

    timer.timeout.connect(poll)
    timer.start(500)
    _POLLERS.append(timer)


# An update is the release's files written over this one: the staging folder
# holds exactly the files that differ, each already checked against the signed
# sha256. Nothing runs, nothing needs elevation - the MSI exists only for a
# first install.
SWAP_SCRIPT = r'''@echo off
setlocal
:wait
tasklist /FI "IMAGENAME eq {exe}" /NH | find /I "{exe}" >nul && (timeout /t 2 /nobreak >nul & goto wait)
tasklist /FI "IMAGENAME eq {updater}" /NH | find /I "{updater}" >nul && (timeout /t 2 /nobreak >nul & goto wait)
if exist "{src}\_removed.txt" for /f "usebackq delims=" %%L in ("{src}\_removed.txt") do del /f /q "{dest}\%%L" 2>nul
robocopy "{src}" "{dest}" /E /R:2 /W:1 /NFL /NDL /NJH /NJS /NP /XF _removed.txt >nul
if errorlevel 8 echo %date% %time% copy failed >> "{dest}\\update-failed.txt"
start "" "{dest}\\{exe}"
'''


def _payload_dir() -> str:
    """The install directory an update replaces (frozen app only)."""
    if getattr(sys, "frozen", False):
        return os.path.dirname(os.path.abspath(sys.executable))
    return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _apply_payload(src) -> bool:
    """Write the staged files over this install and restart it.

    The running exe and the updater daemon (our child, same directory) both
    lock their own files, so the copy cannot happen from here: a detached cmd
    waits for both to exit, copies with the Windows-builtin robocopy, and starts
    the app again. A failure lands in update-failed.txt beside the app.
    """
    exe = os.path.basename(sys.executable) if getattr(sys, "frozen", False) else "arrow.exe"
    dest = _payload_dir()
    script = os.path.join(tempfile.gettempdir(), "arrow-update-%d.cmd" % os.getpid())
    try:
        with open(script, "w", encoding="ascii", newline="\r\n") as fh:
            fh.write(SWAP_SCRIPT.format(
                exe=exe, updater="ArrowUpdater.exe", src=src, dest=dest))
        # DETACHED_PROCESS | CREATE_NO_WINDOW: it must outlive this process.
        subprocess.Popen(["cmd", "/c", script],
                         creationflags=0x00000008 | 0x08000000, close_fds=True)
    except Exception as e:
        logger.error("Updater: could not start the file swap: %s", e)
        return False
    return True


def install_release(result) -> None:
    """Prompt to install an already-downloaded release, then swap its files.

    Shared by the background launch check and the manual Check-for-updates
    dialog, so both follow the same confirm -> copy-over -> restart path.
    Must run on the GUI thread (it opens a modal QMessageBox).
    """
    from PyQt5.QtWidgets import QApplication, QMessageBox

    version = result.get("version") or "?"
    files = result.get("files") or []
    staged = result.get("dir") or ""
    moved = [f for f in files if f.get("staged")]
    # What the release dropped: robocopy copies a tree and never removes, so the
    # peer wrote the names this update deletes beside the files it staged.
    removed = result.get("removed") or []
    logger.info(
        "Updater: release %s available (%d of %d files to write, %d to delete) at %s",
        version, len(moved), len(files), len(removed), staged,
    )
    if not staged or not os.path.isdir(staged) or not (moved or removed):
        logger.error("Updater: release %s staged no files to write", version)
        QMessageBox.warning(
            None, "Update",
            f"Arrow {version} was downloaded but nothing is ready to write.\n\n"
            "Try the update again in a moment.",
        )
        return
    box = QMessageBox()
    box.setWindowTitle("Update available")
    box.setText(f"Arrow {version} is ready to install.")
    box.setInformativeText(
        f"{len(moved)} file(s) will be replaced"
        + (f" and {len(removed)} removed" if removed else "")
        + ". Install now? Arrow will close, "
        "write the new build over its own files and start again."
    )
    box.setStandardButtons(QMessageBox.Yes | QMessageBox.No)
    box.setDefaultButton(QMessageBox.Yes)
    if box.exec_() != QMessageBox.Yes:
        logger.info("Updater: user declined to install %s", version)
        return
    logger.info("Updater: writing %s from %s", version, staged)
    if not _apply_payload(staged):
        QMessageBox.critical(
            None, "Update",
            f"Could not start replacing Arrow with {version}.\n\n"
            "The downloaded files are still in the staging folder.",
        )
        return
    QApplication.instance().quit()


def _handle_result(result) -> None:
    status = result.get("status")
    if status == "available":
        install_release(result)
    elif status == "current":
        # The peer keeps serving the release it holds while this session lasts
        # (it exits with the app, nothing of Arrow runs behind a closed window).
        logger.info("Updater: %s is the current release - seeding it.",
                    result.get("version") or "This build")
    else:
        logger.warning("Updater: %s", result.get("error") or "update check failed")
