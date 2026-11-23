"""A Code node's script language must survive the chain save/load cycle.

``code_language`` is an EXECUTION property: the runtime routes the node to the
shared browser only when the chain file says 'js'.  The editor rebuilds every
code node's entry from a fixed key set, so a key it does not write is erased -
the toggle looked on in the studio while the chain ran the script as Python.

Run:  python -m pytest LoOper/tests/test_code_node_language_roundtrip.py
"""

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from NGUI.graph_elements.config_manager import ConfigManager  # noqa: E402


class _FakeParent:
    """Minimal parent_widget: graph_manager doubles as the node factory."""

    def __init__(self):
        self.created = []
        self.graph_manager = self

    def create_node(self, cls_name, name=""):
        node = _RecordingNode()
        node.class_name = cls_name
        self.created.append(node)
        return node


class _RecordingNode:
    """Captures everything the loader does to a freshly created node."""

    def __init__(self):
        self.id = "auto_%d" % id(self)
        self.props = {}
        self.name_ = ""
        self.pos_ = [0, 0]

    def set_property(self, key, value):
        self.props[key] = value

    def get_property(self, key):
        return self.props.get(key)

    def set_pos(self, *xy):
        self.pos_ = list(xy)

    def set_name(self, name):
        self.name_ = name


class _SourceNode:
    """Save-side node: returns a canned config, like the real CodeNode."""

    def __init__(self, cfg, node_id):
        self._cfg = dict(cfg)
        self.id = node_id

    def get_code_config(self):
        return dict(self._cfg)

    def pos(self):
        return [3.0, 4.0]


def _save_manager():
    cm = ConfigManager(_FakeParent())
    cm._get_node_connections = lambda node: [{"output_port": "output"}]
    return cm


def _load_manager(chain_config):
    parent = _FakeParent()
    cm = ConfigManager(parent)
    cm.chain_config = chain_config
    return cm, parent


def test_web_mode_survives_save_and_load():
    cm = _save_manager()
    cm._save_code_node(_SourceNode(
        {"code": "console.log(1);", "code_language": "js"}, "code_js"))

    entry = cm.chain_config["code_nodes"][0]
    assert entry["code_language"] == "js"

    cm2, parent = _load_manager(cm.chain_config)
    node_map = {}
    cm2._create_code_nodes(node_map)

    node = node_map["code_js"]
    assert node.props["code_language"] == "js"
    assert node.props["code"] == "console.log(1);"
    assert parent.created == [node]


def test_python_is_the_saved_default():
    """A node whose config never mentions a language stays Python."""
    cm = _save_manager()
    cm._save_code_node(_SourceNode({"code": "result = 1"}, "code_py"))
    assert cm.chain_config["code_nodes"][0]["code_language"] == "python"


def test_legacy_entry_without_language_loads_as_python():
    """Chains written before WEB mode have no key - they must stay Python."""
    chain = {"code_nodes": [{
        "type": "code", "code": "result = 1", "file_path": "",
        "execute_on_input": True, "output_variable": "result",
        "timeout": 30, "input_vars": [], "output_vars": [],
        "project_files": {}, "node_id": "code_old", "position": [0, 0],
        "connections": [],
    }]}
    cm, _ = _load_manager(chain)
    node_map = {}
    cm._create_code_nodes(node_map)
    assert node_map["code_old"].props["code_language"] == "python"
