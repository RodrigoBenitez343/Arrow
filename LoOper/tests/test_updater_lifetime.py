"""End-to-end: the background updater lives exactly as long as its app does.

The updater is a child of the app and serves this one session. A live
ArrowUpdater.exe holding its own exe and the peer tree is what stopped the MSI
from replacing them, so "the app closed" has to mean "the updater exited" - the
control socket closing is the fact it watches.

Runs the real peer (bare + release_peer/main.js) in its `--listen` mode against
a throwaway root.  Skipped when the bundled bare runtime is missing.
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

# The daemon polls every 2 s and exits one IDLE_EXIT_MS (10 s) after its last
# client left; 40 s leaves room for a loaded machine.
EXIT_DEADLINE_S = 40.0


def _wait_for(path, timeout=30.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if os.path.isfile(path):
            return True
        time.sleep(0.1)
    return False


def test_updater_exits_when_its_last_client_goes_away(tmp_path):
    root = str(tmp_path / "peer")
    os.makedirs(root)
    control = os.path.join(root, "control.json")
    log = os.path.join(root, "updater.log")
    proc = subprocess.Popen(
        [BARE, os.path.join(PEER, "main.js"),
         "--root", root,
         "--channel", str(tmp_path / "arrow-channel.json"),  # none yet: a reader with no drive
         "--listen", "0",
         "--control", control,
         "--log", log],
        cwd=PEER, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        assert _wait_for(control), f"the updater never wrote {control}"
        info = json.loads(open(control, encoding="utf-8").read())

        # This socket IS the app: it stays open for the whole session.
        sock = socket.create_connection(("127.0.0.1", int(info["port"])), timeout=10)
        stream = sock.makefile("rwb")
        try:
            assert json.loads(stream.readline().decode())["event"] == "hello"
            stream.write((json.dumps({"id": 1, "cmd": "status",
                                      "token": info.get("token")}) + "\n").encode())
            stream.flush()
            answer = json.loads(stream.readline().decode())
            assert answer.get("id") == 1 and answer.get("ok"), answer
        finally:
            # Both: makefile() holds its own reference to the socket, so closing
            # the socket alone leaves the connection open - and then the updater
            # is right to keep running.
            stream.close()
            sock.close()  # the app closing, as far as the updater can tell

        deadline = time.time() + EXIT_DEADLINE_S
        while time.time() < deadline and proc.poll() is None:
            time.sleep(0.5)
        assert proc.poll() is not None, (
            "the updater kept running after its last client left - that is the "
            "process an update cannot replace")
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=10)

    text = open(log, encoding="utf-8", errors="replace").read()
    assert "no client for" in text, text[-2000:]
