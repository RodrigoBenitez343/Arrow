"""Desktop Sequence branch ports: 'entity_exhausted' and 'fallback'.

The web sequence node has had a toggled 'entity_exhausted' BRANCH port for a
while; the desktop twin was missing it, so a desktop loop could never exit when
its Insert-marked repeating set ran out.  Same contract here:

* toggles live in branch_items and only a toggled port EXISTS on the node;
* per run the node takes 'fallback' > 'entity_exhausted' > 'output';
* an untoggled / unwired port never swallows the continuation.

Run:  python -m pytest LoOper/tests/test_sequence_ports.py
"""

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest  # noqa: E402


@pytest.fixture(scope="module")
def qapp():
    from PyQt5.QtWidgets import QApplication

    return QApplication.instance() or QApplication([])


def _seq_node(qapp, branch_items=None):
    import json

    from NodeGraphQt import NodeGraph

    from NGUI.nodes import OutputNode, SequenceNode

    graph = NodeGraph()
    graph.register_node(SequenceNode)
    graph.register_node(OutputNode)
    node = graph.create_node('sequence.SequenceNode', name='s', pos=[0, 0])
    node.set_property('sequence_file', 's.json')
    if branch_items is not None:
        node.set_property('branch_items', json.dumps(branch_items))
        node.update_output_ports()
    peer = graph.create_node('output.OutputNode', name='out', pos=[400, 0])
    return graph, node, peer


def _port_names(node):
    return [p.name() for p in node.output_ports()]


def test_no_toggle_means_only_the_base_exec_output(qapp):
    _graph, node, _peer = _seq_node(qapp, [])
    assert _port_names(node) == ['output']


def test_each_toggle_adds_its_own_branch_port(qapp):
    _graph, node, _peer = _seq_node(qapp, ['entity_exhausted', 'fallback'])
    names = _port_names(node)
    assert names[:1] == ['output']
    assert 'entity_exhausted' in names and 'fallback' in names


def test_untoggling_keeps_the_continuation_on_output(qapp):
    import json

    _graph, node, peer = _seq_node(qapp, ['entity_exhausted'])
    node.outputs()['entity_exhausted'].connect_to(peer.inputs()['input'])
    node.set_property('branch_items', json.dumps([]))
    node.update_output_ports()
    assert _port_names(node) == ['output']
    assert node.outputs()['output'].connected_ports(), 'continuation survived'


# ------------------------------------------------------------ executor rules

def _graph_with(exhausted_wired=True, fallback_wired=True):
    conns = {'output': [{'node_id': 'next', 'input_port': 'input'}]}
    if exhausted_wired:
        conns['entity_exhausted'] = [{'node_id': 'exit', 'input_port': 'input'}]
    if fallback_wired:
        conns['fallback'] = [{'node_id': 'repair', 'input_port': 'input'}]
    return {'type': 'sequence', 'id': 'seq', 'node_id': 'seq', 'data': {},
            'inputs': [], 'connections': conns}


def test_a_sequence_is_a_branch_source_only_when_a_branch_port_is_wired():
    from player.multi_sequence.worflow_interpreter_modules.executor_modules.dependencies import (
        DependenciesMixin,
    )

    assert DependenciesMixin._is_branch_source(_graph_with()) is True
    assert DependenciesMixin._is_branch_source(
        _graph_with(exhausted_wired=False, fallback_wired=False)) is False


def test_branch_port_priority_is_fallback_then_exhausted_then_output():
    from player.multi_sequence.worflow_interpreter_modules.executor_modules.dependencies import (
        DependenciesMixin,
    )

    node = _graph_with()
    pick = DependenciesMixin._sequence_branch_port
    assert pick(node, exhausted=False, fallback_used=False) == 'output'
    assert pick(node, exhausted=True) == 'entity_exhausted'
    assert pick(node, exhausted=True, fallback_used=True) == 'fallback'
    # A toggled-but-unwired port never swallows the continuation.
    only_output = _graph_with(exhausted_wired=False, fallback_wired=False)
    assert pick(only_output, exhausted=True, fallback_used=True) == 'output'


def test_the_node_routes_to_its_reported_port():
    from player.multi_sequence.worflow_interpreter_modules.executor_modules.dependencies import (
        DependenciesMixin,
    )

    class _Ex(DependenciesMixin):
        def _is_orchestrator_like(self, node):
            return False

    ex = _Ex()
    node = _graph_with()
    node['last_branch_port'] = 'fallback'
    assert ex._branch_buckets(node, True) == ('fallback', 'output')
    node['last_branch_port'] = 'entity_exhausted'
    assert ex._branch_buckets(node, True) == ('entity_exhausted', 'output')
    node['last_branch_port'] = 'output'
    assert ex._branch_buckets(node, False)[0] == 'output'


def test_the_dialog_toggles_drive_the_ports(qapp):
    from NGUI.dialogs.sequence_dialogs import SequencePropertiesDialog

    dlg = SequencePropertiesDialog({'branch_items': ['entity_exhausted']})
    try:
        assert dlg.get_properties()['branch_items'] == ['entity_exhausted']
        dlg.branch_checks['fallback'].setChecked(True)
        assert set(dlg.get_properties()['branch_items']) == {
            'entity_exhausted', 'fallback'}
    finally:
        dlg.deleteLater()


