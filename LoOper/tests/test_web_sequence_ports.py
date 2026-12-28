"""Web Sequence output ports: one per extraction toggle, and the
'entity_exhausted' BRANCH port.

The node used to expose a single data-only 'ctx_out' dict port.  Each toggle in
the properties dialog now puts its OWN port on the node:

* page_text / page_html / title / url -> DATA ports (the value is published
  under the port's name);
* entity_exhausted -> a BRANCH port: execution follows it INSTEAD of the base
  'output' once every matching repeating element has been clicked.  Untoggled =
  the port does not exist and 'output' always runs.

Run:  python -m pytest LoOper/tests/test_web_sequence_ports.py
"""

import os
from types import SimpleNamespace

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest  # noqa: E402


# ------------------------------------------------------------------ Qt canvas

@pytest.fixture(scope="module")
def qapp():
    from PyQt5.QtWidgets import QApplication

    return QApplication.instance() or QApplication([])


def _ws_node(qapp, extract_items=None):
    from NodeGraphQt import NodeGraph

    from NGUI.nodes import OutputNode, WebSequenceNode

    graph = NodeGraph()
    graph.register_node(WebSequenceNode)
    graph.register_node(OutputNode)
    ws = graph.create_node('web_sequence.WebSequenceNode', name='s', pos=[0, 0])
    ws.set_property('session_file', 's.json')
    if extract_items is not None:
        import json

        ws.set_property('extract_items', json.dumps(extract_items))
        ws.update_output_ports()
    peer = graph.create_node('output.OutputNode', name='out', pos=[400, 0])
    return graph, ws, peer


def _port_names(node):
    return [p.name() for p in node.output_ports()]


def test_no_toggle_means_only_the_base_exec_output(qapp):
    _graph, ws, _peer = _ws_node(qapp, [])
    assert _port_names(ws) == ['output'], 'no toggle = no extra port'


def test_each_toggle_adds_its_own_named_port(qapp):
    _graph, ws, _peer = _ws_node(qapp, ['url', 'entity_exhausted'])
    names = _port_names(ws)
    assert 'url' in names and 'entity_exhausted' in names
    assert 'page_text' not in names, 'an off toggle has NO port'
    assert 'ctx_out' not in names, 'the old aggregate port is gone'


def test_untoggling_a_data_port_removes_it(qapp):
    _graph, ws, _peer = _ws_node(qapp, ['page_text', 'title'])
    assert 'page_text' in _port_names(ws)
    ws.set_property('extract_items', '["title"]')
    ws.update_output_ports()
    assert _port_names(ws) == ['output', 'title']


def test_untoggling_the_branch_port_keeps_its_wire_on_output(qapp):
    """Turning the branch toggle OFF must not break the continuation: the
    exhausted wire moves to the base exec output, which is the path an
    untoggled node takes."""
    import json

    graph, ws, peer = _ws_node(qapp, ['entity_exhausted'])
    ws.outputs()['entity_exhausted'].connect_to(peer.inputs()['input'])
    assert ws.outputs()['entity_exhausted'].connected_ports()

    ws.set_property('extract_items', json.dumps([]))
    ws.update_output_ports()

    assert _port_names(ws) == ['output']
    assert ws.outputs()['output'].connected_ports(), 'continuation survived'
    assert 'entity_exhausted' not in _port_names(ws)


def test_reapplying_the_same_toggles_keeps_the_wiring(qapp):
    """Re-opening the dialog and pressing OK must not drop an existing edge."""
    _graph, ws, peer = _ws_node(qapp, ['url'])
    ws.outputs()['url'].connect_to(peer.inputs()['input'])
    ws.set_property('extract_items', '["url"]')
    ws.update_output_ports()
    assert ws.outputs()['url'].connected_ports()


# ------------------------------------------------------------ executor rules

def _branch_graph():
    ws = {
        'type': 'web_sequence', 'id': 'ws', 'node_id': 'ws',
        'data': {'session_file': 's.json'},
        'inputs': [],
        'connections': {
            'output': [{'node_id': 'stay', 'input_port': 'input'}],
            'entity_exhausted': [{'node_id': 'exit', 'input_port': 'input'}],
        },
    }
    stay = {'type': 'output', 'id': 'stay', 'node_id': 'stay', 'data': {},
            'inputs': [{'from_node': 'ws', 'input_port': 'input',
                        'output_type': 'output'}],
            'connections': {}}
    exit_ = {'type': 'output', 'id': 'exit', 'node_id': 'exit', 'data': {},
             'inputs': [{'from_node': 'ws', 'input_port': 'input',
                         'output_type': 'entity_exhausted'}],
             'connections': {}}
    return {'ws': ws, 'stay': stay, 'exit': exit_}


