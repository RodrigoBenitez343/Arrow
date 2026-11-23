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
import threading

try:  # LoOper/ on sys.path: the app and the test suite both run that way
    from updater import (check_for_update, installer_path, log_line, prune_downloads,
                         start_supervisor)
except ImportError:  # imported as LoOper.updater_ui
    from LoOper.updater import (check_for_update, installer_path, log_line,
                                prune_downloads, start_supervisor)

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


def _extract_setup_zip(zip_path, dest_dir):
    """Extract Arrow_setup.zip and return the program that installs it.

    Arrow_setup.exe when the release carries one (the elevated launcher, see
    build_pipeline/arrow_setup_launcher.cs), otherwise the bare arrow.msi.
    """
    import zipfile
    os.makedirs(dest_dir, exist_ok=True)
    try:
        with zipfile.ZipFile(zip_path) as zf:
            zf.extractall(dest_dir)
    except Exception as e:
        logger.error("Updater: failed to extract %s: %s", zip_path, e)
        return ""
    launcher, msi = "", ""
    for root, _, names in os.walk(dest_dir):
        for n in names:
            low = n.lower()
            if low == "arrow_setup.exe":
                launcher = os.path.join(root, n)
            elif low == "arrow.msi":
                msi = os.path.join(root, n)
    return launcher or msi


def _run_installer(installer) -> bool:
    """Start the installer, hands off to Windows, return True when it ran.

    Arrow_setup.exe carries a requireAdministrator manifest, so CreateProcess
    (what subprocess uses) refuses it with error 740 - it has to go through
    ShellExecute with the runas verb, which is also what raises the UAC prompt.
    A bare MSI keeps the old path: msiexec /passive, which prompts by itself
    when the package needs elevation.
    """
    if installer.lower().endswith(".exe"):
        import ctypes
        result = ctypes.windll.shell32.ShellExecuteW(
            None, "runas", installer, "/passive", os.path.dirname(installer), 1
        )
        if result <= 32:
            logger.error(
                "Updater: could not start %s (ShellExecute returned %s)",
                installer, result,
            )
            return False
        return True
    # /passive shows progress and raises the UAC prompt the per-machine
    # MSI needs - the app runs as a standard user, so a fully silent
    # install would just fail.
    flags = 0x08000000 if os.name == "nt" else 0
    subprocess.Popen(["msiexec", "/i", installer, "/passive"], creationflags=flags)
    return True


def install_release(result) -> None:
    """Prompt to install an already-downloaded release, then hand off to msiexec.

    Shared by the background launch check and the manual Check-for-updates
    dialog, so both follow the same extract -> confirm -> msiexec -> quit path.
    Must run on the GUI thread (it opens a modal QMessageBox).
    """
    from PyQt5.QtWidgets import QApplication, QMessageBox

    version = result.get("version") or "?"
    files = result.get("files") or []
    msi = installer_path(files)
    logger.info(
        "Updater: release %s available (%d files) at %s",
        version, len(files), result.get("dir"),
    )
    # The desktop installer ships as Arrow_setup.zip: unpack it so the
    # launcher/msiexec can run with its external cabinets beside it.
    if msi and msi.lower().endswith(".zip"):
        msi = _extract_setup_zip(msi, os.path.dirname(msi))
    if not msi or not os.path.isfile(msi):
        logger.error("Updater: downloaded release %s has no installer file", version)
        QMessageBox.warning(
            None, "Update",
            f"Arrow {version} was downloaded but its installer is missing.",
        )
        return
    box = QMessageBox()
    box.setWindowTitle("Update available")
    box.setText(f"Arrow {version} is ready to install.")
    box.setInformativeText(
        "Install now? Arrow will close and Windows will install the update."
    )
    box.setStandardButtons(QMessageBox.Yes | QMessageBox.No)
    box.setDefaultButton(QMessageBox.Yes)
    if box.exec_() != QMessageBox.Yes:
        logger.info("Updater: user declined to install %s", version)
        return
    logger.info("Updater: installing %s from %s", version, msi)
    try:
        started = _run_installer(msi)
    except Exception as e:
        logger.error("Updater: failed to launch installer: %s", e)
        started = False
    if not started:
        QMessageBox.critical(
            None, "Update",
            f"Could not start the Arrow {version} installer.\n\n"
            "Windows needs your approval to install it - run the installer "
            "again and choose Yes when the permission prompt appears.",
        )
        return
    # Hand off to the installer; the app must close so its locked exe can be
    # replaced.  The downloaded cabinets sit beside the MSI, so msiexec
    # resolves them from the same directory.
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
