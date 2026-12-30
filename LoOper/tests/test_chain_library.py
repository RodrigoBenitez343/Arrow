"""The public chain library, app side: sanitising, indexing, and the wire.

Three layers are covered here, each with the cheapest proof that works:

  * the sanitiser - absolute-path chain references are a hard reject,
    credential-looking fields are masked, relative references only warn;
  * the embedding index - vectors are keyed by model identity, ranking is
    cosine with a lexical fallback, and a model swap re-indexes instead of
    mixing vector spaces (the AI/context_index.py contract);
  * the daemon round-trip - chains_publish/chains_list/chains_fetch/
    chains_delete through the REAL peer (bare + release_peer/main.js), spoken
    by the real DaemonClient, so the control vocabulary is proven end to end.

The daemon tests skip when the bundled bare runtime is missing (a checkout
without node_modules cannot exercise the peer at all), same as the pool tests.
"""
import base64
import json
import os
import subprocess
import time

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PEER = os.path.join(ROOT, "release_peer")
BARE = os.path.join(PEER, "node_modules", "bare-runtime-win32-x64", "bin", "bare.exe")


# ------------------------------------------------------------------ fixtures

@pytest.fixture
def index_db(tmp_path, monkeypatch):
    """A private index database per test, with the process-wide connection
    reset around it (the module keeps one open; sqlite would hold the temp
    file and Windows would refuse to delete it)."""
    import chain_library
    old = chain_library._INDEX_CONN
    chain_library._INDEX_CONN = None
    chain_library._INDEX_PATH = ""
    monkeypatch.setattr(chain_library, "_db_path",
                        lambda: str(tmp_path / "chain_library.db"))
    yield tmp_path / "chain_library.db"
    conn = chain_library._INDEX_CONN
    chain_library._INDEX_CONN = None
    chain_library._INDEX_PATH = ""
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


def write_chain(path, data):
    path.write_text(json.dumps(data, indent=1), encoding="utf-8")
    return str(path)


# ------------------------------------------------------------------ config

def test_library_flag_round_trips_in_the_ai_config(tmp_path, monkeypatch):
    import chain_library

    config = tmp_path / "config.json"
    config.write_text('{"API_PORT": "8000"}', encoding="utf-8")
    monkeypatch.setattr(chain_library, "_config_path", lambda: str(config))

    assert chain_library.enabled() is True        # on by default
    chain_library.set_enabled(False)
    assert chain_library.enabled() is False
    chain_library.set_enabled(True)
    assert chain_library.enabled() is True
    # Unrelated keys survive the toggle.
    assert json.loads(config.read_text(encoding="utf-8"))["API_PORT"] == "8000"


# ------------------------------------------------------------------ sanitise

def test_preview_rejects_absolute_chain_references(tmp_path):
    import chain_library

    chain = write_chain(tmp_path / "c.json", {
        "description": "uses another chain",
        "chain_file_path": r"D:\Arrow\LoOper\chains\other.json",
    })
    report = chain_library.preview(chain)
    assert report["ok"] is False
    assert report["rejected"] == [
        ("chain_file_path", r"D:\Arrow\LoOper\chains\other.json")]

    with pytest.raises(chain_library.ChainLibraryError) as excinfo:
        chain_library._sanitize(chain)
    assert "absolute path" in str(excinfo.value)


def test_preview_warns_on_relative_references_and_masks_secrets(tmp_path):
    import chain_library

    chain = write_chain(tmp_path / "c.json", {
        "description": "d",
        "sub_chain_path": "helper.json",
        "form_filler_nodes": [{"password": "hunter2", "user": "bob",
                               "tokenizer": "keep-me", "api_key": "sk-x"}],
    })
    report = chain_library.preview(chain)
    assert report["ok"] is True                    # relative only warns
    assert report["warnings"] == [("sub_chain_path", "helper.json")]
    # Credential-looking fields are named for the diff preview...
    assert set(report["masked"]) == {"form_filler_nodes[].password",
                                     "form_filler_nodes[].api_key"}
    # ...and "tokenizer" is NOT a credential (segment matching, not substring).
    assert "form_filler_nodes[].tokenizer" not in report["masked"]

    cleaned, _ = chain_library._sanitize(chain)
    filler = cleaned["form_filler_nodes"][0]
    assert filler["password"] == ""
    assert filler["api_key"] == ""
    assert filler["user"] == "bob"
    assert filler["tokenizer"] == "keep-me"
    # The relative reference survives: the user was warned, not blocked.
    assert cleaned["sub_chain_path"] == "helper.json"