def test_a_web_sequence_without_the_branch_wired_is_not_a_branch_source():
    from player.multi_sequence.worflow_interpreter_modules.executor_modules.dependencies import (
        DependenciesMixin,
    )

    plain = {'type': 'web_sequence', 'connections': {
        'output': [{'node_id': 'x'}]}}
    assert DependenciesMixin._is_branch_source(plain) is False
    assert DependenciesMixin._is_branch_source(_branch_graph()['ws']) is True


def test_branch_buckets_are_output_versus_entity_exhausted():
    from player.multi_sequence.worflow_interpreter_modules.executor_modules.dependencies import (
        DependenciesMixin,
    )

    class _Ex(DependenciesMixin):
        def _is_orchestrator_like(self, node):
            return False

    node = _branch_graph()['ws']
    assert _Ex()._branch_buckets(node, True) == ('entity_exhausted', 'output')
    assert _Ex()._branch_buckets(node, False) == ('output', 'entity_exhausted')


# ------------------------------------------------------------- end-to-end run

class _FakeLLM:
    def __init__(self):
        self.variables = {}

    def get_variable(self, name, default=None):
        return self.variables.get(name, default)

    def set_variable(self, name, value):
        self.variables[name] = value

    def get_all_variables(self):
        return dict(self.variables)


class _StubFallback:
    pass


class _FakeSequenceExecutor:
    def __init__(self, exhausted):
        self._web_entity_exhausted = exhausted
        self._web_page_data = {
            'url': 'https://example.test/jobs',
            'entity_exhausted': 'true' if exhausted else 'false',
        }


def _run(exhausted, tmp_path):
    from player.multi_sequence.worflow_interpreter_modules.executor_modules.core import (
        WorkflowExecutor,
    )

    graph = _branch_graph()
    ex = WorkflowExecutor(graph, None, _FakeLLM(), _StubFallback())
    ex.chain_id = 'test_chain'
    ex._context_db = None
    ex._runtime_initialized = True
    ex._chain_runtime_dir = str(tmp_path / 'runtime')
    ex.sequence_executor = _FakeSequenceExecutor(exhausted)

    ran = []

    def _web(node, stop_flag=None):
        return '__done__'

    def _out(node, stop_flag=None):
        ran.append(node['id'])
        return '__done__'

    ex._execute_web_sequence_node = _web
    ex._execute_output_node = _out
    ok = ex.execute_workflow(stop_flag=lambda: False)
    return ok, ran, ex


def test_exhausted_set_routes_through_the_entity_exhausted_port(tmp_path):
    ok, ran, _ex = _run(True, tmp_path)
    assert ok is True
    assert ran == ['exit'], 'the exit branch must run, the loop body must not'


def test_elements_left_keep_the_base_output_path(tmp_path):
    ok, ran, _ex = _run(False, tmp_path)
    assert ok is True
    assert ran == ['stay'], 'while elements remain the node takes output'


def _loop_gate(verdict):
    """A web sequence whose output branch loops back into itself while its
    entity_exhausted port leaves the loop.  The dependency gate must read the
    port the edge came from, not graph reachability."""
    from player.multi_sequence.worflow_interpreter_modules.executor_modules.dependencies import (
        DependenciesMixin,
    )

    ws = {
        'type': 'web_sequence', 'id': 'ws', 'node_id': 'ws', 'data': {},
        'inputs': [],
        'connections': {
            'output': [{'node_id': 'stay', 'input_port': 'input'}],
            'entity_exhausted': [{'node_id': 'exit', 'input_port': 'input'}],
        },
        'last_conditional_result': verdict,
        'chosen_branch_node': 'exit' if verdict else 'stay',
    }
    stay = {
        'type': 'output', 'id': 'stay', 'node_id': 'stay', 'data': {},
        'inputs': [{'from_node': 'ws', 'input_port': 'input',
                    'output_type': 'output'}],
        'connections': {'output': [{'node_id': 'ws', 'input_port': 'input'}]},
    }
    exit_ = {
        'type': 'output', 'id': 'exit', 'node_id': 'exit', 'data': {},
        'inputs': [{'from_node': 'ws', 'input_port': 'input',
                    'output_type': 'entity_exhausted'}],
        'connections': {},
    }

    class _Ex(DependenciesMixin):
        def __init__(self):
            self.workflow_graph = {'ws': ws, 'stay': stay, 'exit': exit_}
            self.skipped_nodes = set()
            self.llm_executor = _FakeLLM()

        def _is_orchestrator_like(self, node):
            return False

    return _Ex()


def test_a_loop_back_does_not_leak_into_the_untaken_branch_port():
    ex = _loop_gate(verdict=False)
    assert ex._are_all_dependencies_satisfied('exit', {'ws'}) is False, (
        'the exit node hangs off entity_exhausted, which this run did not take'
    )
    assert ex._are_all_dependencies_satisfied('stay', {'ws'}) is True


