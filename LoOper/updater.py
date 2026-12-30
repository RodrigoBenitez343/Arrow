"""Peer auto-update driver.

Spawns the release peer (bare.exe + release_peer/main.js) as a child process and
speaks its line protocol (one JSON object per line in, one per line out) to
check the channel for a newer build and download it.  Owns path resolution for
the bundled runtime and the machine-local data/download dirs.

Deliberately Qt-free: the GUI bridge (signal -> QMessageBox) lives in
LoOper/main.py, so this module also runs headless for tests and tooling.
"""

import atexit
import collections
import json
import logging
import os
import queue
import re
import shutil
import socket
import subprocess
import sys
import threading
import time

try:  # LoOper/ on sys.path: the app and the test suite both run that way
    from LoOper.version import APP_VERSION
except ImportError:  # imported as a top-level module
    try:
        from version import APP_VERSION
    except ImportError:
        APP_VERSION = "0.0.0"

logger = logging.getLogger("looper.updater")

# The peer's manifest read is bounded at 30 s internally (ENTRY_TIMEOUT_MS in
# lib/peer.js); a check that goes dark means "no peer is serving", so the driver
# gives it a little more room than that.
CHECK_TIMEOUT_S = 45.0
# A versions listing is one directory read plus a small manifest per release.
VERSIONS_TIMEOUT_S = 90.0
# A download is a handful of large files pulled once; the peer bounds each asset
# read at 60 s, so this is a generous outer cap for the whole release.
DOWNLOAD_TIMEOUT_S = 900.0
# Claiming the running version pulls whatever of it this machine lacks - no
# file is written outside the staging folder.
CLAIM_TIMEOUT_S = 2400.0
QUIT_TIMEOUT_S = 15.0

_CREATE_NO_WINDOW = 0x08000000 if os.name == "nt" else 0


# --- live event log ---------------------------------------------------------
# The peer is a child process whose every decision is one JSON line.  Those
# lines ARE the update funnel: who is connected, what the channel offers, which
# version this machine can seed.  They are kept in-process so the update dialog
# can show them while a check runs instead of showing a bare button.
EVENTS = collections.deque(maxlen=500)
_EVENT_LOCK = threading.RLock()
_SUBSCRIBERS = []
_SEQ = 0


def log_line(level, text):
    """Append one funnel line and hand it to every live subscriber."""
    global _SEQ
    with _EVENT_LOCK:
        _SEQ += 1
        line = {"seq": _SEQ, "at": time.time(), "level": str(level or "info"),
                "text": str(text)}
        EVENTS.append(line)
        subscribers = list(_SUBSCRIBERS)
    for fn in subscribers:
        try:
            fn(line)
        except Exception:
            pass


def recent_events(limit=300):
    """The newest funnel lines, oldest first."""
    with _EVENT_LOCK:
        return list(EVENTS)[-int(limit):]


def subscribe(fn):
    """Register a callback for new lines; returns the unsubscribe callable."""
    with _EVENT_LOCK:
        _SUBSCRIBERS.append(fn)

    def unsubscribe():
        with _EVENT_LOCK:
            try:
                _SUBSCRIBERS.remove(fn)
            except ValueError:
                pass

    return unsubscribe


def _apply_event(state, event) -> None:
    """Record one async line (log/heartbeat/progress) on a live peer handle.

    Both handles - the child process and the daemon client - carry the same
    fields, so the UI reads `peer.peers` without caring which one answered.
    """
    kind = event.get("event")
    if kind == "log":
        log_line(event.get("level") or "info", event.get("message") or "")
    elif kind == "ready":
        state.ready = {key: event.get(key) for key in
                       ("driveKey", "publisher", "signer", "mode", "writable")}
        state.writable = bool(event.get("writable"))
        state.joined = bool(event.get("joined", True))
        log_line("info", f"peer ready as {event.get('mode')} "
                          f"(drive {str(event.get('driveKey'))[:12]}..., "
                          f"signer {str(event.get('signer'))[:8]}...)")
    elif kind == "heartbeat":
        state.last_heartbeat = time.time()
        state.peers = int(event.get("peers") or 0)
        state.known = int(event.get("known") or 0)
        state.peer_ids = event.get("peerIds") or []
        state.remotes = event.get("remotes") or []
        state.seeding = event.get("seeding") or []
        state.writable = bool(event.get("writable", state.writable))
        if "joined" in event:
            state.joined = bool(event.get("joined"))
        if event.get("pool"):
            # Compute pool: who is in the room and what each one announced.
            state.pool = event.get("pool")
    elif kind == "progress":
        name = str(event.get("name") or "file")
        total = int(event.get("total") or 0)
        received = int(event.get("received") or 0)
        pct = 100 if not total else int(received * 100 / total)
        if pct // 10 != state._progress.get(name):
            state._progress[name] = pct // 10
            log_line("info", f"transfer {name}: {pct}%")


def _data_root() -> str:
    base = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
    return os.path.join(base, "Arrow")


def peer_root() -> str:
    """Where the corestore lives.  Downloaded blocks stay here, so this machine
    seeds the release to the next machine even after the app restarts."""
    return os.path.join(_data_root(), "release-peer")


def download_root() -> str:
    """Staging dir for a downloaded release (the app archive an update unpacks)."""
    return os.path.join(_data_root(), "release-download")


def install_root() -> str:
    """The app tree this build runs: what an update replaces and what the peer
    serves from. Frozen: the folder arrow.exe sits in. Source: the repo root."""
    if getattr(sys, "frozen", False):
        return os.path.dirname(os.path.abspath(sys.executable))
    return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


_VERSION_RE = re.compile(r"^\d+(\.\d+)*$")


def _version_key(text) -> tuple:
    """Comparable tuple for a version directory name; () when it is not one."""
    text = str(text or "").split("-")[0].split("+")[0].strip()
    if not _VERSION_RE.match(text):
        return ()
    nums = [int(piece) for piece in text.split(".")][:4]
    return tuple(nums + [0] * (4 - len(nums)))


def _tree_bytes(path) -> int:
    total = 0
    for base, _dirs, files in os.walk(path):
        for name in files:
            try:
                total += os.path.getsize(os.path.join(base, name))
            except OSError:
                pass
    return total


# An install quits the app and unpacks the archive over it, so the app can come
# back while Windows is still copying from this very directory. A staged release
# whose files were written this recently is left alone until the next launch.
INSTALL_GRACE_S = 600.0


def _tree_age_s(path) -> float:
    """Seconds since anything in the tree was written (inf when unreadable)."""
    newest = 0.0
    for base, _dirs, files in os.walk(path):
        for name in files:
            try:
                newest = max(newest, os.path.getmtime(os.path.join(base, name)))
            except OSError:
                pass
    if not newest:
        return float("inf")
    return max(0.0, time.time() - newest)


