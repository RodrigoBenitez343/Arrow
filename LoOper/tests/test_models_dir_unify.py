"""One models folder per install, and it matches the build exactly.

Field report: an installed app carried models in both `<install>/AI/models` and
`<install>/_internal/AI/models`; the picker listed one tree and the engine
loaded the other, so selecting a model that only lived in the second tree
failed.  An update must also REPLACE assets - chains and workspaces are the only
things that survive - so a model the new build does not ship gets swept.
"""

import ast
import os
import sys

import AI.config_loader as cl


def _frozen_at(monkeypatch, tmp_path):
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", str(tmp_path / "arrow.exe"), raising=False)


def test_frozen_models_dir_is_beside_the_exe(tmp_path, monkeypatch):
    _frozen_at(monkeypatch, tmp_path)
    (tmp_path / "_internal" / "AI" / "models").mkdir(parents=True)
    assert cl.get_models_dir() == os.path.join(str(tmp_path), "AI", "models")


def test_sync_folds_legacy_tree_without_overwriting(tmp_path, monkeypatch):
    _frozen_at(monkeypatch, tmp_path)
    legacy = tmp_path / "_internal" / "AI" / "models"
    (legacy / "laya-GGUF").mkdir(parents=True)
    (legacy / "internal-only.gguf").write_bytes(b"new")
    (legacy / "laya-GGUF" / "laya_english_q8_0.gguf").write_bytes(b"q8")
    (legacy / "dup.gguf").write_bytes(b"STALE")

    root = tmp_path / "AI" / "models"
    root.mkdir(parents=True)
    (root / "dup.gguf").write_bytes(b"GOOD")

    moved, removed = cl.sync_models_dir()

    # Both landed in the root tree; then the sweep removed what this build does
    # not ship (both names above are outside BUNDLED_MODEL_FILES).
    assert sorted(moved) == sorted([
        "internal-only.gguf",
        os.path.join("laya-GGUF", "laya_english_q8_0.gguf"),
    ])
    assert sorted(removed) == ["dup.gguf", "internal-only.gguf"]
    assert not (root / "internal-only.gguf").exists()
    assert not legacy.exists()


def test_bundled_models_survive_the_sweep(tmp_path, monkeypatch):
    _frozen_at(monkeypatch, tmp_path)
    root = tmp_path / "AI" / "models"
    (root / "laya-GGUF").mkdir(parents=True)
    (root / "needle2").mkdir()
    (root / "laya-GGUF" / "laya_english_q8_0.gguf").write_bytes(b"keep")
    (root / "needle2" / "needle.exe").write_bytes(b"keep")
    (root / "README.txt").write_text("keep")
    (root / "SmolLM3-Q4_K_M.gguf").write_bytes(b"obsolete")
    (root / "laya-GGUF" / "laya_english_f16.gguf").write_bytes(b"obsolete")

    _moved, removed = cl.sync_models_dir()

    assert sorted(removed) == sorted([
        "SmolLM3-Q4_K_M.gguf",
        os.path.join("laya-GGUF", "laya_english_f16.gguf"),
    ])
    assert (root / "laya-GGUF" / "laya_english_q8_0.gguf").exists()
    assert (root / "needle2" / "needle.exe").exists()
    assert (root / "README.txt").exists()


def test_empty_model_folder_is_removed(tmp_path, monkeypatch):
    _frozen_at(monkeypatch, tmp_path)
    root = tmp_path / "AI" / "models"
    (root / "old-quant-dir").mkdir(parents=True)
    (root / "old-quant-dir" / "x.gguf").write_bytes(b"x")

    cl.sync_models_dir()

    assert not (root / "old-quant-dir").exists()


def test_sync_is_a_noop_in_source_mode(tmp_path, monkeypatch):
    monkeypatch.setattr(sys, "frozen", False, raising=False)
    assert cl.sync_models_dir() == ([], [])


def test_model_downloads_uses_the_same_resolver(tmp_path, monkeypatch):
    _frozen_at(monkeypatch, tmp_path)
    from AI import model_downloads as md

    assert md._resolve_models_dir() == cl.get_models_dir()


def test_runtime_allowlist_matches_the_bundled_spec():
    """The sweep deletes what this file does not list, so drift is a bug."""
    repo = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    spec_path = os.path.join(repo, "build_pipeline", "LoOperApp.spec")
    with open(spec_path, encoding="utf-8") as fh:
        tree = ast.parse(fh.read(), spec_path)
    spec_models = None
    for node in tree.body:
        if (isinstance(node, ast.Assign)
                and any(getattr(t, "id", "") == "_bundled_model_files"
                        for t in node.targets)):
            spec_models = ast.literal_eval(node.value)
            break
    assert spec_models, "LoOperApp.spec no longer defines _bundled_model_files"

    runtime = set(cl.BUNDLED_MODEL_FILES)
    assert set(spec_models) <= runtime, sorted(set(spec_models) - runtime)
    # The only runtime extras are the non-model files that share the folder.
    assert runtime - set(spec_models) == {"needle2/needle.exe", "README.txt"}
