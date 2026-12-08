"""The chat answers, and changes ONLY what the user selected.

Describing a chain and walking it are the panel's buttons.  The conversation is
left with: answer questions, propose enhancements, guide building a chain — and
change what is in front of it:

* ``edit_node`` writes settings on ONE node the user SELECTED;
* ``wire_nodes`` connects/disconnects the wire between the TWO selected nodes.

Both refuse everything else, and a refusal is an error the model reports, never
a silent no-op.  A turn that changed the canvas says so, and the panel writes
the chain file.

Run:  python -m pytest LoOper/tests/test_builder_chat_edit.py
"""

import json
import os
from types import SimpleNamespace

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest  # noqa: E402


@pytest.fixture(scope="module")
def qapp():
    from PyQt5.QtWidgets import QApplication

    return QApplication.instance() or QApplication([])


# ---------------------------------------------------------------- canvas

class _Port:
    def __init__(self, owner, name, direction):
        self.owner = owner
        self._name = name
        self.direction = direction
        self.connections = []

    def name(self):
        return self._name

    def connected_ports(self):
        return list(self.connections)

    def node(self):
        return self.owner

    def connect_to(self, other):
        self.connections.append(other)
        other.connections.append(self)

    def disconnect_from(self, other):
        for side, peer in ((self, other), (other, self)):
            if peer in side.connections:
                side.connections.remove(peer)


class _Node:
    def __init__(self, node_id, node_type, name, props=None,
                 inputs=('input',), outputs=('output',)):
        self.id = node_id
        self.type_ = node_type
        self._name = name
        self._props = dict(props or {})
        self._in = {n: _Port(self, n, 'in') for n in inputs}
        self._out = {n: _Port(self, n, 'out') for n in outputs}

    def name(self):
        return self._name

    def properties(self):
        return dict(self._props)

    def get_property(self, key):
        if key not in self._props:
            raise KeyError(key)
        return self._props[key]

    def set_property(self, key, value):
        self._props[key] = value

    def input_ports(self):
        return list(self._in.values())

    def output_ports(self):
        return list(self._out.values())

    def pos(self):
        return (0.0, 0.0)


class _Graph:
    def __init__(self, nodes=()):
        self._nodes = {node.id: node for node in nodes}

    def get_all_nodes(self):
        return list(self._nodes.values())

    def get_node_by_id(self, node_id):
        return self._nodes.get(node_id)


def canvas():
    """input -> llm -> conditional -> output, with nothing wired yet."""
    return _Graph([
        _Node('0x1', 'input', 'ask', props={'label': 'ask'},
              inputs=('input',), outputs=('output', 'data')),
        _Node('0x2', 'llm', 'answer',
              props={'prompt': 'say hi', 'system_message': '',
                     'input_source': 'none'},
              inputs=('input', 'prompt', 'context'),
              outputs=('output', 'context')),
        _Node('0x3', 'conditional', 'ok?',
              props={'condition_type': 'llm', 'llm_prompt': 'ok?'},
              inputs=('input',), outputs=('true', 'false')),
        _Node('0x4', 'output', 'report', props={'label': 'reply'}),
    ])


def ctx_for(graph, selected=()):
    return {
        'graph_manager': graph,
        'run_on_gui': lambda fn: fn(),
        'selection_node_ids': lambda: list(selected),
        'stop': lambda: False,
        'history': [],
    }


# ------------------------------------------------------------- edit_node

def test_edit_node_writes_a_declared_field_on_the_selected_node():
    from player.builder import tools

    graph = canvas()
    text = tools.edit_node(ctx_for(graph, ['0x2']),
                           {'node': '0x2', 'values': {'prompt': 'say hello'}})

    assert graph.get_node_by_id('0x2').get_property('prompt') == 'say hello'
    assert 'say hello' in text and 'say hi' in text, text   # before -> after