def test_an_exhausted_run_arms_the_exit_port_and_blocks_the_loop_body():
    ex = _loop_gate(verdict=True)
    assert ex._are_all_dependencies_satisfied('exit', {'ws'}) is True
    assert ex._are_all_dependencies_satisfied('stay', {'ws'}) is False


def test_the_builder_keeps_the_branch_port_in_its_own_bucket():
    """The chain JSON stores one flat connection list; folding every port into
    'output' made the executor see a plain node and run both branches."""
    from player.multi_sequence.worflow_interpreter_modules.builder import (
        WorkflowGraphBuilder,
    )

    graph = WorkflowGraphBuilder(
        web_sequences=[{
            'node_id': 'ws', 'session_file': 's.json',
            'connections': [
                {'output_port': 'output', 'target_node_id': 'a',
                 'input_port': 'input'},
                {'output_port': 'entity_exhausted', 'target_node_id': 'b',
                 'input_port': 'input'},
            ],
        }],
        output_nodes=[{'node_id': 'a', 'connections': []},
                      {'node_id': 'b', 'connections': []}],
    ).build_workflow_graph()

    assert graph['ws']['connections']['output'] == [
        {'node_id': 'a', 'input_port': 'input'}]
    assert graph['ws']['connections']['entity_exhausted'] == [
        {'node_id': 'b', 'input_port': 'input'}]
    assert graph['b']['inputs'][0]['output_type'] == 'entity_exhausted'


def test_the_built_graph_routes_a_live_chain_shape():
    """End to end on the reported chain: ws -> a -> ws (loop) with
    ws -entity_exhausted-> b.  While elements remain, b must not arm."""
    from player.multi_sequence.worflow_interpreter_modules.builder import (
        WorkflowGraphBuilder,
    )
    from player.multi_sequence.worflow_interpreter_modules.executor_modules.dependencies import (
        DependenciesMixin,
    )

    graph = WorkflowGraphBuilder(
        web_sequences=[{
            'node_id': 'ws', 'session_file': 's.json',
            'extract_items': ['entity_exhausted'],
            'connections': [
                {'output_port': 'output', 'target_node_id': 'a',
                 'input_port': 'input'},
                {'output_port': 'entity_exhausted', 'target_node_id': 'b',
                 'input_port': 'input'},
            ],
        }],
        output_nodes=[
            {'node_id': 'a', 'connections': [
                {'output_port': 'output', 'target_node_id': 'ws',
                 'input_port': 'input'}]},
            {'node_id': 'b', 'connections': []},
        ],
    ).build_workflow_graph()

    class _Ex(DependenciesMixin):
        def __init__(self):
            self.workflow_graph = graph
            self.skipped_nodes = set()
            self.llm_executor = _FakeLLM()

        def _is_orchestrator_like(self, node):
            return False

    ws = graph['ws']
    assert _Ex._is_branch_source(ws) is True
    ws['last_conditional_result'] = False
    ws['chosen_branch_node'] = 'a'
    ex = _Ex()
    assert ex._are_all_dependencies_satisfied('b', {'ws'}) is False
    assert ex._are_all_dependencies_satisfied('a', {'ws'}) is True


def test_the_reported_loop_shape_runs_one_branch_per_pass(tmp_path):
    """start -> ws -> a -> back to ws, with ws -entity_exhausted-> b.
    Two passes click elements, the third finds the set empty and exits via b."""
    from player.multi_sequence.worflow_interpreter_modules.builder import (
        WorkflowGraphBuilder,
    )
    from player.multi_sequence.worflow_interpreter_modules.executor_modules.core import (
        WorkflowExecutor,
    )

    graph = WorkflowGraphBuilder(
        web_sequences=[{
            'node_id': 'ws', 'session_file': 's.json',
            'extract_items': ['entity_exhausted'],
            'connections': [
                {'output_port': 'output', 'target_node_id': 'a',
                 'input_port': 'input'},
                {'output_port': 'entity_exhausted', 'target_node_id': 'b',
                 'input_port': 'input'},
            ],
        }],
        output_nodes=[
            {'node_id': 'start', 'connections': [
                {'output_port': 'output', 'target_node_id': 'ws',
                 'input_port': 'input'}]},
            {'node_id': 'a', 'connections': [
                {'output_port': 'output', 'target_node_id': 'ws',
                 'input_port': 'input'}]},
            {'node_id': 'b', 'connections': []},
        ],
    ).build_workflow_graph()

    ex = WorkflowExecutor(graph, None, _FakeLLM(), _StubFallback())
    ex.chain_id = 'test_chain'
    ex._context_db = None
    ex._runtime_initialized = True
    ex._chain_runtime_dir = str(tmp_path / 'runtime')
    seq = _FakeSequenceExecutor(False)
    ex.sequence_executor = seq
    passes = {'n': 0}
    ran = []

    def _web(node, stop_flag=None):
        passes['n'] += 1
        if passes['n'] > 6:
            raise AssertionError('the loop never took the entity_exhausted port')
        seq._web_entity_exhausted = passes['n'] >= 3
        return '__done__'

    def _out(node, stop_flag=None):
        ran.append((node.get('data') or {}).get('node_id'))
        return '__done__'

    ex._execute_web_sequence_node = _web
    ex._execute_output_node = _out
    ok = ex.execute_workflow(stop_flag=lambda: False)
    assert ok is True
    assert ran == ['start', 'a', 'a', 'b'], ran