def test_preview_reports_unreadable_files(tmp_path):
    import chain_library

    bad = tmp_path / "bad.json"
    bad.write_text("{not json", encoding="utf-8")
    report = chain_library.preview(str(bad))
    assert report["ok"] is False
    assert "unreadable" in report["error"]

    listy = tmp_path / "list.json"
    listy.write_text("[1, 2]", encoding="utf-8")
    assert chain_library.preview(str(listy))["ok"] is False


# ------------------------------------------------------------------ index

_VOCAB = ('weather', 'fetch', 'daily', 'train', 'book', 'ticket', 'inbox',
          'summarise', 'email', 'invoice', 'parse', 'finance')


def _fake_embedder(monkeypatch):
    """A deterministic stand-in for the llama.cpp embedding server.

    A hash of the text would give every vector an independent direction and
    make ranking assertions meaningless; a bag-of-words over a fixed
    vocabulary makes "similar text, similar vector" true, which is what the
    index plumbing (model keying, cosine ranking, re-index on swap) is tested
    against - the embedding QUALITY is the model's job, not this module's.
    """
    import re as _re

    import chain_library

    def fake(texts):
        out = []
        for text in texts:
            tokens = set(_re.split(r'[^a-z0-9]+', str(text).lower()))
            vec = [1.0 if word in tokens else 0.0 for word in _VOCAB]
            norm = sum(x * x for x in vec) ** 0.5 or 1.0
            out.append([x / norm for x in vec])
        return out

    monkeypatch.setattr(chain_library, "_embed", fake)
    return fake


def test_vectors_are_keyed_by_model_and_cosine_ranks(tmp_path, index_db,
                                                     monkeypatch):
    import chain_library

    _fake_embedder(monkeypatch)
    rows = [
        ("a" * 64, "weather fetcher", "fetch the weather daily", ["weather"], 100),
        ("b" * 64, "train booker", "book a train ticket", [], 200),
        ("c" * 64, "inbox summariser", "summarise my inbox", [], 300),
    ]
    for sha, name, desc, tags, at in rows:
        chain_library._upsert({
            "sha256": sha, "name": name, "description": desc, "tags": tags,
            "author": "x" * 64, "size": 100, "app": "arrow",
            "platform": "windows", "arch": "x64", "version": "1.0.0",
            "published_at": at, "mine": False,
        })
    assert chain_library._index_vectors() == 3

    # The query about weather must rank the weather chain first.
    results = chain_library.search("fetch the weather", k=3)
    assert results[0]["sha256"] == "a" * 64
    assert results[0]["score"] > results[1]["score"]

    # An empty query browses: newest first.
    browse = chain_library.search("", k=2)
    assert [r["sha256"] for r in browse] == ["c" * 64, "b" * 64]


