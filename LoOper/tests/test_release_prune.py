"""End-to-end: what the release peer and the updater keep on disk.

Runs the real release peer (bare + release_peer/main.js) against a throwaway
root: a publisher keeps only the release it published last, a peer serves a
release the publisher no longer has, and the updater's staging dir never grows
by one installer per update.  Skipped when the bundled bare runtime is missing
(a checkout without node_modules cannot exercise the peer at all).
"""
import json
import os
import socket
import subprocess
import time

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PEER = os.path.join(ROOT, "release_peer")
BARE = os.path.join(PEER, "node_modules", "bare-runtime-win32-x64", "bin", "bare.exe")

pytestmark = pytest.mark.skipif(not os.path.isfile(BARE),
                                reason="bundled bare runtime not installed")

# Set by the `local_dht` fixture below, handed to every peer it spawns.
BOOTSTRAP = ""


def _free_udp_port():
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]
    finally:
        sock.close()


@pytest.fixture(scope="module", autouse=True)
def local_dht():
    """One DHT node on this machine, and every peer bootstraps from it.

    Without it each test dials the public DHT: after a few killed peer
    processes its routing table is full of announcements for machines that are
    gone, lookups come back empty and a two-peer test spends three minutes
    waiting for a connection that was never going to be made.
    """
    global BOOTSTRAP
    port = _free_udp_port()
    script = (f"const D = require('hyperdht');"
              f"const node = D.bootstrapper({port}, '127.0.0.1');"
              f"node.ready().then(() => console.log('ready'))"
              f".catch((err) => console.log('error ' + err.message));")
    proc = subprocess.Popen(
        [BARE, "-e", script], cwd=PEER, stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT, text=True,
    )
    line = (proc.stdout.readline() or "").strip()
    assert line == "ready", f"local DHT did not start: {line}"
    BOOTSTRAP = f"127.0.0.1:{port}"
    try:
        yield BOOTSTRAP
    finally:
        proc.kill()
        proc.wait(timeout=30)


def _store_bytes(root):
    total = 0
    for base, _dirs, files in os.walk(os.path.join(root, "store")):
        for name in files:
            total += os.path.getsize(os.path.join(base, name))
    return total


def _versions(root):
    with open(os.path.join(root, "seeded.json"), encoding="utf-8") as fh:
        return sorted(json.load(fh)["versions"])


class Peer:
    """The real peer process, driven over its line protocol."""

    def __init__(self, root, channel, version=None, publish=False, install=None):
        cmd = [BARE, os.path.join(PEER, "main.js"), "--root", root,
               "--channel", channel]
        # A publisher has no build of its own - it keeps what it published last
        # (ReleasePeer.prune). Omitting the flag is what says so.
        if version is not None:
            cmd += ["--version", str(version)]
        # The tree this machine runs: what it compares an update against and
        # what it serves to the room.
        if install is not None:
            cmd += ["--install", str(install)]
        if BOOTSTRAP:
            cmd += ["--bootstrap", BOOTSTRAP]
        if publish:
            cmd.append("--publish")
        self.proc = subprocess.Popen(
            cmd, cwd=PEER, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT, text=True, bufsize=1,
        )
        self._ids = 0
        self._events = self._next()
        self.ready()

    def _next(self):
        # ONE reader for the whole process: a fresh generator per call abandons
        # a half-read line, and the peer's answers then arrive out of step.
        while True:
            line = self.proc.stdout.readline()
            if not line:
                return
            line = line.strip()
            if line:
                yield json.loads(line)

    def ready(self):
        for event in self._events:
            if event.get("event") == "ready":
                return event
        raise AssertionError("the peer never became ready")

    def send(self, command):
        command = dict(command)
        self._ids += 1
        command.setdefault("id", self._ids)
        self.proc.stdin.write(json.dumps(command) + "\n")
        self.proc.stdin.flush()
        wanted = command.get("id")
        for event in self._events:
            if event.get("error"):
                raise AssertionError(f"peer error: {event['error']}")
            if event.get("id") == wanted:
                return event
        raise AssertionError(f"no answer to {command}")

    def wait_connected(self, minimum=1, timeout=120):
        """Block until the DHT has put this peer in the room with `minimum`."""
        deadline = time.time() + timeout
        last = {}
        while time.time() < deadline:
            last = self.send({"cmd": "stats"})
            if int(last.get("connected") or 0) >= minimum:
                return last
            time.sleep(1)
        raise AssertionError(f"no peer in the room after {timeout} s: {last}")

    def check(self, version, tries=4):
        """A check while the room is still forming: a connected peer can drop
        between the stats answer and the manifest read, and the peer then
        reports 'nobody answered' for that one attempt."""
        last = None
        for _ in range(tries):
            try:
                return self.send({"cmd": "check", "version": str(version)})
            except AssertionError as err:
                last = err
                time.sleep(3)
        raise last

    def close(self):
        try:
            self.send({"cmd": "quit"})
            self.proc.wait(timeout=60)
        finally:
            if self.proc.poll() is None:
                self.proc.kill()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


