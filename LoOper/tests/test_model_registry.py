"""The decentralized model registry, app side: sanitising, indexing, the wire.

Three layers, each with the cheapest proof that works (same shape as
test_chain_library.py):

  * the publish gate - only .gguf files under AI/models may be registered,
    quant/family are derived from the file name;
  * the local index - refresh upserts the daemon's records, search ranks
    lexically, fetch never overwrites and skips what is already on disk;
  * the daemon round-trip - models_publish/models_list/models_fetch/
    models_delete through the REAL peer (bare + release_peer/main.js),
    spoken by the real DaemonClient, so the control vocabulary is proven
    end to end (skipped when the bundled bare runtime is missing).
"""
import base64
import hashlib
import json
import os
import subprocess
import time

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PEER = os.path.join(ROOT, "release_peer")
BARE = os.path.join(PEER, "node_modules", "bare-runtime-win32-x64", "bin",
                    "bare.exe")


# ------------------------------------------------------------------ fixtures

@pytest.fixture
def index_db(tmp_path, monkeypatch):
    """A private index database per test, with the process-wide connection
    reset around it (the module keeps one open; sqlite would hold the temp
    file and Windows would refuse to delete it)."""
    import model_registry
    old = model_registry._INDEX_CONN
    model_registry._INDEX_CONN = None
    model_registry._INDEX_PATH = ""
    monkeypatch.setattr(model_registry, "_db_path",
                        lambda: str(tmp_path / "model_registry.db"))
    models_dir = tmp_path / "models"
    models_dir.mkdir()
    monkeypatch.setattr(model_registry, "_models_dir", lambda: str(models_dir))
    # local_models() scans through AI.config_loader.llamacpp_models: point
    # that scan at the fake models dir too (same shape as the real one).
    import AI.config_loader as _cl

    def _scan():
        found = []
        for walk_root, _dirs, files in os.walk(str(models_dir)):
            for name in files:
                if name.endswith(".gguf") and "mmproj" not in name.lower():
                    rel = os.path.relpath(os.path.join(walk_root, name),
                                          str(models_dir))
                    found.append(rel.replace("\\", "/"))
        return sorted(found)

    monkeypatch.setattr(_cl, "llamacpp_models", _scan)
    yield tmp_path
    conn = model_registry._INDEX_CONN
    model_registry._INDEX_CONN = None
    model_registry._INDEX_PATH = ""
    if conn is not None:
        try:
            conn.close()
        except Exception:
            pass
    if old is not None and old is not conn:
        try:
            old.close()
        except Exception:
            pass
    return tmp_path


def write_model(tmp_path, rel, size=64):
    """A fake GGUF under the (monkeypatched) models dir."""
    import model_registry
    path = os.path.join(str(model_registry._models_dir()), rel)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as fh:
        fh.write(b"gguf" + bytes(size))
    return path


# ------------------------------------------------------------------ config

def test_registry_flag_round_trips_in_the_ai_config(tmp_path, monkeypatch):
    import model_registry

    config = tmp_path / "config.json"
    config.write_text('{"API_PORT": "8000"}', encoding="utf-8")
    monkeypatch.setattr(model_registry, "_config_path", lambda: str(config))

    assert model_registry.enabled() is True        # on by default
    model_registry.set_enabled(False)
    assert model_registry.enabled() is False
    model_registry.set_enabled(True)
    assert model_registry.enabled() is True
    # Unrelated keys survive the toggle.
    assert json.loads(config.read_text(encoding="utf-8"))["API_PORT"] == "8000"


# ------------------------------------------------------------------ naming

def test_quant_and_family_come_from_the_file_name():
    import model_registry

    assert model_registry.quant_of("LFM2.5-VL-450M-Q8_0.gguf") == "Q8_0"
    assert model_registry.quant_of("laya_english_ud_q4_k_m.gguf") == "Q4_K_M"
    assert model_registry.quant_of("ggml-model-i2_s.gguf") == "I2_S"
    assert model_registry.quant_of("plain-model.gguf") == ""

    assert model_registry.family_of("embeddinggemma-300M-Q8_0.gguf") \
        == "embedding"
    assert model_registry.family_of("LFM2.5-VL-450M-Q8_0.gguf") == "vision"
    assert model_registry.family_of("LocateAnything-3B-Q8_0.gguf") \
        == "grounding"
    assert model_registry.family_of("laya_english_q8_0.gguf") == "decision"
    assert model_registry.family_of("llama-3.2-3b-instruct-q8_0.gguf") \
        == "llm"