def test_a_model_swap_reindexes_instead_of_mixing_spaces(tmp_path, index_db,
                                                         monkeypatch):
    import chain_library

    _fake_embedder(monkeypatch)
    chain_library._upsert({
        "sha256": "d" * 64, "name": "n", "description": "d", "tags": [],
        "author": "", "size": 10, "app": "arrow", "platform": "windows",
        "arch": "x64", "version": "1.0.0", "published_at": 1, "mine": False,
    })
    assert chain_library._index_vectors() == 1

    # A different embedding model is a different vector space: the stored
    # vector must not be compared against the new model's query.
    monkeypatch.setattr(chain_library, "_model_id", lambda: "llama.cpp:other.gguf")
    results = chain_library.search("d", k=1)
    # No vector for the new model yet -> lexical fallback, never a mix.
    assert results and results[0]["sha256"] == "d" * 64
    assert chain_library._index_missing("llama.cpp:other.gguf")

    # Back to the original model: its vector is still there, not re-embedded.
    monkeypatch.setattr(chain_library, "_model_id",
                        lambda: "llama.cpp:embeddinggemma-300M-Q8_0.gguf")
    assert chain_library._index_vectors() == 0


def test_lexical_fallback_ranks_when_no_embedder_answers(tmp_path, index_db,
                                                         monkeypatch):
    import chain_library

    monkeypatch.setattr(chain_library, "_embed", lambda texts: None)
    chain_library._upsert({
        "sha256": "e" * 64, "name": "invoice parser",
        "description": "parse invoices from email", "tags": ["finance"],
        "author": "", "size": 10, "app": "arrow", "platform": "windows",
        "arch": "x64", "version": "1.0.0", "published_at": 1, "mine": False,
    })
    chain_library._upsert({
        "sha256": "f" * 64, "name": "weather", "description": "sunshine",
        "tags": [], "author": "", "size": 10, "app": "arrow",
        "platform": "windows", "arch": "x64", "version": "1.0.0",
        "published_at": 2, "mine": False,
    })
    results = chain_library.search("parse invoices", k=2)
    assert results[0]["sha256"] == "e" * 64


# ------------------------------------------------------------------ install

def _fake_ws_root(tmp_path):
    """A workspaces root with one active workspace, mirroring the real layout."""
    root = tmp_path / "workspaces"
    slug_dir = root / "job-hunt"
    (slug_dir / "chains").mkdir(parents=True)
    (slug_dir / "workspace.json").write_text(json.dumps({
        "version": 1, "slug": "job-hunt", "name": "Job hunt"}), encoding="utf-8")
    (root / "index.json").write_text(
        json.dumps({"active": "job-hunt", "migrated": True}), encoding="utf-8")
    return str(root)


class FakePeer:
    """The control surface install() uses, answering from a local file."""

    def __init__(self, tmp_path):
        self.tmp = tmp_path
        self.fetched = []

    def chains_fetch(self, sha256, size):
        self.fetched.append((sha256, size))
        payload = {"description": "installed chain", "sequences": []}
        dest = self.tmp / ("fetched-%s.json" % sha256[:8])
        dest.write_text(json.dumps(payload), encoding="utf-8")
        return {"ok": True, "path": str(dest), "sha256": sha256, "size": size}


def test_install_writes_into_the_workspace_without_overwriting(tmp_path,
                                                               index_db,
                                                               monkeypatch):
    import chain_library

    ws_root = _fake_ws_root(tmp_path)
    monkeypatch.setattr(chain_library, "_workspaces_root", lambda: ws_root)
    peer = FakePeer(tmp_path)
    monkeypatch.setattr(chain_library, "_peer", lambda: peer)
    chain_library._upsert({
        "sha256": "9" * 64, "name": "Job hunt helper", "description": "",
        "tags": [], "author": "", "size": 42, "app": "arrow",
        "platform": "windows", "arch": "x64", "version": "1.0.0",
        "published_at": 1, "mine": False,
    })

    answer = chain_library.install("9" * 64)
    assert answer["ok"]
    assert os.path.isfile(answer["path"])
    # Spaces survive the name sanitiser (only Windows-illegal characters go);
    # the file is named after the record, exactly as the author called it.
    assert answer["path"].endswith(os.path.join("chains", "Job hunt helper.json"))
    assert json.loads(open(answer["path"], encoding="utf-8").read())["description"] \
        == "installed chain"
    assert peer.fetched == [("9" * 64, 42)]
    # The record is now marked installed (the UI greys the button out).
    assert chain_library.records()[0]["installed"] is True

    # A second install of the same chain never overwrites: it gets -2.
    again = chain_library.install("9" * 64)
    assert again["path"].endswith("Job hunt helper-2.json")
    assert os.path.isfile(answer["path"])