def test_publish_keeps_only_the_newest_release(tmp_path):
    root = str(tmp_path / "publish")
    os.makedirs(root)
    channel = str(tmp_path / "arrow-channel.json")
    payload = os.urandom(2 * 1024 * 1024)
    asset = str(tmp_path / "Arrow_setup.zip")
    with open(asset, "wb") as fh:
        fh.write(payload)

    with Peer(root, channel, publish=True) as peer:
        answers = []
        for index, version in enumerate(("1.0.0", "1.0.1", "1.0.2")):
            answers.append(peer.send({
                "id": index + 1, "cmd": "publish", "version": version, "notes": "",
                "files": [{"platform": "win32", "arch": "x64", "kind": "file",
                           "name": "Arrow_setup.zip", "src": asset}],
            }))

    assert all(a.get("ok") for a in answers), answers
    assert answers[-1]["version"] == "1.0.2"
    # ONE release retained: the channel carries only what the owner published
    # last, and the older copies are gone from the store's own bookkeeping.
    assert _versions(root) == ["1.0.2"]
    assert answers[-1]["kept"] == ["1.0.2"], answers[-1]

    # Clearing only marks the blocks dead; the store is rocksdb, so they are
    # handed back when a session closes. Reopening is enough to prove it.
    with Peer(root, channel, publish=True):
        pass
    kept_bytes = _store_bytes(root)
    # One release, not three: the removed copies are gone from the disk too.
    assert kept_bytes < 3 * len(payload) * 0.9, kept_bytes


def test_catalog_announces_only_what_the_install_holds(tmp_path):
    """A peer advertises the release its INSTALL holds, and marks what it runs.

    The manifest names the files; the tree on disk holds them. A version is
    advertised only when every file it names is here - which is what a manual
    install can say from its first session, having never pulled anything.
    """
    root = tmp_path / "peer"
    root.mkdir()
    install = root / "install"
    install.mkdir()
    (install / "a.dll").write_bytes(b"held")
    sha = __import__("hashlib").sha256(b"held").hexdigest()
    (root / "seeded.json").write_text(json.dumps({
        "files": {"a.dll": {"size": 4, "mtimeMs": 0, "sha256": sha,
                            "file": str(install / "a.dll")}},
        "versions": {"1.0.1": {"at": 2, "complete": True}},
    }), encoding="utf-8")
    # Both are held, so both are advertised - the dialog reads this to say who
    # can hand a release over. Only one of them is what this machine runs, and
    # that is what `running` marks.
    script = (
        "const {ReleasePeer} = require('./lib/peer');"
        f"const peer = new ReleasePeer({{root: {json.dumps(str(root))}, version: '1.0.1',"
        f"  installDir: {json.dumps(str(install))}}});"
        "const versions = peer.catalog().versions;"
        "if (versions.length !== 1) throw new Error('catalog ' + JSON.stringify(versions));"
        "if (versions[0].version !== '1.0.1' || !versions[0].running)"
        "  throw new Error('running ' + JSON.stringify(versions[0]));"
    )
    done = subprocess.run([BARE, "-e", script], cwd=PEER, capture_output=True, text=True)
    assert done.returncode == 0, done.stderr