def prune_downloads(keep=None) -> dict:
    """Delete staged releases nothing will install any more.

    Every update stages the files that differ under ``download_root()/<version>``
    and nothing ever removed the previous copy. A machine that updated five times
    held five staged trees; the newest was written out and the older ones stayed
    until the disk filled.

    ``keep=<version>`` is the release that was just downloaded: everything else
    goes. With no ``keep`` - the call made at launch - what stays is whatever is
    NEWER than the build running here (a release staged for the next install);
    everything up to and including the running version has already been spent.

    Returns ``{removed: [...], freed: <bytes>}``. Never raises: this is
    housekeeping and must not stop an update.
    """
    root = download_root()
    removed, freed = [], 0
    try:
        names = [n for n in os.listdir(root) if os.path.isdir(os.path.join(root, n))]
    except OSError:
        return {"removed": [], "freed": 0}
    protected = str(keep or "")
    running = _version_key(APP_VERSION)
    for name in names:
        version = _version_key(name)
        if not version:
            continue  # not a release directory: leave it alone
        if protected:
            if name == protected:
                continue
        else:
            if version > running:
                continue  # staged for an install this build does not have yet
            if version == running and _tree_age_s(os.path.join(root, name)) < INSTALL_GRACE_S:
                # The install that put this build here may still be reading it.
                continue
        path = os.path.join(root, name)
        size = _tree_bytes(path)
        try:
            shutil.rmtree(path)
        except OSError as e:
            logger.warning("could not remove staged release %s: %s", path, e)
            continue
        removed.append(name)
        freed += size
    if removed:
        log_line("info", f"release-download: removed {', '.join(removed)} - "
                         f"{freed / (1 << 20):.0f} MB freed")
    return {"removed": removed, "freed": freed}


# The release peer keeps the newest release plus the build it runs and nothing
# older (ReleasePeer.prune in release_peer/lib/peer.js), so one install is about
# one release's bytes.  A reader store that is still bigger than this holds
# blocks nothing points at - an aborted publish, a release whose blocks could
# not be handed back by the rocksdb store - and no API of the corestore can
# reclaim those, so the store is rebuilt instead.  Rebuilding a READER costs one
# claim of the running build; it is never done for the channel's own store,
# which owns the drive key.
STORE_LIMIT_GB = 4.0


def release_store_bytes(root=None) -> int:
    """Bytes the release peer's corestore occupies on disk."""
    store = os.path.join(root or peer_root(), "store")
    total = 0
    for base, _dirs, files in os.walk(store):
        for name in files:
            try:
                total += os.path.getsize(os.path.join(base, name))
            except OSError:
                pass
    return total


def reclaim_peer_store(limit_gb=STORE_LIMIT_GB, root=None) -> dict:
    """Rebuild the release store when it outgrew its retention.

    Called before a peer is spawned, so it never races a process that holds the
    corestore (a second one would die on the fd lock anyway).  Returns
    ``{status: 'kept'|'rebuilt', bytes, freed}``; never raises.
    """
    root = root or peer_root()
    used = release_store_bytes(root)
    limit = int(limit_gb * (1 << 30))
    if used <= limit:
        return {"status": "kept", "bytes": used, "freed": 0}
    if _seeder_if_alive() is not None:
        # A live peer owns the directory right now.
        return {"status": "kept", "bytes": used, "freed": 0}
    for name in ("store", "seeded.json"):
        path = os.path.join(root, name)
        try:
            if os.path.isdir(path):
                shutil.rmtree(path)
            elif os.path.isfile(path):
                os.remove(path)
        except OSError as e:
            logger.warning("could not rebuild %s: %s", path, e)
            return {"status": "kept", "bytes": used, "freed": 0}
    log_line("warn", f"peer: release store was {used / (1 << 30):.1f} GB "
                     f"(limit {limit_gb:.0f} GB) - rebuilt, the running build "
                     "is claimed again")
    return {"status": "rebuilt", "bytes": used, "freed": used}


def _peer_dir() -> str:
    """Directory holding main.js + lib/ + node_modules + arrow-channel.json."""
    candidates = []
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        candidates.append(os.path.join(meipass, "release_peer"))
    if getattr(sys, "frozen", False):
        candidates.append(
            os.path.join(os.path.dirname(sys.executable), "_internal", "release_peer")
        )
    # Source tree: this module lives at LoOper/updater.py.
    candidates.append(
        os.path.join(os.path.dirname(os.path.abspath(__file__)), "release_peer")
    )
    for cand in candidates:
        if cand and os.path.isdir(cand):
            return cand
    return candidates[-1]


def bare_exe() -> str:
    """The JS runtime.  Bundled bare.exe first, a system node as dev fallback."""
    override = (os.environ.get("ARROW_RELEASE_BARE") or "").strip()
    if override and os.path.exists(override):
        return override
    cand = os.path.join(
        _peer_dir(), "node_modules", "bare-runtime-win32-x64", "bin", "bare.exe"
    )
    if os.path.exists(cand):
        return cand
    return "node"


def channel_file() -> str:
    override = (os.environ.get("ARROW_RELEASE_CHANNEL") or "").strip()
    if override and os.path.exists(override):
        return override
    bundled = os.path.join(_peer_dir(), "arrow-channel.json")
    if os.path.exists(bundled):
        return bundled
    # Source tree: the descriptor lives at the repo root (the build bakes it into
    # the bundle), so a dev run reads it there instead of having no channel.
    peer_dir = _peer_dir()
    return os.path.normpath(
        os.path.join(os.path.dirname(os.path.dirname(peer_dir)), "arrow-channel.json")
    )


def main_js() -> str:
    return os.path.join(_peer_dir(), "main.js")


# --- the background updater --------------------------------------------------
# ONE process owns the corestore, and it is not this one.  The app is a CLIENT of
# the standalone ArrowUpdater.exe, which holds the peer, the control channel and
# the seeding while a session lasts.
#
# Its lifetime IS the app's: the updater exits when its last client goes away
# (see the idle-exit watchdog in release_peer/main.js), and this module also
# asks it to quit on the way out.  Nothing about Arrow keeps running once the
# app is closed - an update replaces files, and a process left holding them is
# what stops an MSI from doing that.
#
# The vocabulary is the same one the child process speaks, so the dialog, the
# supervisor and the build CLI never learn which of the two answered.
CONTROL_HOST = "127.0.0.1"
CONTROL_TIMEOUT_S = 30.0
# Model bytes are gigabytes over the DHT: a pull is a user-watched transfer
# that can run for hours, never a 30-second control round trip.
MODELS_FETCH_TIMEOUT_S = 7200.0
# Publishing hashes a multi-GB GGUF in place before the record is signed.
MODELS_PUBLISH_TIMEOUT_S = 300.0
DAEMON_START_S = 25.0
# CREATE_NO_WINDOW: a child of the app, with no console to flash.  NOT detached -
# a detached process outlives the app, and then nobody owns it.
_DAEMON_FLAGS = 0x08000000 if os.name == "nt" else 0


def control_file() -> str:
    """Where the running updater publishes its port and its token."""
    return os.path.join(peer_root(), "control.json")


def daemon_log() -> str:
    """The updater's own log: the only place a headless failure explains itself."""
    return os.path.join(peer_root(), "updater.log")


def stale_marker(root=None) -> str:
    """Left by the peer when its store can never answer again (main.js STALE_FILE)."""
    return os.path.join(root or peer_root(), "stale-replica.json")