# ------------------------------------------------------------------ publish

class FakePeer:
    """The control surface the registry uses, answering from local files."""

    def __init__(self, tmp_path):
        self.tmp = tmp_path
        self.published = []
        self.fetched = []
        self.deleted = []
        self.list_records = []

    def models_publish(self, path, name="", description="", quant="",
                       family=""):
        self.published.append((path, name, description, quant, family))
        with open(path, "rb") as fh:
            raw = fh.read()
        sha = hashlib.sha256(raw).hexdigest()
        payload = {"format": "arrow-model/1", "name": name,
                   "description": description, "quant": quant,
                   "family": family, "sha256": sha, "size": len(raw),
                   "publishedAt": 1000}
        envelope = {
            "format": "arrow-model/1",
            "payload": base64.b64encode(
                json.dumps(payload).encode("utf-8")).decode("ascii"),
            "signer": "a" * 64,
            "signature": "b" * 128,
        }
        return {"ok": True, "record": envelope}

    def models_list(self):
        return {"ok": True,
                "registry": {"count": len(self.list_records), "mine": 0,
                             "dir": ""},
                "records": self.list_records}

    def models_fetch(self, sha256, size, dest=""):
        self.fetched.append((sha256, size, dest))
        with open(dest, "wb") as fh:
            fh.write(b"gguf" + bytes(size))
        return {"ok": True, "path": dest, "sha256": sha256, "size": size}

    def models_delete(self, sha256):
        self.deleted.append(sha256)
        return {"ok": True}


def _fake_peer(tmp_path, monkeypatch):
    import model_registry
    peer = FakePeer(tmp_path)
    monkeypatch.setattr(model_registry, "_peer", lambda: peer)
    return peer


def test_publish_rejects_anything_that_is_not_a_model_file(index_db,
                                                           monkeypatch):
    import model_registry
    _fake_peer(index_db, monkeypatch)

    outside = index_db / "outside.gguf"
    outside.write_bytes(b"gguf")
    with pytest.raises(model_registry.ModelRegistryError):
        model_registry.publish(str(outside))       # outside AI/models
    # A path traversal inside the name can never escape AI/models.
    with pytest.raises(model_registry.ModelRegistryError):
        model_registry.publish("../evil.gguf")
    with pytest.raises(model_registry.ModelRegistryError):
        model_registry.publish("notes.txt")        # not a .gguf
    with pytest.raises(model_registry.ModelRegistryError):
        model_registry.publish("nope.gguf")        # does not exist


def test_publish_seeds_a_local_model_in_place(index_db, monkeypatch):
    import model_registry
    peer = _fake_peer(index_db, monkeypatch)
    path = write_model(index_db, "BitNet-b1.58-2B-4T/ggml-model-i2_s.gguf")

    answer = model_registry.publish(path)
    assert answer["ok"]
    sent_path, name, _desc, quant, family = peer.published[0]
    # The daemon hashes IN PLACE: the exact file the user holds travels.
    assert os.path.normpath(sent_path) == os.path.normpath(path)
    assert name == "BitNet-b1.58-2B-4T/ggml-model-i2_s.gguf"
    assert quant == "I2_S"
    assert family == "llm"
    assert answer["sha256"] == hashlib.sha256(
        open(path, "rb").read()).hexdigest()
    # The record is indexed as mine and held (this machine seeds it).
    record = model_registry.records()[0]
    assert record["mine"] is True and record["held"] is True
    assert record["name"] == name


def test_publish_all_seeds_only_what_is_not_served_yet(index_db, monkeypatch):
    import model_registry
    peer = _fake_peer(index_db, monkeypatch)
    # Distinct contents: the registry is keyed by sha256, and two files
    # with the same bytes are ONE model, not two.
    write_model(index_db, "a.gguf", size=64)
    write_model(index_db, "b.gguf", size=80)

    first = model_registry.publish_all()
    assert len(first["published"]) == 2
    assert len(peer.published) == 2

    # Second pass: both are seeded now - nothing publishes again.
    second = model_registry.publish_all()
    assert second["published"] == []
    assert len(second["skipped"]) == 2
    assert len(peer.published) == 2


# ------------------------------------------------------------------ refresh