def test_gaps_are_the_ranges_nothing_covers():
    """The block arithmetic prune() relies on, checked without a corestore."""
    script = (
        "const {gaps} = require('./lib/peer');"
        "const eq = (got, want, label) => {"
        "  if (JSON.stringify(got) !== JSON.stringify(want))"
        "    throw new Error(label + ' got ' + JSON.stringify(got));"
        "};"
        "eq(gaps([], 10), [[0, 10]], 'empty');"
        "eq(gaps([[0, 5], [7, 10]], 10), [[5, 7]], 'hole');"
        "eq(gaps([[3, 4], [1, 2]], 6), [[0, 1], [2, 3], [4, 6]], 'unsorted');"
        "eq(gaps([[0, 10]], 10), [], 'covered');"
        "eq(gaps([[2, 9], [4, 6]], 12), [[0, 2], [9, 12]], 'nested');"
    )
    done = subprocess.run([BARE, "-e", script], cwd=PEER, capture_output=True, text=True)
    assert done.returncode == 0, done.stderr


def test_a_neighbour_serves_a_release_the_publisher_no_longer_has(tmp_path):
    """Between peers: reader 2 pulls from reader 1 after the publisher left.

    This is the topology the channel is for - the bytes have to come from a
    machine that merely downloaded the release, not from the publisher's own
    process.  It is the case no test covered while "seeded by the build CLI
    works, between peers does not" kept coming back.
    """
    channel = str(tmp_path / "arrow-channel.json")
    payload = os.urandom(4 * 1024 * 1024)
    asset = str(tmp_path / "Arrow_setup.zip")
    with open(asset, "wb") as fh:
        fh.write(payload)
    release = [{"platform": "win32", "arch": "x64", "kind": "file",
                "name": "Arrow_setup.zip", "src": asset}]

    publisher = Peer(str(tmp_path / "publisher"), channel, version="1.0.0", publish=True)
    neighbour = None
    try:
        assert publisher.send({"cmd": "publish", "version": "1.0.0",
                               "notes": "", "files": release}).get("ok")

        neighbour = Peer(str(tmp_path / "neighbour"), channel, version="0.9.0")
        neighbour.wait_connected()
        info = neighbour.check("0.9.0")
        assert info.get("status") == "available", info
        pulled = neighbour.send({"cmd": "download", "version": "1.0.0",
                                 "dir": str(tmp_path / "neighbour" / "files")})
        assert pulled.get("ok"), pulled
    finally:
        # The publisher leaves the room: from here on the neighbour is the only
        # machine in the world that holds this release.
        publisher.close()

    try:
        # A short pause so the DHT has to rediscover across the publisher's
        # departure instead of reusing a socket that just closed.
        time.sleep(2)
        newcomer = Peer(str(tmp_path / "newcomer"), channel, version="0.9.0")
        try:
            newcomer.wait_connected()
            info = newcomer.check("0.9.0")
            assert info.get("status") == "available", info
            assert info.get("version") == "1.0.0", info
            pulled = newcomer.send({"cmd": "download", "version": "1.0.0",
                                    "dir": str(tmp_path / "newcomer" / "files")})
            assert pulled.get("ok"), pulled
        finally:
            newcomer.close()
    finally:
        if neighbour is not None:
            neighbour.close()

    served = tmp_path / "newcomer" / "files" / "Arrow_setup.zip"
    assert served.is_file(), "the newcomer got no file from its neighbour"
    assert served.read_bytes() == payload