def rebuild_stale_replica(root=None) -> bool:
    """Replace a store the peer itself reported as unusable.

    The peer cannot delete a directory it holds open, so it writes the reason
    and exits; the replacement happens here, before anything opens the store
    again. The store and the versions it claimed are worthless together, which
    is exactly what reclaim_peer_store() already does for size. Never raises.
    """
    root = root or peer_root()
    marker = stale_marker(root)
    if not os.path.isfile(marker):
        return False
    if _seeder_if_alive() is not None:
        return False  # somebody owns the directory right now
    reason = "the replica was stale"
    try:
        with open(marker, "r", encoding="utf-8") as fh:
            reason = (json.load(fh) or {}).get("reason") or reason
    except Exception:
        pass
    for path in (os.path.join(root, "store"), os.path.join(root, "seeded.json"),
                 marker, marker + ".tmp"):
        try:
            if os.path.isdir(path):
                shutil.rmtree(path)
            elif os.path.isfile(path):
                os.remove(path)
        except OSError as e:
            logger.warning("could not rebuild %s: %s", path, e)
    log_line("warn", f"peer: rebuilt the release replica - re-syncing from the room ({reason})")
    return True


def updater_exe() -> str:
    """The standalone updater this install carries, or '' when it has none."""
    override = (os.environ.get("ARROW_UPDATER_EXE") or "").strip()
    if override and os.path.isfile(override):
        return override
    candidates = []
    if getattr(sys, "frozen", False):
        here = os.path.dirname(sys.executable)
        candidates += [
            os.path.join(here, "updater", "ArrowUpdater.exe"),
            os.path.join(here, "ArrowUpdater.exe"),
            os.path.join(here, "_internal", "updater", "ArrowUpdater.exe"),
        ]
    # Source tree: this module lives at <repo>/LoOper/updater.py.  The standalone
    # build lands in build/updater (release/ holds only what users download - the
    # installer carries its own copy); a tree built before that change still has
    # release/updater, so accept either.
    repo = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    candidates += [
        os.path.join(repo, "build", "updater", "ArrowUpdater.exe"),
        os.path.join(repo, "release", "updater", "ArrowUpdater.exe"),
    ]
    for cand in candidates:
        if cand and os.path.isfile(cand):
            return cand
    return ""


# Peer process image names: the bare runtime bundled with the tree, the system
# node it falls back to in a dev checkout, and the standalone updater the
# installer ships. Any of them running main.js with our --root owns the
# corestore lock.
_PEER_NAMES = ("bare.exe", "bare", "node.exe", "node", "ArrowUpdater.exe")


def _peer_processes():
    """PIDs of peer processes whose command line names this corestore root.

    Only one process may hold peer_root(): any live peer naming this --root is
    the lock holder, whether it is ours or a leftover. Used to recover from an
    orphaned in-app child (a crashed session) or a daemon whose control channel
    died without releasing the corestore.
    """
    root = os.path.normcase(peer_root())
    found = []
    try:
        import psutil
    except ImportError:  # without it there is no way to find the holder
        return found
    me = os.getpid()
    for proc in psutil.process_iter(["pid", "name", "cmdline"]):
        try:
            info = proc.info
        except Exception:
            continue
        pid = info.get("pid")
        if not pid or pid == me:
            continue
        if str(info.get("name") or "").lower() not in _PEER_NAMES:
            continue
        cmdline = info.get("cmdline") or []
        if not any(root in os.path.normcase(str(arg)) for arg in cmdline):
            continue
        found.append(pid)
    return found


def _reclaim_corestore_lock():
    """Kill any stale peer holding the corestore and drop its descriptor.

    Called only after a fresh daemon died on startup AND no daemon answered on
    the control channel: the lock is then held by a process that is not
    serving, which makes it a leftover. Returns True when something was
    reclaimed, so the caller can retry the spawn once.
    """
    reclaimed = False
    for pid in _peer_processes():
        try:
            if os.name == "nt":
                subprocess.run(
                    ["taskkill", "/T", "/F", "/PID", str(pid)],
                    check=False, capture_output=True,
                    creationflags=_CREATE_NO_WINDOW,
                )
            else:
                os.kill(int(pid), 9)
        except Exception:
            continue
        reclaimed = True
    # A descriptor written by the process we just killed points at a dead port:
    # leave it and attach_daemon keeps trying it, and start_daemon sees a stale
    # startedAt. Drop it so the next spawn writes a fresh one.
    for suffix in ("", ".tmp"):
        path = control_file() + suffix
        try:
            if os.path.isfile(path):
                os.remove(path)
                reclaimed = True
        except OSError:
            pass
    return reclaimed


def daemon_info():
    """The descriptor a running updater wrote, or None.

    Unverified on purpose: a killed daemon leaves control.json behind, so this
    is a hint and only an answer on the control channel is proof.
    """
    try:
        with open(control_file(), "r", encoding="utf-8") as fh:
            info = json.load(fh)
    except Exception:
        return None
    if not isinstance(info, dict) or not info.get("port"):
        return None
    return info


class DaemonGone(RuntimeError):
    """The background updater stopped answering."""