# -------------------------------------------------------- published page data

def test_replay_publishes_the_verdict_and_the_per_item_data(
        monkeypatch, tmp_path):
    """The executor level: one pass over an exhausted repeating set reports the
    branch verdict and stashes every toggled page item by its port name."""
    import types

    from player.multi_sequence.sequence_executor import SequenceExecutor
    from player.web import engine as web_engine
    from player.web import events as web_events

    monkeypatch.setattr(web_events, 'is_web_session', lambda p: True)
    monkeypatch.setattr(
        web_events, 'load_session',
        lambda p: {'actions': [types.SimpleNamespace(
                       entity={'selector': 'div.card'})],
                   'metadata': {}, 'schema_version': 1},
    )
    monkeypatch.setattr(web_engine, 'replay_config_from_item',
                        lambda item: type('C', (), {'headless': False})())
    monkeypatch.setattr(
        web_engine, 'replay_session',
        lambda *a, **k: {'total': 1, 'attempted': 1, 'ok': 1, 'failed': [],
                         'duration_sec': 0.0, 'entity_exhausted': True,
                         'entity_total': 1},
    )

    class _Driver:
        title = 'Jobs'
        current_url = 'https://example.test/jobs'

        def execute_script(self, script):
            return 'body text'

    ex = SequenceExecutor(chain_file_dir=str(tmp_path))
    monkeypatch.setattr(ex, '_get_or_create_web_driver',
                        lambda config: _Driver())

    item = {'session_file': 's.json', 'loop_count': 1, 'extra_delay': 0,
            'extract_items': ['page_text', 'title', 'url', 'entity_exhausted']}
    assert ex._run_web_replay(item, str(tmp_path / 's.json'), None, 1, 0.0)

    assert ex._web_entity_exhausted is True
    assert ex._web_page_data['url'] == 'https://example.test/jobs'
    assert ex._web_page_data['title'] == 'Jobs'
    assert ex._web_page_data['page_text'] == 'body text'
    assert ex._web_page_data['entity_exhausted'] == 'true'


def test_page_items_land_on_their_own_ports_and_named_variables(tmp_path):
    from player.multi_sequence.worflow_interpreter_modules.executor_modules.core import (
        WorkflowExecutor,
    )

    graph = {
        'ws': {'type': 'web_sequence', 'id': 'ws', 'node_id': 'ws',
               'data': {'session_file': 's.json'},
               'inputs': [], 'connections': {}},
    }
    ex = WorkflowExecutor(graph, None, _FakeLLM(), _StubFallback())
    ex.chain_id = 'test_chain'
    ex._context_db = None
    ex._runtime_initialized = True
    ex._chain_runtime_dir = str(tmp_path / 'runtime')
    ex.sequence_executor = _FakeSequenceExecutor(False)
    ex._execute_web_sequence_node = lambda node, stop_flag=None: '__done__'
    ex.execute_workflow(stop_flag=lambda: False)

    assert ex.port_store.get_output('test_chain', 'ws', 'url') == \
        'https://example.test/jobs'
    assert ex.llm_executor.get_variable('node_ws_output_url') == \
        'https://example.test/jobs'
    # The branch fact is NOT a data port: nothing is published under it.
    assert ex.port_store.get_output('test_chain', 'ws', 'entity_exhausted') is None


# ------------------------------------------------------------ builder digests

def _spec(name, direction='out'):
    from player.builder import ports

    node = SimpleNamespace(id='ws', type_='web_sequence')
    return ports.spec_for(node, direction, name)


def test_builder_classifies_the_toggled_ports():
    from player.builder import ports

    assert _spec('entity_exhausted').role == ports.BRANCH_EXHAUSTED
    assert _spec('entity_exhausted').is_exec is True
    for name in ('page_text', 'page_html', 'title', 'url'):
        assert _spec(name).role == ports.DATA_OUT
    # Legacy chains still name the old aggregate port.
    assert _spec('ctx_out').role == ports.DATA_OUT
