"""The build CLI ships the compute pool - JS tree, Python glue and MSI payload.

Three places decide whether the feature reaches a user, and each one is a
silent omission when it forgets:

  * ``build_updater.py`` copies ``release_peer`` for the standalone updater,
  * ``LoOperApp.spec`` decides what goes into the frozen app (a lazy import
    such as ``pool.py`` is only there when it is a hidden import),
  * ``generate_wxs.py`` refuses to write an installer whose payload is
    incomplete.

No build runs here: this is the fast guard that fails before a 15 GB rebuild
would have failed after it.
"""
import importlib.util
import os
import re

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
PIPELINE = os.path.join(ROOT, "build_pipeline")
PEER = os.path.join(ROOT, "LoOper", "release_peer")


def _read(name):
    with open(os.path.join(PIPELINE, name), "r", encoding="utf-8") as fh:
        return fh.read()


def _load_build_updater():
    path = os.path.join(PIPELINE, "build_updater.py")
    spec = importlib.util.spec_from_file_location("build_updater_probe", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)   # definitions only: main() is guarded
    return module


def test_the_pool_sources_are_in_the_tree_the_builder_copies():
    assert os.path.isfile(os.path.join(PEER, "main.js"))
    assert os.path.isfile(os.path.join(PEER, "lib", "pool.js"))
    assert os.path.isfile(os.path.join(PEER, "lib", "peer.js"))
    assert os.path.isfile(os.path.join(ROOT, "LoOper", "pool.py"))


def test_the_updater_build_ships_the_whole_lib_tree():
    build = _load_build_updater()
    # lib/ carries pool.js, peer.js and main.js's requires; a narrowed list
    # would drop the pool channel from the standalone updater.
    assert build.SOURCE_DIRS == ["lib"]
    assert "main.js" in build.SOURCES
    # The preflight must say so instead of building a poolless updater.
    text = _read("build_updater.py")
    assert '"pool.js"' in text
    # Test files are not shipped: they need node:test, which bare lacks.
    assert "*.test.js" in text


def test_the_frozen_app_hidden_imports_the_pool_module():
    spec = _read("LoOperApp.spec")
    hidden = spec.split("hiddenimports = [", 1)[1].split("]", 1)[0]
    entries = [line.strip().strip(",").strip("'\"")
               for line in hidden.splitlines() if line.strip().startswith("'")]
    # pool.py is imported lazily (updater.py, ai_settings_dialog.py), so it
    # needs the explicit entry.
    assert "pool" in entries, entries
    # A hidden import only resolves through pathex: LoOper/ has to stay there.
    assert "pathex = [base_dir, looper_dir," in spec
    # And the peer tree itself rides into _internal/release_peer.
    assert "_add_tree(_release_peer_dir, 'release_peer')" in spec
    assert os.path.isdir(os.path.join(PEER, "node_modules"))


def test_the_installer_refuses_a_payload_without_the_pool():
    text = _read("generate_wxs.py")
    gate = re.search(r"pool_js = os\.path\.join\(([^)]*)\)", text)
    assert gate, "the installer payload gate does not name lib/pool.js"
    assert '"lib"' in gate.group(1) and '"pool.js"' in gate.group(1)
    # ...and it is one of the paths whose absence aborts the MSI.
    assert "if not os.path.exists(p)\n               for p in (updater_exe, updater_js, pool_js)" \
        in text or "updater_exe, updater_js, pool_js" in text
    # build_msi.ps1 has its own required-payload map before WiX runs.
    ps1 = open(os.path.join(PIPELINE, "build_msi.ps1"), encoding="utf-8").read()
    assert "_internal\\release_peer\\lib\\pool.js" in ps1


def test_the_frozen_app_finds_the_peer_tree_beside_the_exe():
    text = open(os.path.join(ROOT, "LoOper", "updater.py"),
                encoding="utf-8").read()
    assert 'os.path.join(os.path.dirname(sys.executable), "_internal", "release_peer")' \
        in text
    assert 'os.path.join(meipass, "release_peer")' in text
