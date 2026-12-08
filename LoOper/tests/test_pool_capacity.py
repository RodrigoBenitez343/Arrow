"""The compute pool's app side: what this machine offers, and its announcement.

Phase 1 is introductions only - these tests cover what can be proven without
a second machine: the capacity record, the sharing flag, and the `pool`
command round-trip through the REAL peer (bare + release_peer/main.js).
"""
import json
import os
import subprocess

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PEER = os.path.join(ROOT, "release_peer")
BARE = os.path.join(PEER, "node_modules", "bare-runtime-win32-x64", "bin", "bare.exe")


def test_capacity_reports_this_machine():
    from pool import capacity

    data = capacity()
    assert data["cores"] > 0
    assert data["ramMb"] > 0
    # The bundled engine is the pool's default contribution.
    assert data["engine"] == "llamacpp"
    assert isinstance(data["models"], list)
    # Names only: nothing that looks like a path with a drive letter.
    assert all("/" not in m or not m.startswith("/") for m in data["models"])
    gpu = data["gpu"]
    assert gpu is None or (isinstance(gpu, dict) and "name" in gpu)


def test_sharing_flag_round_trips_in_the_ai_config(tmp_path, monkeypatch):
    import pool

    config = tmp_path / "config.json"
    config.write_text('{"API_PORT": "8000"}', encoding="utf-8")
    monkeypatch.setattr(pool, "_config_path", lambda: str(config))

    assert pool.enabled() is True              # announces by default
    pool.set_enabled(False)
    assert pool.enabled() is False
    pool.set_enabled(True)
    assert pool.enabled() is True
    # Unrelated keys survive the toggle.
    assert json.loads(config.read_text(encoding="utf-8"))["API_PORT"] == "8000"


@pytest.mark.skipif(not os.path.isfile(BARE),
                    reason="bundled bare runtime not installed")
def test_pool_command_announces_capacity_and_reports_totals(tmp_path):
    """One daemon, one `pool` command: the ack carries this machine's record."""
    root = str(tmp_path / "peer")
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
    try:
        deadline = 60.0
        import socket
        import time
        waited = 0.0
        while not os.path.isfile(control) and waited < deadline:
            time.sleep(0.2)
            waited += 0.2
        assert os.path.isfile(control), "the updater never wrote control.json"
        info = json.loads(open(control, encoding="utf-8").read())

        from pool import capacity
        sock = socket.create_connection(("127.0.0.1", int(info["port"])), timeout=15)
        stream = sock.makefile("rwb")

        def ask(payload):
            payload = dict(payload)
            payload["token"] = info.get("token")
            stream.write((json.dumps(payload) + "\n").encode())
            stream.flush()
            while True:
                line = stream.readline()
                assert line, "the peer closed the control socket"
                answer = json.loads(line.decode())
                if answer.get("id") == payload["id"]:
                    return answer

        try:
            assert json.loads(stream.readline().decode())["event"] == "hello"
            answer = ask({"id": 1, "cmd": "pool", "enabled": True,
                          "capacity": capacity()})
            assert answer.get("ok"), answer
            snapshot = answer.get("pool") or {}
            assert snapshot.get("enabled") is True
            # Self is announced: this machine is the first pool member.
            mine = snapshot.get("self") or {}
            assert mine.get("key"), snapshot
            assert int(mine.get("cores") or 0) == capacity()["cores"]
            totals = snapshot.get("totals") or {}
            assert int(totals.get("machines") or 0) == 1
            assert int(totals.get("cores") or 0) >= int(mine.get("cores") or 0)

            # And status carries the same snapshot (the dialog reads it).
            status = ask({"id": 2, "cmd": "status"})
            assert (status.get("pool") or {}).get("enabled") is True

            # Idempotent: the app re-sends this at launch and on every toggle.
            again = ask({"id": 3, "cmd": "pool", "enabled": True,
                         "capacity": capacity()})
            assert again.get("ok"), again
            assert (again.get("pool") or {}).get("self") is not None
            # ...and switching sharing off drops the announcement.
            off = ask({"id": 4, "cmd": "pool", "enabled": False})
            assert (off.get("pool") or {}).get("enabled") is False
            assert int((off.get("pool") or {}).get("totals", {})
                       .get("machines") or 0) == 0
        finally:
            stream.close()
            sock.close()
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=10)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=10)