def test_edit_node_refuses_a_node_the_user_did_not_select():
    from player.builder import tools
    from player.builder.errors import ToolArgumentError

    graph = canvas()
    with pytest.raises(ToolArgumentError) as err:
        tools.edit_node(ctx_for(graph, ['0x1']),
                        {'node': '0x4', 'values': {'label': 'x'}})

    assert 'is not selected' in str(err.value)
    assert graph.get_node_by_id('0x4').get_property('label') == 'reply'


def test_edit_node_refuses_a_field_the_type_does_not_declare():
    from player.builder import tools
    from player.builder.errors import ToolArgumentError

    with pytest.raises(ToolArgumentError) as err:
        tools.edit_node(ctx_for(canvas(), ['0x2']),
                        {'node': '0x2', 'values': {'no_such_field': 'x'}})

    assert 'no settable no_such_field' in str(err.value)
    assert 'prompt' in str(err.value), 'the refusal lists what IS settable'


def test_edit_node_needs_a_value_object():
    from player.builder import tools
    from player.builder.errors import ToolArgumentError

    with pytest.raises(ToolArgumentError):
        tools.edit_node(ctx_for(canvas(), ['0x2']), {'node': '0x2'})


# ------------------------------------------------------------ wire_nodes

def test_wire_nodes_connects_the_only_execution_pair():
    from player.builder import tools

    graph = canvas()
    text = tools.wire_nodes(ctx_for(graph, ['0x1', '0x2']),
                            {'from': '0x1', 'to': '0x2'})

    assert text.startswith('connected 0x1.output -> 0x2.input'), text
    assert graph.get_node_by_id('0x2')._in['input'].connections


def test_wire_nodes_needs_exactly_the_two_selected_nodes():
    from player.builder import tools
    from player.builder.errors import ToolArgumentError

    for selected in (['0x1'], ['0x1', '0x2', '0x3'], []):
        with pytest.raises(ToolArgumentError) as err:
            tools.wire_nodes(ctx_for(canvas(), selected),
                             {'from': '0x1', 'to': '0x2'})
        assert 'TWO nodes' in str(err.value)
    # ...and the pair must be the one asked for, in either direction
    with pytest.raises(ToolArgumentError):
        tools.wire_nodes(ctx_for(canvas(), ['0x3', '0x4']),
                         {'from': '0x1', 'to': '0x2'})


def test_wire_nodes_refuses_to_guess_between_two_execution_outputs():
    """A check has `true` and `false`: picking one for the user is a guess."""
    from player.builder import tools
    from player.builder.errors import ToolArgumentError

    with pytest.raises(ToolArgumentError) as err:
        tools.wire_nodes(ctx_for(canvas(), ['0x3', '0x4']),
                         {'from': '0x3', 'to': '0x4'})

    message = str(err.value)
    assert 'from_port' in message and 'to_port' in message
    assert 'true (branch true)' in message and 'false (branch false)' in message


def test_wire_nodes_carries_the_ports_it_was_given():
    from player.builder import tools

    graph = canvas()
    tools.wire_nodes(ctx_for(graph, ['0x3', '0x4']),
                     {'from': '0x3', 'to': '0x4',
                      'from_port': 'true', 'to_port': 'input'})

    assert graph.get_node_by_id('0x3')._out['true'].connections


def test_wire_nodes_refuses_an_illegal_role_pair():
    from player.builder import tools
    from player.builder.errors import ToolArgumentError

    with pytest.raises(ToolArgumentError) as err:
        tools.wire_nodes(ctx_for(canvas(), ['0x1', '0x2']),
                         {'from': '0x1', 'to': '0x2',
                          'from_port': 'data', 'to_port': 'input'})

    assert 'cannot feed' in str(err.value)


def test_wire_nodes_disconnects_the_wire_it_finds():
    from player.builder import tools

    graph = canvas()
    ctx = ctx_for(graph, ['0x1', '0x2'])
    tools.wire_nodes(ctx, {'from': '0x1', 'to': '0x2'})

    text = tools.wire_nodes(ctx, {'from': '0x1', 'to': '0x2',
                                  'action': 'disconnect'})

    assert text.startswith('disconnected'), text
    assert not graph.get_node_by_id('0x2')._in['input'].connections


