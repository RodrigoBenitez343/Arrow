"""The desktop installer's elevated entry point (Arrow_setup.exe).

arrow.msi is Scope="perUser": double-clicking it never raises UAC, so its
machine-wide firewall step (netsh) has to self-elevate from a hidden PowerShell
that only appears after the wizard has closed - the prompt users miss and
cancel.  build_pipeline/Arrow_setup.exe is compiled from
arrow_setup_launcher.cs with arrow_setup.manifest (requireAdministrator), so
the UAC prompt is the first thing a double-click produces and msiexec runs
elevated: same per-user install, working firewall rule, one prompt.

Source-level checks on purpose: the launcher is compiled by build_msi.ps1 with
csc, so it cannot be imported here - but each of these facts is one careless
edit away from silently shipping an installer that no longer elevates.
"""
import importlib.util
import os
import sys
import zipfile

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
PIPELINE = os.path.join(ROOT, "build_pipeline")


def _read(name):
    with open(os.path.join(PIPELINE, name), encoding="utf-8") as fh:
        return fh.read()


def _build_cli():
    """Load build_pipeline/build_cli.py with its own directory importable."""
    if PIPELINE not in sys.path:
        sys.path.insert(0, PIPELINE)
    try:
        spec = importlib.util.spec_from_file_location(
            "arrow_build_cli", os.path.join(PIPELINE, "build_cli.py"))
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module
    finally:
        try:
            sys.path.remove(PIPELINE)
        except ValueError:
            pass


def test_launcher_manifest_demands_administrator():
    manifest = _read("arrow_setup.manifest")
    assert 'level="requireAdministrator"' in manifest
    assert "asInvoker" not in manifest


def test_launcher_runs_msiexec_and_accepts_a_package_override():
    source = _read("arrow_setup_launcher.cs")
    assert '"msiexec.exe"' in source
    assert '"--msi"' in source
    assert "WaitForExit" in source


def test_build_compiles_the_launcher_after_signing_the_msi():
    script = _read("build_msi.ps1")
    assert "function Build-Launcher" in script
    assert "arrow_setup.manifest" in script
    assert "-not (Build-Launcher)" in script
    # An MSI without its launcher beside it is a per-user install again.
    assert script.index("Sign-File $MsiFile") < script.index("-not (Build-Launcher)")


def test_release_staging_ships_the_launcher_first(tmp_path, monkeypatch):
    cli = _build_cli()
    monkeypatch.setattr(cli, "PIPELINE", str(tmp_path))
    for name, blob in (("arrow.msi", b"msi"), ("cab1.cab", b"cab"),
                       ("Arrow_setup.exe", b"exe")):
        (tmp_path / name).write_bytes(blob)
    names = [os.path.basename(p) for p in cli._release_files()]
    assert names[0] == "Arrow_setup.exe"
    assert set(names) == {"Arrow_setup.exe", "arrow.msi", "cab1.cab"}


def test_updater_prefers_the_launcher_and_keeps_the_msi_fallback(tmp_path):
    import updater_ui

    def archive(name, entries):
        path = tmp_path / name
        with zipfile.ZipFile(path, "w") as zf:
            for entry in entries:
                zf.writestr(entry, b"x")
        return str(path)

    new_zip = archive("new.zip", ["arrow.msi", "cab1.cab", "Arrow_setup.exe"])
    picked = updater_ui._extract_setup_zip(new_zip, str(tmp_path / "new"))
    assert os.path.basename(picked) == "Arrow_setup.exe"

    old_zip = archive("old.zip", ["arrow.msi", "cab1.cab"])
    picked = updater_ui._extract_setup_zip(old_zip, str(tmp_path / "old"))
    assert os.path.basename(picked) == "arrow.msi"