def test_an_update_moves_only_the_files_that_changed(tmp_path):
    """A peer that already holds most of a build transfers only the delta.

    This is the whole point of publishing the file set: the comparison is
    against the tree on disk, so an install from the website zip (which never
    pulled anything) updates by copying the few files that differ - and the
    files the new build drops are named beside them, because robocopy copies
    and never deletes.
    """
    channel = str(tmp_path / "arrow-channel.json")
    # What 0.9.0 shipped: the tree this machine has installed.
    old = tmp_path / "old"
    (old / "sub").mkdir(parents=True)
    (old / "arrow.exe").write_bytes(b"exe-v1")
    (old / "sub" / "a.dll").write_bytes(b"same-bytes")
    (old / "sub" / "dropped.dll").write_bytes(b"gone-in-v2")

    tree = tmp_path / "build"
    (tree / "sub").mkdir(parents=True)
    (tree / "arrow.exe").write_bytes(b"exe-v2")
    (tree / "sub" / "a.dll").write_bytes(b"same-bytes")
    (tree / "b.dll").write_bytes(b"new-bytes")

    install = tmp_path / "install"
    for base, _dirs, files in os.walk(old):
        for name in files:
            src = os.path.join(base, name)
            dest = install / os.path.relpath(src, old)
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(open(src, "rb").read())

    publisher = Peer(str(tmp_path / "publisher"), channel, version="1.0.0", publish=True)
    try:
        answer = publisher.send({"cmd": "publish", "version": "0.9.0",
                                 "notes": "", "dir": str(old)})
        assert answer.get("ok"), answer
        answer = publisher.send({"cmd": "publish", "version": "1.0.0",
                                 "notes": "", "dir": str(tree)})
        assert answer.get("ok"), answer
        assert answer.get("assets") == 3, answer

        reader = Peer(str(tmp_path / "reader"), channel, version="0.9.0",
                      install=str(install))
        try:
            reader.wait_connected()
            info = reader.check("0.9.0")
            assert info.get("status") == "available", info
            pulled = reader.send({"cmd": "download", "version": "1.0.0",
                                  "dir": str(tmp_path / "staged")})
            assert pulled.get("ok"), pulled
            moved = sorted(f["name"] for f in pulled["files"] if f.get("staged"))
            assert moved == ["arrow.exe", "b.dll"], pulled["files"]
            assert pulled.get("removed") == ["sub/dropped.dll"], pulled
        finally:
            reader.close()
    finally:
        publisher.close()

    assert (tmp_path / "staged" / "b.dll").read_bytes() == b"new-bytes"
    assert not (tmp_path / "staged" / "sub" / "a.dll").exists()
    # The delete list travels with the staged files, in the form a batch file
    # can read.
    listed = (tmp_path / "staged" / "_removed.txt").read_text().split()
    assert listed == ["sub\\dropped.dll"], listed


def test_prune_downloads_keeps_only_the_release_being_installed(tmp_path, monkeypatch):
    """An update must not leave the previous installers staged on disk."""
    import updater

    root = tmp_path / "release-download"
    for version in ("1.0.0", "1.0.1", "1.0.2"):
        (root / version).mkdir(parents=True)
        (root / version / "Arrow_setup.zip").write_bytes(b"x" * 4096)
    (root / "not-a-release").mkdir()
    monkeypatch.setattr(updater, "download_root", lambda: str(root))

    result = updater.prune_downloads(keep="1.0.2")

    assert sorted(result["removed"]) == ["1.0.0", "1.0.1"], result
    assert sorted(p.name for p in root.iterdir()) == ["1.0.2", "not-a-release"]


def test_launch_prune_drops_spent_releases_and_keeps_a_pending_one(tmp_path, monkeypatch):
    """At launch: older releases go, a staged newer one stays.

    The build running here has been installed from its own directory, so that
    one is spent - unless Windows may still be reading it (see
    INSTALL_GRACE_S), which is why a *fresh* copy of the running version is
    left for the next launch.
    """
    import updater

    root = tmp_path / "release-download"
    for version in ("1.0.0", "1.0.2", "1.0.3"):
        (root / version).mkdir(parents=True)
        (root / version / "Arrow_setup.zip").write_bytes(b"x" * 4096)
    # The running build's files were staged long ago: the install is over.
    old = time.time() - updater.INSTALL_GRACE_S - 3600
    for path in (root / "1.0.2").iterdir():
        os.utime(path, (old, old))
    monkeypatch.setattr(updater, "download_root", lambda: str(root))
    monkeypatch.setattr(updater, "APP_VERSION", "1.0.2")

    result = updater.prune_downloads()

    assert sorted(result["removed"]) == ["1.0.0", "1.0.2"], result
    assert sorted(p.name for p in root.iterdir()) == ["1.0.3"]
