"""A node held by an orchestrator's tools/brains port morphs to one wire.

Held = only the wire into the orchestrator's 'tools'/'brains' port stays
visible; every other port of the held node hides, because the orchestrator
supplies the input and owns the result.  Separated = the standard ports come
back, so the node composes in a deterministic chain again.

Run:  python -m pytest LoOper/tests/test_orchestrator_tool_role_ports.py
"""

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest  # noqa: E402

from NGUI.nodes_resources.base_node import (  # noqa: E402
    sync_all_tool_role_ports,
    sync_tool_role_ports,
)


@pytest.fixture(scope="module")
def qapp():
    from PyQt5.QtWidgets import QApplication

    return QApplication.instance() or QApplication([])


def _graph(qapp):
    from NodeGraphQt import NodeGraph

    from NGUI.nodes import ChainImportNode, LLMNode

    graph = NodeGraph()
    graph.register_node(ChainImportNode)
    graph.register_node(LLMNode)
    orch = graph.create_node("llm.LLMNode", name="o", pos=[0, 0])
    orch.set_property("orchestrator_mode", True)
    orch.rebuild_orchestrator_ports()
    tool = graph.create_node(
        "chain_import.ChainImportNode", name="t", pos=[400, 0])
    return graph, orch, tool


def _visible(ports):
    return {p.name() for p in ports if p.visible()}


def test_held_tool_keeps_only_the_tools_wire(qapp):
    _graph_, orch, tool = _graph(qapp)
    tool.outputs()["output"].connect_to(orch.inputs()["tools"])

    sync_all_tool_role_ports(_graph_)

    assert _visible(tool.input_ports()) == set(), "tool needs no input"
    assert _visible(tool.output_ports()) == {"output"}, "the wire stays"


def test_separated_tool_gets_its_ports_back(qapp):
    graph, orch, tool = _graph(qapp)
    tool.outputs()["output"].connect_to(orch.inputs()["tools"])
    sync_all_tool_role_ports(graph)

    tool.outputs()["output"].disconnect_from(orch.inputs()["tools"])
    sync_all_tool_role_ports(graph)

    assert _visible(tool.input_ports()) == {"input"}
    assert _visible(tool.output_ports()) == {"output"}


def test_wide_node_loses_every_port_except_the_brains_wire(qapp):
    graph, orch, _tool = _graph(qapp)
    brain = graph.create_node("llm.LLMNode", name="b", pos=[800, 0])
    brain.outputs()["output"].connect_to(orch.inputs()["brains"])

    sync_tool_role_ports(brain)

    assert _visible(brain.input_ports()) == set()
    assert _visible(brain.output_ports()) == {"output"}

    brain.outputs()["output"].disconnect_from(orch.inputs()["brains"])
    sync_tool_role_ports(brain)
    assert "input" in _visible(brain.input_ports())