def test_install_of_an_unknown_record_says_so(tmp_path, index_db, monkeypatch):
    import chain_library

    monkeypatch.setattr(chain_library, "_workspaces_root", lambda: _fake_ws_root(tmp_path))
    monkeypatch.setattr(chain_library, "_peer", lambda: FakePeer(tmp_path))
    with pytest.raises(chain_library.ChainLibraryError) as excinfo:
        chain_library.install("0" * 64)
    assert "unknown chain" in str(excinfo.value)


# ------------------------------------------------------------- packaging

def test_the_frozen_app_hidden_imports_the_chain_library_module():
    """chain_library.py is imported lazily (the library tab, the chain context
    menu), so the frozen app ships it only when the spec names it explicitly -
    the same contract test_build_bundles_pool.py guards for the pool, and the
    same silent omission when it is forgotten: a Public tab that can never
    publish, search or install anything."""
    spec_path = os.path.join(os.path.dirname(ROOT), "build_pipeline",
                             "LoOperApp.spec")
    assert os.path.isfile(spec_path), spec_path
    spec = open(spec_path, encoding="utf-8").read()
    hidden = spec.split("hiddenimports = [", 1)[1].split("]", 1)[0]
    entries = [line.strip().strip(",").strip("'\"")
               for line in hidden.splitlines() if line.strip().startswith("'")]
    assert "chain_library" in entries, entries
    # A hidden import only resolves through pathex: LoOper/ has to stay there.
    assert "pathex = [base_dir, looper_dir," in spec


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
def test_chain_commands_round_trip_through_the_real_daemon(tmp_path):
    """One daemon, the four chain commands, spoken by the real DaemonClient.

    This proves the WIRE only - no embedder starts, no index is touched.
    """
    from updater import DaemonClient

    proc, info = _start_daemon(tmp_path)
    client = None
    try:
        client = DaemonClient(info)
        chain_file = write_chain(tmp_path / "publish-me.json", {
            "description": "a chain for the round trip", "sequences": []})
        raw = open(chain_file, "rb").read()

        # Publish: the answer carries the signed record.
        answer = client.chains_publish(chain_file, name="round-trip",
                                       description="a chain for the round trip",
                                       tags=["test"])
        assert answer.get("ok"), answer
        record = answer["record"]
        assert record["format"] == "arrow-chain/1"
        payload = json.loads(base64.b64decode(record["payload"]))
        sha = payload["sha256"]
        import hashlib
        assert sha == hashlib.sha256(raw).hexdigest()
        assert payload["size"] == len(raw)
        assert payload["name"] == "round-trip"
        assert record["signature"]

        # List: the record is there, and it is MINE (this peer signed it).
        listing = client.chains_list()
        assert listing.get("ok"), listing
        entries = listing["records"]
        assert len(entries) == 1
        assert entries[0]["mine"] is True
        assert entries[0]["payload"]["name"] == "round-trip"
        assert listing["library"]["count"] == 1

        # Fetch: the daemon already holds the bytes, so it answers locally.
        fetched = client.chains_fetch(sha, payload["size"])
        assert fetched.get("ok"), fetched
        assert open(fetched["path"], "rb").read() == raw

        # Publish the same content again: same sha256, still one record.
        client.chains_publish(chain_file, name="round-trip")
        assert client.chains_list()["library"]["count"] == 1

        # Withdraw: only the author may, and the record disappears.
        client.chains_delete(sha)
        assert client.chains_list()["library"]["count"] == 0

        # Status carries the library snapshot (the UI reads it).
        status = client.status()
        assert isinstance(status.get("library"), dict)
        assert status["library"]["count"] == 0
    finally:
        if client is not None:
            client.close()
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=10)