def _record_entry(name, size, sha, mine=False, held=False, quant="",
                  family="", at=1000):
    payload = {"format": "arrow-model/1", "name": name,
               "description": "", "quant": quant, "family": family,
               "sha256": sha, "size": size, "publishedAt": at}
    return {
        "envelope": {
            "format": "arrow-model/1",
            "payload": base64.b64encode(
                json.dumps(payload).encode("utf-8")).decode("ascii"),
            "signer": "a" * 64 if mine else "c" * 64,
            "signature": "b" * 128,
        },
        "payload": payload,
        "mine": mine,
        "held": held,
    }


def test_refresh_indexes_the_daemon_records(index_db, monkeypatch):
    import model_registry
    peer = _fake_peer(index_db, monkeypatch)
    peer.list_records = [
        _record_entry("LFM2.5-VL-450M-Q8_0.gguf", 500, "d" * 64,
                      quant="Q8_0", family="vision"),
        _record_entry("embeddinggemma-300M-Q8_0.gguf", 300, "e" * 64,
                      mine=True, held=True),
    ]
    records = model_registry.refresh()
    assert len(records) == 2
    indexed = {r["sha256"]: r for r in model_registry.records()}
    assert indexed["d" * 64]["family"] == "vision"
    assert indexed["e" * 64]["mine"] is True and indexed["e" * 64]["held"] \
        is True


def test_search_ranks_lexically(index_db, monkeypatch):
    import model_registry
    _fake_peer(index_db, monkeypatch)
    model_registry._upsert({
        "sha256": "1" * 64, "name": "LFM2.5-VL-450M-Q8_0.gguf",
        "description": "vision language model", "quant": "Q8_0",
        "family": "vision", "author": "", "size": 500, "app": "arrow",
        "platform": "windows", "arch": "x64", "version": "1.0.0",
        "published_at": 2, "mine": False,
    })
    model_registry._upsert({
        "sha256": "2" * 64, "name": "llama-3.2-3b-instruct-q8_0.gguf",
        "description": "text generation", "quant": "Q8_0", "family": "llm",
        "author": "", "size": 3000, "app": "arrow", "platform": "windows",
        "arch": "x64", "version": "1.0.0", "published_at": 1, "mine": False,
    })
    results = model_registry.search("vision", k=2)
    assert results[0]["sha256"] == "1" * 64
    # An empty query browses: newest first.
    assert [r["sha256"] for r in model_registry.search("", k=2)] == \
        ["1" * 64, "2" * 64]


# ------------------------------------------------------------------ fetch

def test_fetch_never_overwrites_and_skips_what_is_on_disk(index_db,
                                                          monkeypatch):
    import model_registry
    peer = _fake_peer(index_db, monkeypatch)
    model_registry._upsert({
        "sha256": "9" * 64, "name": "Qwen3.6-35B.gguf",
        "description": "", "quant": "", "family": "llm", "author": "",
        "size": 68, "app": "arrow", "platform": "windows", "arch": "x64",
        "version": "1.0.0", "published_at": 1, "mine": False,
    })

    answer = model_registry.fetch("9" * 64)
    assert answer["ok"] and answer["already"] is False
    assert answer["path"].endswith("Qwen3.6-35B.gguf")
    assert peer.fetched == [("9" * 64, 68, answer["path"])]
    assert model_registry.records()[0]["installed"] is True

    # Same name on disk again: -2 suffix, the wire runs once more.
    again = model_registry.fetch("9" * 64)
    assert again["path"].endswith("Qwen3.6-35B-2.gguf")

    # A file with the SAME name and size is already the model: no wire.
    write_model(index_db, "Qwen3.6-35B.gguf", size=64)   # 4 + 64 = 68 bytes
    before = len(peer.fetched)
    third = model_registry.fetch("9" * 64)
    assert third["already"] is True
    assert len(peer.fetched) == before


def test_fetch_of_an_unknown_record_says_so(index_db, monkeypatch):
    import model_registry
    _fake_peer(index_db, monkeypatch)
    with pytest.raises(model_registry.ModelRegistryError) as excinfo:
        model_registry.fetch("0" * 64)
    assert "unknown model" in str(excinfo.value)


def test_fetch_rejects_a_record_that_escapes_the_models_dir(index_db,
                                                            monkeypatch):
    import model_registry
    _fake_peer(index_db, monkeypatch)
    model_registry._upsert({
        "sha256": "8" * 64, "name": "../../evil.gguf", "description": "",
        "quant": "", "family": "", "author": "", "size": 10,
        "app": "arrow", "platform": "windows", "arch": "x64",
        "version": "1.0.0", "published_at": 1, "mine": False,
    })
    with pytest.raises(model_registry.ModelRegistryError):
        model_registry.fetch("8" * 64)