class DaemonClient:
    """A client of the background updater (see release_peer/control.js).

    The connection stays open so every log, heartbeat and progress line the
    daemon broadcasts lands in the funnel log: that is what keeps the update
    dialog live while the app itself is not on the network at all.  It is also
    what the daemon watches to know the app is still here - this socket closing
    is the app going away, and the daemon then exits.
    """

    def __init__(self, info):
        self.info = dict(info or {})
        self.root = self.info.get("root") or peer_root()
        self.port = int(self.info["port"])
        self.token = self.info.get("token")
        self._timeout = DOWNLOAD_TIMEOUT_S
        # No child of ours: this handle is the control socket, not the process.
        self.proc = None
        self.last_error = ""
        self.ready = {"mode": "reader"}
        self.peers = 0
        self.known = 0
        self.peer_ids = []
        self.remotes = []
        self.seeding = []
        self.writable = False
        self.joined = None
        self.started_at = time.time()
        self.last_heartbeat = 0.0
        self._progress = {}
        self._answers = {}
        # The compute pool snapshot the peer broadcasts (see lib/pool.js).
        self.pool = None
        self._ids = 0
        self._lock = threading.Lock()
        self._closed = False
        self._fh = None
        self._sock = socket.create_connection((CONTROL_HOST, self.port), timeout=15.0)
        self._sock.settimeout(None)
        self._fh = self._sock.makefile("rwb")
        threading.Thread(target=self._read_loop, args=(self._fh,),
                         name="arrow-updater-control", daemon=True).start()

    # --- wire ---------------------------------------------------------
    def _read_loop(self, fh) -> None:
        """Split the daemon's lines: events for the UI, answers for waiters."""
        while True:
            try:
                line = fh.readline()
            except Exception:
                break
            if not line:
                break
            line = line.decode("utf-8", "replace").strip()
            if not line:
                continue
            try:
                payload = json.loads(line)
            except Exception:
                log_line("warn", f"updater said something that is not JSON: {line[:200]}")
                continue
            event = payload.get("event")
            if event:
                # `hello` is the handshake, not a funnel line.
                if event != "hello":
                    _apply_event(self, payload)
                continue
            with self._lock:
                slot = self._answers.pop(payload.get("id"), None)
            if slot is not None:
                slot["answer"] = payload
                slot["event"].set()

        self._closed = True
        self.last_error = self.last_error or "the background updater closed the connection"
        with self._lock:
            pending = list(self._answers.values())
            self._answers.clear()
        for slot in pending:
            slot["event"].set()

    def request(self, cmd, timeout=CONTROL_TIMEOUT_S, **payload):
        """One command, one answer. Raises DaemonGone when the socket died."""
        if self._closed or self._fh is None:
            raise DaemonGone(self.last_error or "the background updater is gone")
        with self._lock:
            self._ids += 1
            cmd_id = self._ids
            slot = {"event": threading.Event(), "answer": None}
            self._answers[cmd_id] = slot
            message = {"id": cmd_id, "cmd": cmd, "token": self.token}
            message.update(payload)
            try:
                self._fh.write((json.dumps(message) + "\n").encode("utf-8"))
                self._fh.flush()
            except Exception as e:
                self._answers.pop(cmd_id, None)
                raise DaemonGone(f"the background updater is gone: {e}")
        if not slot["event"].wait(timeout):
            with self._lock:
                self._answers.pop(cmd_id, None)
            raise RuntimeError(f"{cmd} timed out after {int(timeout)}s")
        answer = slot["answer"]
        if answer is None:
            raise DaemonGone(self.last_error or "the background updater went away")
        if not answer.get("ok"):
            raise RuntimeError(answer.get("error") or f"{cmd} failed")
        return answer

    # --- the same surface ReleaseUpdater offers -----------------------
    def check(self, version):
        return self.request("check", CHECK_TIMEOUT_S, version=str(version))

    def versions(self):
        return self.request("versions", VERSIONS_TIMEOUT_S)

    def download(self, info, dir):
        # Always name the version: a daemon is shared, so its "last check" may
        # belong to another client (the dialog, the build CLI, the phone).
        version = str((info or {}).get("version") or "")
        if version:
            return self.request("download", self._timeout, dir=dir, version=version)
        return self.request("download", self._timeout, dir=dir)

    def download_version(self, version, dir):
        return self.request("download", self._timeout, dir=dir, version=str(version))

    def claim(self, version):
        return self.request("claim", CLAIM_TIMEOUT_S, version=str(version))

    def status(self):
        answer = self.request("status", CONTROL_TIMEOUT_S)
        self._absorb(answer)
        return answer

    def set_version(self, version):
        """Tell the daemon which build this install RUNS now (after an update)."""
        return self.request("version", CONTROL_TIMEOUT_S, version=str(version))

    def set_pool(self, enabled, capacity=None):
        """Announce (or stop announcing) this machine's compute capacity."""
        answer = self.request("pool", CONTROL_TIMEOUT_S,
                              enabled=bool(enabled),
                              capacity=capacity or {})
        if answer.get("pool"):
            self.pool = answer["pool"]
        return answer

    # --- the public chain library (see release_peer/lib/library.js) --------
    def chains_list(self):
        return self.request("chains_list", CONTROL_TIMEOUT_S)

    def chains_publish(self, path, name="", description="", tags=None):
        return self.request("chains_publish", CONTROL_TIMEOUT_S,
                            path=str(path), name=str(name or ""),
                            description=str(description or ""),
                            tags=list(tags or []))

    def chains_fetch(self, sha256, size):
        return self.request("chains_fetch", CONTROL_TIMEOUT_S,
                            sha256=str(sha256), size=int(size))

    def chains_delete(self, sha256):
        return self.request("chains_delete", CONTROL_TIMEOUT_S,
                            sha256=str(sha256))

    # --- the decentralized model registry (release_peer/lib/models.js) -----
    def models_list(self):
        return self.request("models_list", CONTROL_TIMEOUT_S)

    def models_publish(self, path, name="", description="", quant="",
                       family=""):
        return self.request("models_publish", MODELS_PUBLISH_TIMEOUT_S,
                            path=str(path), name=str(name or ""),
                            description=str(description or ""),
                            quant=str(quant or ""),
                            family=str(family or ""))

    def models_fetch(self, sha256, size, dest=""):
        return self.request("models_fetch", MODELS_FETCH_TIMEOUT_S,
                            sha256=str(sha256), size=int(size),
                            dest=str(dest or ""))

    def models_delete(self, sha256):
        return self.request("models_delete", CONTROL_TIMEOUT_S,
                            sha256=str(sha256))

    def _absorb(self, answer) -> None:
        """A status answer is the state the UI reads without another round trip."""
        if "peers" in answer:
            self.peers = int(answer.get("peers") or 0)
        self.known = int(answer.get("known") or self.known)
        self.peer_ids = answer.get("peerIds") or self.peer_ids
        self.remotes = answer.get("remotes") or self.remotes
        self.seeding = answer.get("seeding") or self.seeding
        self.writable = bool(answer.get("writable", self.writable))
        if "joined" in answer:
            self.joined = bool(answer.get("joined"))
        if answer.get("pool"):
            self.pool = answer["pool"]
        self.last_heartbeat = time.time()

    # --- lifetime -----------------------------------------------------
    def alive(self) -> bool:
        """The socket is the fact: when the daemon dies, readline returns EOF."""
        return not self._closed and self._fh is not None

    def quit(self) -> None:
        """Stop the daemon (the supervisor's "restart it")."""
        try:
            self.request("quit", 10.0)
        except Exception:
            pass
        self.close()

    def close(self) -> None:
        """Drop this client. The daemon exits on its own once nobody drives it."""
        fh, self._fh = self._fh, None
        sock, self._sock = self._sock, None
        self._closed = True
        for stream in (fh, sock):
            try:
                stream.close()
            except Exception:
                pass


def attach_daemon():
    """The background updater when one answers, else None.

    `status` is the proof: control.json is only a hint, and a daemon that was
    killed leaves it behind.
    """
    info = daemon_info()
    if not info:
        return None
    try:
        client = DaemonClient(info)
        answer = client.status()
    except Exception as e:
        logger.debug("control.json did not answer: %s", e)
        return None
    # This app may have been replaced by an update while the daemon kept
    # running - what the catalog advertises as `running` must be what runs NOW.
    running = str(answer.get("runningVersion") or info.get("version") or "")
    if APP_VERSION and running != str(APP_VERSION):
        try:
            client.set_version(APP_VERSION)
            log_line("info", f"updater: it now serves {APP_VERSION} (was {running})")
        except Exception:
            pass
    return client


