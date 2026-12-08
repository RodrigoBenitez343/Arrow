"""Two peers, one pool: the cross-machine proof on a single box.

Two real daemons with their own corestore roots join the same constant app
topic, pair a pool channel over the socket the release updater already opens,
and must each see the other's capacity.  Nothing is inferred here - this is
the introduction/acknowledgement/ping path only.

Gated: it needs the DHT and a minute of patience, so it runs only with
ARROW_POOL_E2E=1 (same spirit as the download gate in test_release_prune).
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

pytestmark = [
    pytest.mark.skipif(not os.path.isfile(BARE),
                       reason="bundled bare runtime not installed"),
    pytest.mark.skipif(os.environ.get("ARROW_POOL_E2E") != "1",
                       reason="set ARROW_POOL_E2E=1 to run the two-peer test"),
]

FIND_DEADLINE_S = 90.0


def _start(tmp_path, name):
    root = str(tmp_path / name)
    os.makedirs(root)
    control = os.path.join(root, "control.json")
    proc = subprocess.Popen(
        [BARE, os.path.join(PEER, "main.js"),
         "--root", root,
         "--channel", str(tmp_path / "arrow-channel.json"),
         "--listen", "0",
         "--control", control,
         "--log", os.path.join(root, "updater.log")],
        cwd=PEER, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    deadline = time.time() + 60
    while not os.path.isfile(control) and time.time() < deadline:
        time.sleep(0.2)
    assert os.path.isfile(control), f"{name}: no control.json"
    info = json.loads(open(control, encoding="utf-8").read())
    sock = socket.create_connection(("127.0.0.1", int(info["port"])), timeout=15)
    stream = sock.makefile("rwb")
    assert json.loads(stream.readline().decode())["event"] == "hello"
    return proc, info, sock, stream


def _ask(stream, info, payload):
    payload = dict(payload)
    payload["token"] = info.get("token")
    stream.write((json.dumps(payload) + "\n").encode())
    stream.flush()
    while True:
        line = stream.readline()
        if not line:
            return {}
        answer = json.loads(line.decode())
        if answer.get("id") == payload["id"]:
            return answer


def _capacity(cores, ram_mb, models):
    return {"cores": cores, "ramMb": ram_mb, "gpu": None,
            "models": models, "engine": "llamacpp"}


def test_two_peers_see_each_others_capacity(tmp_path):
    a = _start(tmp_path, "a")
    b = _start(tmp_path, "b")
    try:
        _ask(a[3], a[1], {"id": 1, "cmd": "pool", "enabled": True,
                          "capacity": _capacity(4, 8192, ["a-model.gguf"])})
        _ask(b[3], b[1], {"id": 1, "cmd": "pool", "enabled": True,
                          "capacity": _capacity(8, 16384, ["b-model.gguf"])})

        found = None
        wanted = time.time() + FIND_DEADLINE_S
        while time.time() < wanted:
            status = _ask(a[3], a[1], {"id": 2, "cmd": "status"})
            pool = status.get("pool") or {}
            peers = pool.get("peers") or []
            if peers:
                found = pool
                break
            time.sleep(2.0)
        assert found, "the two peers never exchanged a pool announcement"
        # The neighbour's numbers, not a copy of our own.
        other = found["peers"][0]
        assert int(other["cores"]) == 8
        assert int(other["ramMb"]) == 16384
        assert other["models"] == ["b-model.gguf"]
        totals = found.get("totals") or {}
        assert int(totals.get("machines") or 0) == 2
        assert int(totals.get("models") or 0) == 2

        # Ping/pong: every announcement carries a probe, so the neighbour gets
        # an RTT instead of staying an address with no latency.
        rtt = None
        wanted = time.time() + 40
        ask_id = 10
        while time.time() < wanted:
            ask_id += 1
            status = _ask(a[3], a[1], {"id": ask_id, "cmd": "status"})
            rows = (status.get("pool") or {}).get("peers") or []
            if rows and rows[0].get("rtt") is not None:
                rtt = float(rows[0]["rtt"])
                break
            time.sleep(1.0)
        assert rtt is not None and rtt >= 0, "no pong came back for the ping"

        # A peer that leaves must stop being counted: the socket closing (or
        # the 45 s staleness sweep behind it) removes the row, not just its
        # heartbeat.
        _ask(b[3], b[1], {"id": 9, "cmd": "quit"})
        try:
            b[0].wait(timeout=15)
        except Exception:
            b[0].kill()
        dropped = False
        deadline = time.time() + 70
        ask_id = 20
        while time.time() < deadline:
            ask_id += 1
            status = _ask(a[3], a[1], {"id": ask_id, "cmd": "status"})
            pool = status.get("pool") or {}
            if not (pool.get("peers") or []):
                dropped = True
                break
            time.sleep(2.0)
        assert dropped, "the departed peer stayed in the pool"
    finally:
        for proc, _info, sock, _stream in (a, b):
            try:
                sock.close()
            except Exception:
                pass
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=10)