# ------------------------------------------------------------------ withdraw

def test_withdraw_deletes_the_record_but_keeps_the_file(index_db,
                                                        monkeypatch):
    import model_registry
    peer = _fake_peer(index_db, monkeypatch)
    path = write_model(index_db, "mine.gguf")
    model_registry.publish(path)
    sha = model_registry.records()[0]["sha256"]

    model_registry.remove(sha)
    assert peer.deleted == [sha]
    assert model_registry.records() == []
    assert os.path.isfile(path)     # the user's model file is not the
                                    # registry's to delete


# ------------------------------------------------------------- packaging

def test_the_frozen_app_hidden_imports_the_model_registry_module():
    """model_registry.py is imported lazily (the Model Distribution tab), so
    the frozen app ships it only when the spec names it explicitly - the
    same contract test_build_bundles_pool.py guards for the pool."""
    spec_path = os.path.join(os.path.dirname(ROOT), "build_pipeline",
                             "LoOperApp.spec")
    assert os.path.isfile(spec_path), spec_path
    spec = open(spec_path, encoding="utf-8").read()
    hidden = spec.split("hiddenimports = [", 1)[1].split("]", 1)[0]
    entries = [line.strip().strip(",").strip("'\"")
               for line in hidden.splitlines() if line.strip().startswith("'")]
    assert "model_registry" in entries, entries


# ------------------------------------------------------- daemon round-trip

def _start_daemon(tmp_path):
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
    deadline = time.time() + 60.0
    while not os.path.isfile(control) and time.time() < deadline:
        time.sleep(0.2)
        if proc.poll() is not None:
            pytest.fail("the daemon died before writing control.json")
    assert os.path.isfile(control), "the daemon never wrote control.json"
    info = json.loads(open(control, encoding="utf-8").read())
    return proc, info


@pytest.mark.skipif(not os.path.isfile(BARE),
                    reason="bundled bare runtime not installed")
def test_model_commands_round_trip_through_the_real_daemon(tmp_path):
    """One daemon, the four model commands, spoken by the real DaemonClient.

    This proves the WIRE only - no embedder starts, no index is touched.
    """
    from updater import DaemonClient

    proc, info = _start_daemon(tmp_path)
    client = None
    try:
        client = DaemonClient(info)
        model_file = tmp_path / "round-trip.gguf"
        model_file.write_bytes(b"gguf" + os.urandom(4096))
        raw = model_file.read_bytes()

        # Publish: the answer carries the signed record; the file was
        # hashed IN PLACE (the daemon keeps no copy for it to have taken).
        answer = client.models_publish(str(model_file),
                                       name="round-trip.gguf",
                                       description="a model for the wire",
                                       quant="Q8_0", family="llm")
        assert answer.get("ok"), answer
        record = answer["record"]
        assert record["format"] == "arrow-model/1"
        payload = json.loads(base64.b64decode(record["payload"]))
        sha = payload["sha256"]
        assert sha == hashlib.sha256(raw).hexdigest()
        assert payload["size"] == len(raw)
        assert payload["name"] == "round-trip.gguf"
        assert payload["quant"] == "Q8_0"
        assert record["signature"]

        # List: the record is there, MINE, and HELD (in-place seeding).
        listing = client.models_list()
        assert listing.get("ok"), listing
        entries = listing["records"]
        assert len(entries) == 1
        assert entries[0]["mine"] is True
        assert entries[0]["held"] is True
        assert entries[0]["payload"]["name"] == "round-trip.gguf"
        assert listing["registry"]["count"] == 1

        # Fetch: the daemon serves the in-place source, bytes intact.
        fetched = client.models_fetch(sha, payload["size"],
                                      dest=str(tmp_path / "pulled.gguf"))
        assert fetched.get("ok"), fetched
        assert open(fetched["path"], "rb").read() == raw

        # Withdraw: only the author may, and the record disappears.
        client.models_delete(sha)
        assert client.models_list()["registry"]["count"] == 0

        # Status carries the registry snapshot (the UI reads it).
        status = client.status()
        assert isinstance(status.get("registry"), dict)
        assert status["registry"]["count"] == 0
    finally:
        if client is not None:
            client.close()
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=10)