def test_wire_nodes_refuses_to_disconnect_a_wire_that_does_not_exist():
    from player.builder import tools
    from player.builder.errors import ToolArgumentError

    with pytest.raises(ToolArgumentError):
        tools.wire_nodes(ctx_for(canvas(), ['0x1', '0x2']),
                         {'from': '0x1', 'to': '0x2', 'action': 'disconnect'})


def test_the_old_describe_tool_is_gone_from_the_chat():
    from player.builder import tools
    from player.builder.errors import UnknownToolError

    assert 'describe_chain' not in tools.TOOL_NAMES
    with pytest.raises(UnknownToolError):
        tools.execute('describe_chain', {'scope': 'walk'}, ctx_for(canvas()))


# -------------------------------------------------------------- a turn

#: What the pre-pass card answers when the message is NOT a change request.
CARD_NO = json.dumps({'node': '', 'field': '', 'value': ''})


def _is_card(prompt):
    """A pre-pass call: the change card, or the value card for a named field."""
    text = str(prompt or '')
    return 'Decide ONE thing' in text or 'SETTING: ' in text


def _answer(actions=(), reply='done', card=CARD_NO, value=''):
    calls = []

    def fake_generate(prompt, system, settings, on_delta=None, cancel=None):
        calls.append(prompt)
        if _is_card(prompt):
            if 'SETTING: ' in str(prompt):
                return json.dumps({'value': value})
            return card
        if len([c for c in calls if not _is_card(c)]) == 1 and actions:
            return json.dumps({'reply': '', 'actions': list(actions)})
        return json.dumps({'reply': reply, 'actions': []})

    return fake_generate, calls


def analyst_calls(calls):
    return [call for call in calls if not _is_card(call)]


def test_the_change_card_writes_the_selection_without_the_analyst_turn(
        monkeypatch):
    """One ~300-token card replaces the analyst prefill for a plain change
    whose field the message does not spell."""
    from player.builder import assistant

    graph = canvas()
    fake, calls = _answer(card=json.dumps(
        {'node': '0x2', 'field': 'model', 'value': 'llama3.2'}))
    monkeypatch.setattr(assistant._reasoning, 'generate', fake)

    result = assistant.BuilderAssistant(
        ctx_for(graph, ['0x2']), {'model': 'test'}).route(
        'make it use llama3.2')

    assert graph.get_node_by_id('0x2').get_property('model') == 'llama3.2'
    assert result['changed'] is True
    assert len(calls) == 1, 'no analyst turn is paid for a card-resolved change'
    assert any('model' in line for line in result['reply'].splitlines())


def test_the_named_field_is_written_and_the_description_is_never_touched(
        monkeypatch):
    """The card used to answer "description" for "modify the prompt" and the
    prompt never changed.  Now the user's own words pick the field, the model
    writes only the value, and the description is not a candidate at all."""
    from player.builder import assistant

    graph = canvas()
    fake, calls = _answer(
        value='Write a friendly email about a possible investment opportunity.',
        card=json.dumps({'node': '0x2', 'field': 'description',
                         'value': 'rewrites the description'}))
    monkeypatch.setattr(assistant._reasoning, 'generate', fake)

    result = assistant.BuilderAssistant(
        ctx_for(graph, ['0x2']), {'model': 'test'}).route(
        'modify the prompting of this model to generate an email')

    node = graph.get_node_by_id('0x2')
    assert node.get_property('prompt').startswith('Write a friendly email')
    assert 'description' not in node.properties(), \
        "the node's description is the Describe button's"
    assert result['changed'] is True
    assert len(calls) == 1, 'the field was named: one value call, no card'
    assert 'SETTING: prompt' in calls[0]