def test_the_chain_config_round_trips_branch_items():
    """Saving must persist the toggles; reloading rebuilds the ports BEFORE the
    saved edges are restored, or they are dropped as stale."""
    from NGUI.graph_elements.config_manager import ConfigManager

    class FakeNode:
        id = 'seq_1'
        _props = {}

        def __init__(self):
            self._props = {'branch_items': '["fallback"]',
                           'step_match': '{"2": "exact"}',
                           'auto_scroll_repeat': 'false'}

        def get_property(self, name):
            return self._props.get(name)

        def name(self):
            return 's.json'

        def pos(self):
            return [0, 0]

    class FakeParent:
        graph_manager = None

    cm = ConfigManager.__new__(ConfigManager)
    cm.chain_config = {'sequences': []}
    cm.parent_widget = FakeParent()
    cm._get_node_connections = lambda node: {}
    cm._save_sequence_node(FakeNode())
    captured = cm.chain_config['sequences'][0]
    assert captured['branch_items'] == ['fallback']
    assert captured['step_match'] == {'2': 'exact'}
    assert captured['auto_scroll_repeat'] is False


# ------------------------------------------------- per-step match strictness

def test_the_template_ladder_is_capped_by_the_step_mode():
    from player.action_handlers import _search_strategies

    # ONE check per step, at the chosen confidence: no cascade at all.
    default = _search_strategies({'type': 'click'})
    assert len(default) == 1
    assert default[0]['method'] == 'template'
    assert default[0]['confidence'] == 0.85

    loose = _search_strategies({'match_mode': 'loose'})
    assert len(loose) == 1 and loose[0]['confidence'] == 0.65

    medium = _search_strategies({'match_mode': 'medium'})
    assert len(medium) == 1 and medium[0]['confidence'] == 0.75

    # 'exact' refuses fuzzy matching altogether.
    exact = _search_strategies({'match_mode': 'exact'})
    assert len(exact) == 1
    assert exact[0]['confidence'] >= 0.99 and exact[0]['grayscale'] is False

    # The looser cascade (multiscale / region rungs) is gone: a threshold is a
    # HARD failure, otherwise a 0.65 lookalike still gets clicked.
    assert all(s['method'] == 'template'
               for mode in ('exact', 'high', 'medium', 'loose')
               for s in _search_strategies({'match_mode': mode}))


def test_a_failed_step_marks_the_player_fallback_verdict():
    """The node's 'fallback' port is the route an action failure takes, so the
    player must remember that a step could not be performed."""
    from types import SimpleNamespace

    from player.sequence_player import SequencePlayer

    player = SequencePlayer.__new__(SequencePlayer)
    player.sequence_data = {'actions': [{'type': 'click'}]}
    player.action_failed = False
    player.last_action_time = 0
    player.action_handlers = SimpleNamespace(release_all_keys=lambda: None)

    def _boom(*_args, **_kwargs):
        raise RuntimeError('no match and no fallback configured')

    player.execute_with_timing = _boom
    player.play_sequence(skip_initial_delay=True)
    assert player.action_failed is True


def test_the_steps_dialog_keeps_only_tuned_steps(qapp):
    from NGUI.dialogs.sequence_dialogs import SequenceStepsDialog

    actions = [{'type': 'click', 'element': {'name': 'Inbox'}},
               {'type': 'click', 'coordinates': {'x': 5, 'y': 6}},
               {'type': 'type_string'}]
    dlg = SequenceStepsDialog(actions, {'1': 'exact'})
    try:
        assert dlg.get_steps() == {'1': 'exact'}
        assert dlg._combos[0].currentData() == 'high'   # default survives
        dlg._combos[0].setCurrentIndex(dlg._combos[0].findData('loose'))
        assert dlg.get_steps() == {'0': 'loose', '1': 'exact'}
        dlg._combos[1].setCurrentIndex(dlg._combos[1].findData('high'))
        assert dlg.get_steps() == {'0': 'loose'}         # back to default = dropped
    finally:
        dlg.deleteLater()


def test_the_properties_dialog_carries_the_step_map(qapp):
    from NGUI.dialogs.sequence_dialogs import SequencePropertiesDialog

    dlg = SequencePropertiesDialog({'branch_items': [],
                                    'step_match': {'3': 'exact'}})
    try:
        assert dlg.get_properties()['step_match'] == {'3': 'exact'}
    finally:
        dlg.deleteLater()


def test_the_auto_scroll_repeat_toggle_defaults_on_and_round_trips(qapp):
    from NGUI.dialogs.sequence_dialogs import SequencePropertiesDialog

    dlg = SequencePropertiesDialog({'branch_items': []})
    try:
        assert dlg.get_properties()['auto_scroll_repeat'] is True   # default on
        dlg.auto_scroll_checkbox.setChecked(False)
        assert dlg.get_properties()['auto_scroll_repeat'] is False
    finally:
        dlg.deleteLater()

    saved = SequencePropertiesDialog({'branch_items': [],
                                      'auto_scroll_repeat': False})
    try:
        assert saved.get_properties()['auto_scroll_repeat'] is False
    finally:
        saved.deleteLater()