def start_daemon(wait=DAEMON_START_S):
    """Start the background updater and wait until it answers.

    The executable is ArrowUpdater.exe when the install ships it; otherwise the
    bundled Bare runtime runs the same main.js (a source checkout). Either way
    this process owns the corestore, not the app - but it is the app's CHILD and
    serves this one session: it exits when the last control client goes away.
    """
    main = main_js()
    if not os.path.isfile(main):
        raise RuntimeError(f"release peer not bundled: {main}")
    exe = updater_exe() or bare_exe()
    channel = channel_file()
    if not os.path.isfile(channel):
        raise RuntimeError(f"no release channel descriptor: {channel}")
    os.makedirs(peer_root(), exist_ok=True)
    rebuild_stale_replica()
    reclaim_peer_store()
    cmd = [exe, main, "--root", peer_root(), "--channel", channel,
           "--version", str(APP_VERSION), "--install", install_root(),
           "--listen", "0",
           "--control", control_file(), "--log", daemon_log()]
    def spawn():
        # The peer resolves its node_modules from main.js's own directory.
        return subprocess.Popen(
            cmd,
            cwd=os.path.dirname(main),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            close_fds=True,
            # No console, but NOT detached: a detached process survives the app and
            # then owns files an update has to replace.
            creationflags=_DAEMON_FLAGS,
        )

    proc = spawn()
    started = time.time()
    retried = False
    while time.time() - started < wait:
        if proc.poll() is not None:
            # A fresh daemon dies this fast on the corestore lock: a stale peer
            # (an in-app child from a crashed session, or a daemon whose control
            # channel died before it exited) still owns peer_root(). Reclaim it
            # and spawn once more instead of leaving the machine updater-less.
            if not retried and _reclaim_corestore_lock():
                retried = True
                log_line("warn", "updater: reclaimed the corestore from a "
                                 "stale peer - starting again")
                proc = spawn()
                started = time.time()
                continue
            raise RuntimeError(f"the updater exited (code {proc.returncode}) - "
                               f"see {daemon_log()}")
        info = daemon_info()
        # A descriptor left by a dead daemon has an old startedAt: only one
        # written in this window describes the process just spawned.
        if info and float(info.get("startedAt") or 0) / 1000.0 >= started - 5:
            try:
                client = DaemonClient(info)
                client.status()
                # Killing it early is the fallback for a session that ends
                # without a clean quit (an abort, a crash in the GUI thread).
                client.proc = proc
                log_line("info", f"updater: background updater started "
                                 f"(pid {info.get('pid')}, port {info.get('port')})")
                return client
            except Exception:
                pass
        time.sleep(0.4)
    try:
        proc.kill()
    except Exception:
        pass
    raise RuntimeError(f"the updater did not answer within {int(wait)} s - "
                       f"see {daemon_log()}")


class ReleaseUpdater:
    """One bare.exe child process and the queue that drains its stdout."""

    # Stopping this peer stops the only thing serving the channel, so it is
    # shut down with the app.
    detached = False

    def __init__(self, root=None, timeout=DOWNLOAD_TIMEOUT_S):
        self.root = root or peer_root()
        self._timeout = timeout
        self.proc = None
        self._q = queue.Queue()
        self._reader = None
        self.last_error = ""
        # Filled from the peer's ready/heartbeat lines: what the dialog shows
        # instead of guessing how the funnel is doing.
        self.ready = {}
        self.peers = 0
        # How many the DHT gossiped about, connected or not, plus the short key
        # of each LIVE peer.  "Peers: 7" on a two-machine network was really
        # this map: announcements the node was still retrying.
        self.known = 0
        self.peer_ids = []
        # What each connected peer says it holds, read off its catalog channel:
        # `[{"key": "a1b2c3d4", "versions": ["1.2.12"], "at": 0}]`.
        self.remotes = []
        self.seeding = []
        self.writable = False
        self.joined = None
        self.started_at = time.time()
        self.last_heartbeat = 0.0
        self._progress = {}
        # Compute pool snapshot (filled by the peer's heartbeat lines).
        self.pool = None

    def start(self) -> "ReleaseUpdater":
        bare = bare_exe()
        channel = channel_file()
        main = main_js()
        if not os.path.isfile(main):
            raise RuntimeError(f"release peer not bundled: {main}")
        if not os.path.isfile(channel):
            raise RuntimeError(
                f"no release channel descriptor: {channel} "
                "(this build cannot check for updates)"
            )
        os.makedirs(self.root, exist_ok=True)
        # A store the peer itself called unusable is replaced before anything
        # opens it - the fd lock allows exactly one peer.
        rebuild_stale_replica(root=self.root)
        # A store that grew before retention existed is rebuilt here, before
        # anything opens it - the fd lock allows exactly one peer.
        reclaim_peer_store(root=self.root)
        # The build this install runs: the peer advertises exactly that version
        # (see ReleasePeer.catalog), instead of every release it ever pulled.
        cmd = [bare, main, "--root", self.root, "--channel", channel,
               "--version", str(APP_VERSION), "--install", install_root()]
        self.proc = subprocess.Popen(
            cmd,
            cwd=os.path.dirname(main),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            bufsize=1,
            creationflags=_CREATE_NO_WINDOW,
        )
        self._reader = threading.Thread(target=self._drain, daemon=True)
        self._reader.start()
        threading.Thread(target=self._drain_stderr, daemon=True).start()
        return self

    def _drain_stderr(self) -> None:
        """A peer that dies or warns writes to stderr; never let that block."""
        try:
            for line in self.proc.stderr:
                line = (line or "").strip()
                if line:
                    log_line("warn", f"peer stderr: {line[:300]}")
        except Exception:
            pass

    def _note_event(self, event) -> None:
        """Record one async peer line (log/heartbeat/progress) for the UI."""
        _apply_event(self, event)

    def _drain(self) -> None:
        """Drain stdout line-by-line into the queue so a quiet peer can never
        block the caller on a raw pipe read.

        Every line is also a funnel event: log/heartbeat/progress are recorded
        for the dialog and any subscriber, and only command answers are queued
        for the caller.
        """
        try:
            for line in self.proc.stdout:
                line = (line or "").strip()
                if not line:
                    continue
                try:
                    event = json.loads(line)
                except Exception:
                    log_line("warn", f"peer said something that is not JSON: {line[:200]}")
                    continue
                # The peer reports a startup failure (corestore lock, bad
                # channel, missing swarm) as an event, not as an answer: keep
                # the text so "peer exited (code 1)" can say WHY.
                if event.get("event") == "error":
                    self.last_error = str(event.get("error") or "")
                    log_line("error", f"peer: {self.last_error}")
                    continue
                self._note_event(event)
                if "event" not in event:
                    self._q.put(event)
        except Exception:
            pass

    def _command(self, cmd_id, cmd, timeout, **payload):
        if self.proc is None:
            raise RuntimeError("peer not started")
        message = {"id": cmd_id, "cmd": cmd}
        message.update(payload)
        try:
            self.proc.stdin.write(json.dumps(message) + "\n")
            self.proc.stdin.flush()
        except Exception as e:
            raise RuntimeError(f"peer stdin closed: {e}")
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                event = self._q.get(timeout=min(1.0, max(0.1, deadline - time.time())))
            except queue.Empty:
                if self.proc.poll() is not None:
                    reason = self.last_error or "no error reported"
                    raise RuntimeError(
                        f"peer exited (code {self.proc.returncode}) during {cmd}: "
                        f"{reason}"
                    )
                continue
            if event.get("id") == cmd_id:
                if not event.get("ok"):
                    raise RuntimeError(event.get("error") or f"{cmd} failed")
                return event
            # Anything else is an async event (ready/progress) - ignore it.
        raise RuntimeError(f"{cmd} timed out after {int(timeout)}s")

    def check(self, version):
        return self._command(1, "check", CHECK_TIMEOUT_S, version=str(version))

    def versions(self):
        return self._command(3, "versions", VERSIONS_TIMEOUT_S)

    def download(self, info, dir):
        return self._command(2, "download", self._timeout, dir=dir)

    def download_version(self, version, dir):
        """Pull one named release, read from that release's own manifest."""
        return self._command(4, "download", self._timeout, dir=dir, version=str(version))

    def claim(self, version):
        """Take the blocks of one release into this store, writing no file."""
        return self._command(6, "claim", CLAIM_TIMEOUT_S, version=str(version))

    def status(self):
        return self._command(5, "status", 30.0)

    def set_pool(self, enabled, capacity=None):
        """Announce (or stop announcing) this machine's compute capacity."""
        answer = self._command(7, "pool", 30.0, enabled=bool(enabled),
                               capacity=capacity or {})
        if answer.get("pool"):
            self.pool = answer["pool"]
        return answer

    # --- the public chain library (see release_peer/lib/library.js) --------
    def chains_list(self):
        return self._command(8, "chains_list", 30.0)

    def chains_publish(self, path, name="", description="", tags=None):
        return self._command(9, "chains_publish", 60.0, path=str(path),
                             name=str(name or ""),
                             description=str(description or ""),
                             tags=list(tags or []))

    def chains_fetch(self, sha256, size):
        return self._command(10, "chains_fetch", 120.0,
                             sha256=str(sha256), size=int(size))

    def chains_delete(self, sha256):
        return self._command(11, "chains_delete", 30.0, sha256=str(sha256))

    # --- the decentralized model registry (release_peer/lib/models.js) -----
    def models_list(self):
        return self._command(12, "models_list", 30.0)

    def models_publish(self, path, name="", description="", quant="",
                       family=""):
        # The daemon hashes the GGUF in place before signing: gigabytes,
        # not kilobytes - the chain-publish timeout does not cover this.
        return self._command(13, "models_publish",
                             MODELS_PUBLISH_TIMEOUT_S, path=str(path),
                             name=str(name or ""),
                             description=str(description or ""),
                             quant=str(quant or ""),
                             family=str(family or ""))

    def models_fetch(self, sha256, size, dest=""):
        # A model is gigabytes over the DHT: minutes to hours, user-watched.
        return self._command(14, "models_fetch", MODELS_FETCH_TIMEOUT_S,
                             sha256=str(sha256), size=int(size),
                             dest=str(dest or ""))

    def models_delete(self, sha256):
        return self._command(15, "models_delete", 30.0, sha256=str(sha256))

    def quit(self) -> None:
        # Take the reference out of the slot first: atexit runs during
        # interpreter shutdown, and a half-closed pipe must not resurrect it.
        proc, self.proc = self.proc, None
        if proc is None:
            return
        try:
            proc.stdin.write(json.dumps({"cmd": "quit"}) + "\n")
            proc.stdin.flush()
        except Exception:
            pass
        try:
            proc.wait(timeout=QUIT_TIMEOUT_S)
        except Exception:
            self._kill_tree(proc)
        finally:
            for stream in (proc.stdin, proc.stdout, proc.stderr):
                try:
                    stream.close()
                except Exception:
                    pass

    def alive(self) -> bool:
        """Still serving? The seeder slot and the supervisor both ask this."""
        return self.proc is not None and self.proc.poll() is None

    def close(self) -> None:
        """Give this peer up. A child process has nothing else to keep."""
        self.quit()

    def _kill_tree(self, proc=None) -> None:
        proc = proc if proc is not None else self.proc
        if proc is None:
            return
        if os.name == "nt":
            try:
                subprocess.run(
                    ["taskkill", "/T", "/F", "/PID", str(proc.pid)],
                    check=False,
                    capture_output=True,
                    creationflags=_CREATE_NO_WINDOW,
                )
                return
            except Exception:
                pass
        try:
            proc.kill()
        except Exception:
            pass


