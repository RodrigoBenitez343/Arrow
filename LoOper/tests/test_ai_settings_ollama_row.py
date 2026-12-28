"""Ollama is a provider row now, not the house default.

Two things used to live on the API Configuration tab: an Ollama Host and an
Ollama Port.  They are gone - the provider row's one Server URL is the truth,
and it is split back into OLLAMA_HOST/OLLAMA_PORT on save because the local
gateway (``AI/api.py:get_ollama_base_url``) still reads that pair.  A saved
custom port must survive the first open of the dialog.
"""
import sys
import types

from PyQt5.QtWidgets import QApplication

# One QApplication for the module: a widget outliving a collected application
# aborts the process.
_APP = None


def _dialog(monkeypatch, tmp_path, config):
    """An offscreen AISettingsDialog whose config + byok files are throwaways."""
    global _APP
    import AI.byok as byok

    byok_file = tmp_path / "byok.json"
    monkeypatch.setattr(byok, "settings_path", lambda: str(byok_file))

    # ai_settings imports the loader as a TOP-LEVEL module (it puts AI/ on
    # sys.path first), so the fake goes there.
    fake = types.ModuleType("config_loader")
    fake.load_ai_config = lambda: dict(config)
    monkeypatch.setitem(sys.modules, "config_loader", fake)

    if _APP is None:
        _APP = QApplication.instance() or QApplication([])
    from NGUI.dialogs.ai_settings_dialog import AISettingsDialog
    return AISettingsDialog()


def test_the_api_tab_has_no_ollama_fields(tmp_path, monkeypatch):
    dialog = _dialog(monkeypatch, tmp_path, {})
    try:
        # The two widgets are gone: one URL per provider, on its own row.
        assert not hasattr(dialog, "ollama_host_edit")
        assert not hasattr(dialog, "ollama_port_edit")
        # And the row that replaced them exists.
        assert dialog.provider_rows["ollama"]["url"] is not None
    finally:
        dialog.deleteLater()


def test_a_saved_ollama_endpoint_prefills_its_provider_row(tmp_path, monkeypatch):
    dialog = _dialog(monkeypatch, tmp_path, {
        "API_PORT": "8000", "OLLAMA_HOST": "10.0.0.5", "OLLAMA_PORT": "11435",
        "API_TIMEOUT": "30", "AUTO_START_API": "false"})
    try:
        assert dialog.provider_rows["ollama"]["url"].text() == \
            "http://10.0.0.5:11435"
    finally:
        dialog.deleteLater()


def test_the_provider_url_is_split_back_into_the_gateway_pair(tmp_path, monkeypatch):
    dialog = _dialog(monkeypatch, tmp_path, {})
    try:
        dialog.provider_rows["ollama"]["url"].setText("http://ollama.home:11500")
        assert dialog._ollama_endpoint() == ("ollama.home", 11500)
        # An empty row keeps the gateway default rather than a broken URL.
        dialog.provider_rows["ollama"]["url"].setText("")
        assert dialog._ollama_endpoint() == ("127.0.0.1", 11434)
    finally:
        dialog.deleteLater()
