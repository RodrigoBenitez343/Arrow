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
                       ("Arrow_setup.exe", b"exe"),
                       # A model >= 2 GB cannot ride inside a cab; it ships
                       # loose and install_big_model.ps1 copies it in.
                       ("llama-3.2-3b-instruct-q8_0.gguf", b"gguf")):
        (tmp_path / name).write_bytes(blob)
    names = [os.path.basename(p) for p in cli._release_files()]
    assert names[0] == "Arrow_setup.exe"
    assert set(names) == {"Arrow_setup.exe", "arrow.msi", "cab1.cab",
                          "llama-3.2-3b-instruct-q8_0.gguf"}


def test_a_staged_tree_replaces_install_files_with_robocopy(tmp_path):
    """An update is the release's files written over the install - nothing runs."""
    import subprocess

    import updater_ui

    staged = tmp_path / "stage"
    (staged / "_internal").mkdir(parents=True)
    (staged / "arrow.exe").write_bytes(b"new build")
    (staged / "_internal" / "thing.pyd").write_bytes(b"lib")
    # What the release drops, in the form the peer writes it: one backslashed
    # relative path per line, beside the files to write.
    (staged / "_removed.txt").write_bytes(b"_internal\\dropped.pyd\r\n")
    dest = tmp_path / "install"
    (dest / "_internal").mkdir(parents=True)
    (dest / "arrow.exe").write_bytes(b"old build")
    (dest / "_internal" / "dropped.pyd").write_bytes(b"gone in this release")

    # The real swap script, run for real. The two processes it waits for are
    # named so that neither is running, which is what their exit looks like;
    # only the relaunch at the end is dropped (a test cannot own a process).
    text = updater_ui.SWAP_SCRIPT.format(
        exe="arrow-not-running.exe", updater="ArrowUpdater-not-running.exe",
        src=str(staged), dest=str(dest))
    script = tmp_path / "swap.cmd"
    script.write_text("\r\n".join(line for line in text.splitlines()
                                    if not line.startswith("start ")), encoding="ascii")
    done = subprocess.run(["cmd", "/c", str(script)], capture_output=True, timeout=180,
                          creationflags=0x08000000)
    assert (dest / "arrow.exe").read_bytes() == b"new build", done.stdout
    assert (dest / "_internal" / "thing.pyd").read_bytes() == b"lib"
    # Deleted from the install, and refused by the copy that follows it: a file
    # the new build does not ship must not survive an update just because
    # robocopy only ever adds.
    assert not (dest / "_internal" / "dropped.pyd").exists()
    # The list itself is an instruction, not a file of the release.
    assert not (dest / "_removed.txt").exists()
    assert not (dest / "update-failed.txt").exists()
    # The swap waits for both processes that lock the files, then restarts.
    script_static = text.lower()
    assert "robocopy" in script_static
    assert "arrowupdater-not-running.exe" in script_static
    assert 'start ""' in script_static


def test_no_installer_runs_on_update():
    """msiexec and the elevated launcher belong to FIRST install only."""
    import updater_ui

    source = open(updater_ui.__file__, encoding="utf-8").read()
    assert "msiexec" not in source
    assert "ShellExecuteW" not in source
    assert "_extract_setup_zip" not in source
