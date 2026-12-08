"""The pool connection simulated on ONE machine, with no LAN in the path.

``release_peer/lib/pool.test.js`` stands two Pool instances up over a plain
duplex stream: no second device, no real socket, no DHT, no mDNS/SSDP/UDP
broadcast.  That is the point - the same channel logic has to run between two
machines that share no local network (discovery is the constant DHT topic; see
the last case in the JS file and ``LoOper/tests/test_pool_peers.py`` for the
two-daemon proof).

Run directly:  node --test LoOper/release_peer/lib/pool.test.js
"""
import os
import shutil
import subprocess

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PEER = os.path.join(ROOT, "release_peer")
TEST_FILE = os.path.join(PEER, "lib", "pool.test.js")
NODE = shutil.which("node") or shutil.which("node.exe")

pytestmark = pytest.mark.skipif(
    not NODE or not os.path.isfile(TEST_FILE),
    reason="node (or the pool test) is not installed")


def test_pool_channel_simulation_passes():
    """Two peers meet, ack, ping and announce - without a network."""
    result = subprocess.run(
        [NODE, "--test", TEST_FILE],
        cwd=PEER, capture_output=True, text=True, timeout=120,
    )
    output = (result.stdout or "") + (result.stderr or "")
    assert result.returncode == 0, output[-4000:]
    # A silently skipped run (no test collected) must not count as a pass.
    assert "pass 8" in output, output[-4000:]