# A downloader keeps its peer process alive so the blocks it now holds seed the
# next machine.  One seeder at a time; quit on process exit.
_SEEDER = None
_SEEDER_LOCK = threading.Lock()
# Set once the app is closing.  The supervisor wakes every minute and would
# otherwise start a brand new updater on its way out - the exact process this
# shutdown exists to prevent.
_SHUTDOWN = threading.Event()

# One peer OWNS the corestore at a time.  A second bare.exe opening the same
# --root dies instantly ("File descriptor could not be locked"), which reached
# the UI as "peer exited (code 1) during check": the launch-time check, the
# dialog's Check button and the kept seeder were all starting rival peers on
# the same root.  Checks are serialized here and reuse the live seeder.
_CHECK_LOCK = threading.Lock()


def _seeder_if_alive():
    """The kept seeder when it still serves, else None."""
    with _SEEDER_LOCK:
        seeder = _SEEDER
    if seeder is not None and seeder.alive():
        return seeder
    return None


def _drop_seeder() -> None:
    """Forget the seeder (quitting it) after it failed or died."""
    global _SEEDER
    with _SEEDER_LOCK:
        seeder, _SEEDER = _SEEDER, None
    if seeder is not None:
        try:
            seeder.quit()
        except Exception:
            pass


def _keep_seeding(updater: "ReleaseUpdater") -> None:
    global _SEEDER
    with _SEEDER_LOCK:
        if _SEEDER is updater:
            return
        if _SEEDER is not None:
            try:
                _SEEDER.quit()
            except Exception:
                pass
        _SEEDER = updater
    # The one choke point both the daemon and the in-app child pass through:
    # the pool learns what this machine offers at launch, not when the AI
    # Settings tab happens to be opened.  Never fatal - a pool that cannot
    # announce is a status line, not a broken updater.
    try:
        _pool_mod().configure(updater)
    except Exception as e:
        log_line("warn", f"pool: not announced yet ({e})")


def _pool_mod():
    """``LoOper/pool.py`` from either layout (source tree or frozen)."""
    try:
        import pool
        return pool
    except ImportError:
        from LoOper import pool
        return pool


def shutdown_seeder() -> None:
    global _SEEDER
    # First line, before anything can block: from here on nobody starts a peer.
    _SHUTDOWN.set()
    with _SEEDER_LOCK:
        seeder, _SEEDER = _SEEDER, None
    if seeder is None:
        return
    # Closing the app closes the updater: ask it to quit (it flushes its
    # corestore on the way out), then kill the child if it did not go.  Nothing
    # about Arrow may outlive the window - a process holding the peer's files is
    # what makes the MSI fail to replace them.
    try:
        seeder.quit()
    except Exception:
        pass
    # It answered `quit` before the socket closed: give it the moment it needs
    # to flush the corestore, and only kill what is still there after that.
    proc = getattr(seeder, "proc", None)
    if proc is not None:
        try:
            proc.wait(timeout=5.0)
        except Exception:
            try:
                proc.terminate()
                proc.wait(timeout=3.0)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass


atexit.register(shutdown_seeder)

# How long a freshly spawned peer gets to prove it survived startup (corestore
# lock, bad channel, missing swarm) before it is declared dead.
_START_SETTLE_S = 1.2
# The peer sends a heartbeat every 10 s; silent for this long means it stopped
# answering peers even though the process still exists.
HEARTBEAT_GRACE_S = 180.0

_SUPERVISOR = None
_SUPERVISOR_LOCK = threading.Lock()


def _start_peer() -> "ReleaseUpdater":
    """Spawn one peer and prove it survived startup.

    A second bare.exe on the same corestore dies within a second ("File
    descriptor could not be locked"), and so does a build with no channel
    descriptor.  Waiting for that beats handing a dead process to a caller.
    """
    peer = ReleaseUpdater().start()
    time.sleep(_START_SETTLE_S)
    code = peer.proc.poll()
    if code is not None:
        raise RuntimeError(peer.last_error or f"peer exited (code {code})")
    return peer