def test_a_system_prompt_request_writes_the_system_message(monkeypatch):
    """"system prompt" is not a field: it is how the user says system_message."""
    from player.builder import assistant

    graph = canvas()
    fake, calls = _answer(value='You are a lawyer.')
    monkeypatch.setattr(assistant._reasoning, 'generate', fake)

    assistant.BuilderAssistant(ctx_for(graph, ['0x2']), {'model': 'test'}).route(
        'rewrite the system prompt to be a lawyer')

    assert graph.get_node_by_id('0x2').get_property('system_message') == \
        'You are a lawyer.'
    assert 'SETTING: system_message' in calls[0]


def test_a_question_that_names_a_field_writes_nothing(monkeypatch):
    """A field name alone is not a request for a change."""
    from player.builder import assistant

    graph = canvas()
    fake, calls = _answer(reply='It sends the prompt to the model.')
    monkeypatch.setattr(assistant._reasoning, 'generate', fake)

    result = assistant.BuilderAssistant(ctx_for(graph, ['0x2']),
                                        {'model': 'test'}).route(
        'how does the prompt reach the model?')

    assert result['changed'] is False
    assert graph.get_node_by_id('0x2').get_property('prompt') == 'say hi'
    assert not any('SETTING: ' in str(call) for call in calls), \
        'no value was written for a question'


def test_a_rewrite_authors_the_text_and_a_set_stores_the_words():
    from player.builder import assistant

    assert assistant._asks_for_rewrite(
        'modify this prompt to create emails for people')
    assert not assistant._asks_for_rewrite('set the prompt to write a haiku')
    assert not assistant._asks_for_rewrite('put this in the system message')


def test_a_card_field_the_node_does_not_declare_is_fed_back(monkeypatch):
    """The card names a field the node lacks: the refusal seeds the analyst
    turn, which is where a repair (or an honest 'I cannot') happens."""
    from player.builder import assistant

    graph = canvas()
    fake, calls = _answer(reply='Pick one of the declared fields.', card=json.dumps(
        {'node': '0x2', 'field': 'promt', 'value': 'x'}))
    monkeypatch.setattr(assistant._reasoning, 'generate', fake)

    result = assistant.BuilderAssistant(
        ctx_for(graph, ['0x2']), {'model': 'test'}).route('set the promt')

    assert result['changed'] is False
    assert graph.get_node_by_id('0x2').get_property('prompt') == 'say hi'
    assert 'REFUSED' in analyst_calls(calls)[0]
    assert 'no settable promt' in analyst_calls(calls)[0]


def test_a_broken_card_falls_through_to_the_normal_turn(monkeypatch):
    from player.builder import assistant
    from player.builder.errors import BuilderModelError

    def fake_generate(prompt, system, settings, on_delta=None, cancel=None):
        if _is_card(prompt):
            raise BuilderModelError('the card model is unavailable')
        return json.dumps({'reply': 'It asks, then checks.', 'actions': []})

    monkeypatch.setattr(assistant._reasoning, 'generate', fake_generate)
    result = assistant.BuilderAssistant(ctx_for(canvas(), ['0x2']),
                                        {'model': 'test'}).route('what does it do?')

    assert result['reply'] == 'It asks, then checks.'
    assert result['changed'] is False


def test_a_turn_that_changed_the_canvas_reports_it(monkeypatch):
    from player.builder import assistant

    graph = canvas()
    fake, calls = _answer([{'name': 'edit_node',
                            'arguments': {'node': '0x2',
                                          'values': {'prompt': 'be kind'}}}],
                          reply='Changed the prompt.')
    monkeypatch.setattr(assistant._reasoning, 'generate', fake)

    result = assistant.BuilderAssistant(
        ctx_for(graph, ['0x2']), {'model': 'test'}).route(
        'make the prompt say be kind')

    assert result['changed'] is True
    assert graph.get_node_by_id('0x2').get_property('prompt') == 'be kind'
    assert 'TOOL RESULTS' in analyst_calls(calls)[1], \
        'the model sees what the tool did'
    # ...and the turn still writes no description and starts no walk.
    assert result['flow'] == {} and result['walk'] is False


