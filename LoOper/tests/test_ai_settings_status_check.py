"""The AI Settings status check runs OFF the dialog thread.

The check walks the models dir and probes the gateway over HTTP - neither
may block the UI.  Two layers, cheapest proof first:

  * the worker itself lands both halves through queued signals (the local
    engine/models half first, the probe when it answers);
  * the dialog wires those signals into the status label and the model
    list, cleans the job reference up on finish, and never starts a
    second check while one is in flight.
"""
import sys
import time as _time
import types

from PyQt5.QtWidgets import QApplication

# One QApplication for the module: a widget outliving a collected application
# aborts the process.
_APP = None


def _app():
    global _APP
    if _APP is None:
        _APP = QApplication.instance() or QApplication([])
    return _APP


def _drain(app, job, timeout=15.0):
    """Wait the worker out, then deliver its queued signals."""
    assert job.wait(int(timeout * 1000)), "the status check never finished"
    for _ in range(3):
        app.processEvents()


def _drain_until_idle(app, dialog, rounds=4):
    """Drain whatever check is in flight, including one the dialog's own
    open-time singleShot(100ms) may queue while we wait."""
    for _ in range(rounds):
        job = getattr(dialog, "_status_job", None)
        if job is None:
            return
        _drain(app, job)


def test_the_status_check_worker_lands_both_halves(monkeypatch):
    from NGUI.dialogs import ai_settings_dialog as ai_mod

    monkeypatch.setattr(ai_mod, "_bundled_binaries",
                        lambda: ["llama-server", "llama-embedding"])
    monkeypatch.setattr(ai_mod, "_local_model_names",
                        lambda: ["some-model.gguf — 1.0 MB"])

    app = _app()
    job = ai_mod.StatusCheckJob(1)          # nothing listens on :1
    received = {}
    job.local_ready.connect(
        lambda engine, models: received.update(engine=engine, models=models))
    job.gateway_ready.connect(lambda line: received.update(gateway=line))
    job.start()
    _drain(app, job)

    assert "llama-server" in received["engine"]
    assert received["models"] == ["some-model.gguf — 1.0 MB"]
    assert "not running" in received["gateway"]
    job.deleteLater()


def _dialog(monkeypatch, tmp_path):
    """An offscreen AISettingsDialog whose config + byok files are
    throwaways (same wiring as test_ai_settings_ollama_row)."""
    import AI.byok as byok

    byok_file = tmp_path / "byok.json"
    monkeypatch.setattr(byok, "settings_path", lambda: str(byok_file))

    fake = types.ModuleType("config_loader")
    fake.load_ai_config = lambda: {"API_PORT": "8000"}
    monkeypatch.setitem(sys.modules, "config_loader", fake)

    from NGUI.dialogs.ai_settings_dialog import AISettingsDialog
    return AISettingsDialog()


def test_the_dialog_check_is_async_and_renders_on_finish(monkeypatch,
                                                         tmp_path):
    from NGUI.dialogs import ai_settings_dialog as ai_mod

    monkeypatch.setattr(ai_mod, "_bundled_binaries",
                        lambda: ["llama-server"])
    monkeypatch.setattr(ai_mod, "_local_model_names",
                        lambda: ["fake.gguf — 2.0 MB"])

    app = _app()
    dialog = _dialog(monkeypatch, tmp_path)
    try:
        dialog.check_api_status()
        job = getattr(dialog, "_status_job", None)
        # The check handed the work to a thread instead of doing it here.
        assert job is not None
        assert isinstance(job, ai_mod.StatusCheckJob)
        _drain(app, job)
        # The open-time singleShot(100ms) may queue its own check while we
        # wait: let every in-flight job land before asserting cleanup.
        _drain_until_idle(app, dialog)

        # Both halves landed: the model list and the completed status line.
        assert dialog.models_text.toPlainText() == "fake.gguf — 2.0 MB"
        status = dialog.status_label.text()
        assert "llama-server" in status
        assert "Gateway:" in status
        # The finished job(s) cleaned their reference(s) up.
        assert getattr(dialog, "_status_job", None) is None
    finally:
        dialog.close()
        dialog.deleteLater()


def test_a_second_check_never_overlaps_the_first(monkeypatch, tmp_path):
    from NGUI.dialogs import ai_settings_dialog as ai_mod

    monkeypatch.setattr(ai_mod, "_bundled_binaries", lambda: ["llama-server"])
    monkeypatch.setattr(ai_mod, "_local_model_names", lambda: [])

    # Hold the probe open so "while it runs" is unambiguous.
    def _slow(*args, **kwargs):
        _time.sleep(0.5)
        raise OSError("probe held open")

    monkeypatch.setattr(ai_mod.requests, "get", _slow)

    app = _app()
    dialog = _dialog(monkeypatch, tmp_path)
    try:
        dialog.check_api_status()
        first = dialog._status_job
        assert first is not None
        assert first.isRunning()
        # While it runs, another check is a no-op: same job, no second one.
        dialog.check_api_status()
        assert dialog._status_job is first
        _drain_until_idle(app, dialog)
    finally:
        dialog.close()
        dialog.deleteLater()