# Said once, not once a minute: a tree without a built updater is a dev clone,
# not a fault the user can act on.
_FALLBACK_NOTED = {"said": False}
# How long to wait before looking for a daemon that just won the corestore.
DAEMON_RECHECK_S = 1.5


def _start_updater():
    """The background updater, or a peer inside the app when there is none.

    The daemon is the architecture while a session lasts: it owns the corestore,
    serves the control channel and seeds, and it exits with the app.  The in-app
    child stays as the fallback for a tree that has no built updater (a fresh
    clone, a dev run), which is also what keeps every existing test and the
    build CLI working unchanged.
    """
    client = attach_daemon()
    if client is not None:
        return client
    try:
        return start_daemon()
    except Exception as e:
        logger.debug("background updater not started: %s", e)
        # The updater the installer starts at login may have won the corestore a
        # moment after we looked, in which case spawning one is a lock clash.
        # Attach to it instead of starting a rival peer.
        time.sleep(DAEMON_RECHECK_S)
        client = attach_daemon()
        if client is not None:
            log_line("info", "updater: attached to the updater started at login")
            return client
        if not _FALLBACK_NOTED["said"]:
            _FALLBACK_NOTED["said"] = True
            log_line("warn", f"updater: {e} - serving the channel from inside the app instead")
        return _start_peer()


def ensure_peer():
    """The live seeder, started when this machine has none.

    Every running install is a peer: this is what the supervisor calls at
    launch and again whenever the peer died.  Raises when the build cannot
    serve the channel at all, and once the app is closing.
    """
    with _CHECK_LOCK:
        if _SHUTDOWN.is_set():
            raise RuntimeError("the app is closing - not starting the updater")
        peer = _seeder_if_alive()
        if peer is not None:
            return peer
        peer = _start_updater()
        _keep_seeding(peer)
        log_line("info", "peer: serving the release channel")
        return peer


# Every running install already holds the files of the build it runs, so it is a
# seeder for its own version by construction: the channel serves whatever is on
# disk. Claiming is now only "fetch what is missing" and is driven by a check,
# not by a separate launch-time job - hashing 5 GB on every start to learn
# something the peer can see by stat() was pure waste.
_CLAIM = {"thread": None, "attempts": 0, "last": 0.0}
_CLAIM_LOCK = threading.Lock()
CLAIM_RETRY_S = 600.0
CLAIM_MAX_ATTEMPTS = 3
# The launch check owns the peer first; a claim must not delay it.
CLAIM_GRACE_S = 60.0


def claim_running_version(version=APP_VERSION):
    """Make this machine a seeder for the build it already runs.

    Returns ``{status: 'seeding'|'already'|'error', ...}``.  Never raises: a
    version that is not on the channel (a local build, or one older than what
    was published) is a normal answer, not a failure of the app.
    """
    version = str(version)

    def work(peer):
        return peer.claim(version) or {}

    try:
        answer = _with_peer(work)
    except Exception as e:
        logger.warning("claim of %s failed: %s", version, e)
        log_line("warn", f"claim {version}: {e}")
        return {"status": "error", "version": version, "error": str(e)}
    if answer.get("alreadySeeded"):
        log_line("info", f"claim: {version} was already seeded here")
        return {"status": "already", "version": version, "files": []}
    log_line("info", f"claim: this machine can now seed {version} "
                     f"({len(answer.get('files') or [])} file(s))")
    return {"status": "seeding", "version": version,
            "files": answer.get("files") or [], "bytes": answer.get("bytes") or 0}


def start_claim_worker(version=APP_VERSION) -> None:
    """Seed the running build in the background, a few times a session at most."""
    # A claim can run for minutes and holds the peer while it does, so it never
    # takes the lock ahead of a check: if the peer is busy, try on a later tick.
    if not _CHECK_LOCK.acquire(blocking=False):
        return
    _CHECK_LOCK.release()
    with _CLAIM_LOCK:
        thread = _CLAIM["thread"]
        if thread is not None and thread.is_alive():
            return
        if _CLAIM["attempts"] >= CLAIM_MAX_ATTEMPTS:
            return
        if time.time() - _CLAIM["last"] < CLAIM_RETRY_S:
            return
        _CLAIM["attempts"] += 1
        _CLAIM["last"] = time.time()
        _CLAIM["thread"] = threading.Thread(
            target=claim_running_version, args=(str(version),),
            name="arrow-release-claim", daemon=True,
        )
        _CLAIM["thread"].start()


def start_supervisor(interval=60.0) -> None:
    """Keep ONE peer alive for the whole session, so every install seeds.

    Started at app launch, independent of any update check: a machine that
    holds a release is what the next machine downloads from, and that must not
    depend on somebody opening a dialog.
    """
    global _SUPERVISOR
    with _SUPERVISOR_LOCK:
        if _SUPERVISOR is not None and _SUPERVISOR.is_alive():
            return
        _SUPERVISOR = threading.Thread(
            target=_supervise, args=(float(interval),),
            name="arrow-release-peer", daemon=True,
        )
        _SUPERVISOR.start()


def _supervise(interval) -> None:
    previous = ""
    notes = set()
    while not _SHUTDOWN.is_set():
        try:
            peer = _seeder_if_alive()
            if peer is None:
                peer = ensure_peer()
                previous = ""
                notes.clear()
            else:
                # Two failures look identical from the outside (nothing arrives)
                # but have nothing in common: not ON the channel at all, versus
                # on it and nobody answering.  Say which one, once.
                if peer.joined is False and "no-channel" not in notes:
                    notes.add("no-channel")
                    log_line("error", "peer: this install is not on the release channel - "
                                      "the build carries no usable arrow-channel.json. "
                                      "Reinstall from a build that ships one.")
                if (peer.joined and peer.peers == 0
                        and time.time() - peer.started_at > 120
                        and "no-peers" not in notes):
                    notes.add("no-peers")
                    # Two minutes alone is normal: the publisher may simply be
                    # offline, and the peer keeps re-asking the topic every 20 s
                    # (hyperswarm's own refresh is 10-12 min away). Blaming the
                    # firewall for a quiet channel sent the wrong signal.
                    log_line("warn", "peer: 2 min on the channel with nobody in the room - "
                                      "it keeps re-asking the topic. If this lasts, the "
                                      "publisher is offline, or inbound traffic to bare.exe "
                                      "is blocked (run build_pipeline\\install_firewall.ps1 "
                                      "as administrator).")
                beat = peer.last_heartbeat
                if beat and time.time() - beat > HEARTBEAT_GRACE_S and not peer.writable:
                    log_line("warn", f"peer: silent for {int(time.time() - beat)} s "
                                      "- restarting it")
                    _drop_seeder()
                    peer = ensure_peer()
                    previous = ""
                    notes.clear()

            if peer is not None and peer.joined:
                # No claim job here: the peer serves its own build from the
                # install tree it runs (see ReleasePeer._servable), so being on
                # the channel IS being a seeder.
                pass
        except Exception as e:
            text = str(e)
            # A second app holding the corestore, or a build with no channel,
            # cannot be fixed by retrying every minute: say it once and keep
            # watching quietly instead of filling the funnel log.
            if text != previous:
                log_line("error", f"peer: {text}")
                previous = text
        time.sleep(max(5.0, float(interval)))