def test_a_question_turn_changes_nothing(monkeypatch):
    from player.builder import assistant

    fake, _calls = _answer(reply='It asks, then checks.')
    monkeypatch.setattr(assistant._reasoning, 'generate', fake)

    result = assistant.BuilderAssistant(
        ctx_for(canvas()), {'model': 'test'}).route('what does it do?')

    assert result['changed'] is False


def test_a_refused_change_is_raised_when_the_model_never_corrects(monkeypatch):
    """A refusal goes back to the model for ONE repair round; a model that
    repeats it forever ends the turn with the refusal, never silence."""
    from player.builder import assistant
    from player.builder.errors import ToolArgumentError

    prompts = []

    def fake_generate(prompt, system, settings, on_delta=None, cancel=None):
        prompts.append(prompt)
        if _is_card(prompt):
            return CARD_NO
        return json.dumps({'reply': '',
                           'actions': [{'name': 'edit_node',
                                        'arguments': {'node': '0x4',
                                                      'values': {'label': 'x'}}}]})

    monkeypatch.setattr(assistant._reasoning, 'generate', fake_generate)

    with pytest.raises(ToolArgumentError):
        assistant.BuilderAssistant(ctx_for(canvas(), ['0x1']),
                                   {'model': 'test'}).route('rename the report')

    assert 'REFUSED' in analyst_calls(prompts)[1], \
        'the model is shown what it must correct'
    assert 'is not selected' in analyst_calls(prompts)[1]


def test_a_refused_change_is_repaired_on_the_next_round(monkeypatch):
    """The error names the field menu; a small model only needs it fed back."""
    from player.builder import assistant

    graph = canvas()
    calls = []

    def fake_generate(prompt, system, settings, on_delta=None, cancel=None):
        calls.append(prompt)
        if _is_card(prompt):
            return CARD_NO
        rounds = len([c for c in calls if not _is_card(c)])
        if rounds == 1:
            return json.dumps({'reply': '', 'actions': [
                {'name': 'edit_node',
                 'arguments': {'node': '0x2', 'values': {'promt': 'x'}}}]})
        if rounds == 2:
            return json.dumps({'reply': '', 'actions': [
                {'name': 'edit_node',
                 'arguments': {'node': '0x2', 'values': {'prompt': 'x'}}}]})
        return json.dumps({'reply': 'Fixed the field name.', 'actions': []})

    monkeypatch.setattr(assistant._reasoning, 'generate', fake_generate)
    result = assistant.BuilderAssistant(ctx_for(graph, ['0x2']),
                                        {'model': 'test'}).route('set the prompt')

    assert result['changed'] is True and result['steps'] == 2
    assert graph.get_node_by_id('0x2').get_property('prompt') == 'x'
    assert 'no settable promt' in analyst_calls(calls)[1]


def test_the_turn_hands_the_model_the_action_shape_and_the_field_names(
        monkeypatch):
    """A 3B model answered "change this node" with prose: the call it had to
    construct was a shape spread over three blocks.  It is now one copy, at the
    very end of the turn, with the ids and the settable fields inline."""
    from player.builder import assistant

    fake, calls = _answer(reply='ok')
    monkeypatch.setattr(assistant._reasoning, 'generate', fake)

    assistant.BuilderAssistant(ctx_for(canvas(), ['0x2']),
                               {'model': 'test'}).route('change the prompt')

    turn = analyst_calls(calls)[-1]
    assert '"name": "edit_node"' in turn, turn[-600:]
    assert '0x2 llm "answer"' in turn
    assert 'prompt, system_message' in turn, 'the field menu is inline'
    assert turn.index('edit_node') > turn.index('SELECTED NODES'), \
        'the shape comes after the evidence, right above the question'


def test_read_node_lists_the_fields_even_when_they_are_empty():
    from player.builder import tools

    text = tools.read_node(ctx_for(canvas(), ['0x2']), {'node': '0x2'})

    assert 'SETTABLE' in text and 'system_message' in text