def _with_peer(work, lock_timeout=None):
    """Run ``work(peer)`` on ONE peer, reusing the live seeder.

    Serialized on the corestore: only one peer may hold ``peer_root()``, so a
    second concurrent call (launch-time worker + the dialog) reuses the live
    seeder instead of starting a rival bare.exe that dies with "File
    descriptor could not be locked".  A peer that answered survives the call -
    it is what seeds the next machine; only one that actually died is dropped.

    ``lock_timeout`` bounds the wait for a busy peer (a claim can hold it for
    minutes); without it the caller waits, which is what a background job
    wants.

    Once the app is closing this starts nothing: a late check must not leave a
    fresh updater behind.
    """
    if _SHUTDOWN.is_set():
        raise RuntimeError("the app is closing - the updater is not running")
    if lock_timeout is None:
        acquired = _CHECK_LOCK.acquire()
    else:
        acquired = _CHECK_LOCK.acquire(timeout=float(lock_timeout))
    if not acquired:
        raise RuntimeError(
            "the release peer is busy pushing a release to the swarm - "
            "try again in a minute"
        )
    try:
        peer = _seeder_if_alive()
        owns = peer is None
        if owns:
            try:
                peer = _start_updater()
            except Exception as e:
                log_line("error", f"release peer did not start: {e}")
                raise
        try:
            return work(peer)
        finally:
            alive = peer.alive()
            if not alive:
                _drop_seeder()
            elif owns:
                _keep_seeding(peer)
    finally:
        _CHECK_LOCK.release()


def peer_state():
    """What the UI can show about the funnel right now, without a round trip."""
    peer = _seeder_if_alive()
    if peer is None:
        return {"alive": False, "peers": 0, "known": 0, "peer_ids": [],
                "remotes": [], "seeding": [], "writable": False, "joined": None,
                "root": peer_root()}
    return {
        "alive": True,
        "peers": peer.peers,
        "known": peer.known,
        "peer_ids": peer.peer_ids,
        "remotes": peer.remotes,
        "seeding": peer.seeding,
        "writable": peer.writable,
        "joined": peer.joined,
        "root": peer.root,
    }


def pool_state():
    """The compute pool as the peer last broadcast it, or an empty state.

    Read-only and cheap: the AI Settings tab renders this from a 2 s timer,
    so it must never open a socket or wait for one.
    """
    empty = {"alive": False, "enabled": False, "self": None, "peers": [],
             "totals": {"machines": 0, "cores": 0, "ramMb": 0,
                        "gpu": 0, "models": 0}}
    peer = _seeder_if_alive()
    if peer is None or not getattr(peer, "pool", None):
        return dict(empty)
    snapshot = dict(peer.pool)
    snapshot["alive"] = True
    return snapshot


def configure_pool(enabled=None):
    """(Re)announce this machine's capacity on the live peer.

    Called when the AI Settings toggle changes.  Starts the peer when this
    machine has none yet - the supervisor may still be settling.  Never
    raises: the caller is a dialog, not a batch job.
    """
    try:
        import pool as pool_mod
    except ImportError:
        try:
            from LoOper import pool as pool_mod
        except Exception:
            return None
    if enabled is not None:
        pool_mod.set_enabled(enabled)
    try:
        peer = _seeder_if_alive() or ensure_peer()
    except Exception as e:
        log_line("warn", f"pool: no peer to announce from ({e})")
        return None
    return pool_mod.configure(peer, enabled)


def _holders(remotes):
    """``{version: [short peer key]}`` from what the connected peers advertise."""
    holders = {}
    for entry in remotes or []:
        key = str(entry.get("key") or "?")
        for version in entry.get("versions") or []:
            holders.setdefault(str(version), []).append(key)
    return holders


def list_versions():
    """Every release the channel advertises, newest first.

    Returns ``{status: 'ok'|'error', versions: [...], peers, seeding}``; each
    version carries ``seeded`` so the UI can say which ones THIS machine can
    hand to the others.
    """
    try:
        answer = _with_peer(lambda peer: peer.versions() or {}, lock_timeout=120.0)
        versions = answer.get("versions") or []
        # Each row also says WHO can hand it over: the peers advertise their own
        # holdings on the catalog channel, so a release nobody is serving is not
        # listed as if downloading it would work.
        holders = _holders(answer.get("remotes"))
        for info in versions:
            if isinstance(info, dict):
                info["held_by"] = holders.get(str(info.get("version")), [])
        return {
            "status": "ok",
            "versions": versions,
            "peers": answer.get("peers", 0),
            "remotes": answer.get("remotes") or [],
            "seeding": answer.get("seeding") or [],
        }
    except Exception as e:
        logger.error("version listing failed: %s", e)
        log_line("error", f"version listing failed: {e}")
        return {"status": "error", "error": str(e), "versions": []}


def download_version(version):
    """Pull one specific release, read from that release's own manifest.

    Returns the same shape ``check_for_update`` returns on success, so
    ``updater_ui.install_release`` can install it unchanged.
    """
    version = str(version)
    dest = os.path.join(download_root(), version)
    try:
        answer = _with_peer(lambda peer: peer.download_version(version, dest) or {})
        # The release just pulled is the only one worth keeping on disk.
        prune_downloads(keep=version)
        return {
            "status": "downloaded",
            "version": answer.get("version") or version,
            "files": answer.get("files") or [],
            "dir": answer.get("dir") or dest,
        }
    except Exception as e:
        logger.error("download of %s failed: %s", version, e)
        log_line("error", f"download of {version} failed: {e}")
        return {"status": "error", "version": version, "error": str(e)}


def check_for_update(version=APP_VERSION):
    """Synchronous check+download for the launch-time worker thread.

    Returns ``{status: 'current'|'available'|'error', ...}``.  On 'available'
    the release is downloaded to ``download_root()/<version>``.  Whenever the
    channel answered, the peer process is kept alive so the blocks it pulled
    seed the next machine while this session lasts.  Never
    returns a silent 'current' when the runtime or channel is missing - that
    surfaces as 'error'.

    Serialized on the corestore: only one peer may hold ``peer_root()``, so a
    second concurrent check (launch-time worker + the dialog's Check button)
    reuses the live seeder instead of starting a rival bare.exe that dies with
    "File descriptor could not be locked".
    """

    def work(peer):
        info = peer.check(version)
        if info.get("status") == "available":
            dest = os.path.join(download_root(), info.get("version", "unknown"))
            downloaded = peer.download(info, dest)
            info["files"] = downloaded.get("files", [])
            info["dir"] = downloaded.get("dir") or dest
            # One staged release at a time: the one just pulled. Installing is
            # what makes it spent, and the next launch clears it (see
            # prune_downloads).
            prune_downloads(keep=info.get("version"))
        return info

    try:
        result = _with_peer(work, lock_timeout=120.0)
    except Exception as e:
        logger.error("update check failed: %s", e)
        log_line("error", f"update check failed: {e}")
        return {"status": "error", "error": str(e)}
    return result