def test_the_small_model_retry_keeps_the_selection(monkeypatch):
    """The lean retry used to drop the selection AND the change shape, so the
    one path a small model needed was the one that lost its node."""
    from player.builder import assistant
    from player.builder.errors import BuilderModelError

    prompts = []

    def fake_generate(prompt, system, settings, on_delta=None, cancel=None):
        prompts.append(prompt)
        if _is_card(prompt):
            return CARD_NO
        if len([c for c in prompts if not _is_card(c)]) == 1:
            raise BuilderModelError(
                "the prompt is bigger than this model's context window")
        return json.dumps({'reply': 'ok', 'actions': []})

    monkeypatch.setattr(assistant._reasoning, 'generate', fake_generate)
    assistant.BuilderAssistant(ctx_for(canvas(), ['0x2']),
                               {'model': 'test'}).route('change the prompt')

    lean = analyst_calls(prompts)[1]
    assert '0x2 llm "answer"' in lean
    assert '"name": "edit_node"' in lean


def test_the_prompt_teaches_the_selected_node_rules_and_no_describing():
    from player.builder import assistant

    system = assistant._system_prompt()

    assert 'edit_node' in system and 'wire_nodes' in system
    assert 'exactly two' in system.lower()
    assert 'describe_chain' not in system
    assert 'Describe button' in system and "'flow'" in system


# --------------------------------------------------------------- panel

def _panel(monkeypatch, chain_file=''):
    from NodeGraphQt import NodeGraph

    from NGUI.graph_elements.flow_overlay import FlowOverlay
    from NGUI.nodes import InputNode, OutputNode
    from NGUI.widgets.builder_panel import BuilderPanel

    graph = NodeGraph()
    for cls in (InputNode, OutputNode):
        graph.register_node(cls)
    ask = graph.create_node('input.InputNode', name='ask', pos=[0, 0])
    out = graph.create_node('output.OutputNode', name='report', pos=[0, 200])
    ask.outputs()['output'].connect_to(out.inputs()['input'])

    overlay = FlowOverlay(graph)
    stored, saved = {}, []

    def _view():
        return SimpleNamespace(
            _chain_epoch=0,
            graph_manager=SimpleNamespace(get_all_nodes=graph.all_nodes,
                                          get_node_by_id=graph.get_node_by_id),
            config_manager=SimpleNamespace(_current_chain_file=chain_file),
            get_flow=lambda: dict(stored),
            set_flow=lambda meta: stored.update(meta),
            flow_overlay=lambda: overlay,
            save_chain=lambda path: saved.append(path))

    monkeypatch.setattr(BuilderPanel, '_hard_error',
                        lambda self, title, text: pytest.fail(text))
    panel = BuilderPanel(SimpleNamespace(graph_view=_view()))
    started = []
    panel._start_turn = lambda message: started.append(message)
    return panel, started, saved


def test_every_message_is_a_turn_never_a_walkthrough(qapp, monkeypatch):
    """The per-node highlight is the EYE button: the chat does not route."""
    panel, started, _saved = _panel(monkeypatch)

    panel._input.setText('how does this chain flow? show me')
    panel._on_send()

    assert started == ['how does this chain flow? show me']
    assert not panel._walk_steps


def test_a_changed_turn_writes_the_chain_file(qapp, monkeypatch, tmp_path):
    path = tmp_path / 'chain.json'
    path.write_text('{}', encoding='utf-8')
    panel, _started, saved = _panel(monkeypatch, chain_file=str(path))

    panel._annotate({'changed': True})

    assert saved == [str(path)]


def test_an_answer_writes_nothing(qapp, monkeypatch, tmp_path):
    path = tmp_path / 'chain.json'
    path.write_text('{}', encoding='utf-8')
    panel, _started, saved = _panel(monkeypatch, chain_file=str(path))

    panel._annotate({'changed': False, 'flow': {}, 'walk': False})

    assert saved == []
