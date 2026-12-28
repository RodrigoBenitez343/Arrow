"""The Code node agent's toolset: catalogue, execution, envelope, terminal.

The panel's coding agent decides per message whether to talk, change files,
use the terminal or ask the user; these tools are what that decision runs on,
so every one of them must refuse loudly instead of pretending.

Run:  python -m pytest LoOper/tests/test_code_agent_toolset.py
"""
import json
import os
import sys

import pytest

from player.code_agent_ops import agent_tools
from player.code_agent_ops.agent_tools import (
    ASK_TOOL,
    TOOL_NAMES,
    TOOL_SPECS,
    ToolError,
    execute,
)
from player.code_agent_ops.constants import MAIN_FILE
from player.code_agent_ops.parsing import parse_envelope, partial_reply
from player.code_agent_ops.terminal import ShellSession


@pytest.fixture()
def ws(tmp_path):
    root = str(tmp_path)
    with open(os.path.join(root, MAIN_FILE), 'w', encoding='utf-8') as handle:
        handle.write('value = 1\nresult = value\n')
    with open(os.path.join(root, 'helpers.py'), 'w', encoding='utf-8') as handle:
        handle.write('def double(x):\n    return x * 2\n')
    return root


def ctx(ws, **extra):
    data = {'workspace': ws, 'main_file': MAIN_FILE, 'language': 'python'}
    data.update(extra)
    return data


# ------------------------------------------------------------- catalogue

def test_catalogue_is_complete_and_unique():
    names = [spec['name'] for spec in TOOL_SPECS]
    assert len(names) == len(set(names)) == len(TOOL_NAMES)
    for spec in TOOL_SPECS:
        assert spec['arguments'] and spec['description']
    for needed in ('read_file', 'list_files', 'search', 'write_file',
                   'edit_file', 'run_node', 'terminal', ASK_TOOL):
        assert needed in names


def test_protocol_lists_every_tool():
    text = agent_tools.protocol()
    for name in TOOL_NAMES:
        assert name in text
    assert '"actions"' in text


def test_unknown_tool_is_refused():
    with pytest.raises(ToolError) as err:
        execute('rm_rf', {}, {'workspace': 'x'})
    assert 'unknown tool' in str(err.value)


# ------------------------------------------------------------- reading

def test_read_file_numbers_lines_and_windows(ws):
    out = execute('read_file', {'path': 'helpers.py'}, ctx(ws))
    assert 'helpers.py (lines 1-2 of 2)' in out
    assert '   1 | def double(x):' in out
    out = execute('read_file', {'path': 'helpers.py', 'start': 2, 'end': 2},
                  ctx(ws))
    assert 'return x * 2' in out and 'def double' not in out


def test_read_file_defaults_to_the_entry_script(ws):
    assert 'result = value' in execute('read_file', {}, ctx(ws))


def test_read_missing_file_is_refused(ws):
    with pytest.raises(ToolError) as err:
        execute('read_file', {'path': 'nope.py'}, ctx(ws))
    assert 'no project file' in str(err.value)


def test_paths_cannot_escape_the_workspace(ws):
    for bad in ('../x.py', 'C:/x.py', '/etc/passwd'):
        with pytest.raises(ToolError):
            execute('read_file', {'path': bad}, ctx(ws))


def test_list_files_and_search(ws):
    listed = execute('list_files', {}, ctx(ws))
    assert MAIN_FILE in listed and 'helpers.py' in listed
    found = execute('search', {'pattern': 'return x'}, ctx(ws))
    assert 'helpers.py:2' in found
    with pytest.raises(ToolError):
        execute('search', {}, ctx(ws))


# ------------------------------------------------------------- writing

def test_write_file_creates_and_replaces(ws):
    out = execute('write_file', {'path': 'pkg/util.py',
                                 'content': 'VALUE = 21\n'}, ctx(ws))
    assert 'created' in out
    assert os.path.isfile(os.path.join(ws, 'pkg', 'util.py'))
    out = execute('write_file', {'path': 'pkg/util.py',
                                 'content': 'VALUE = 22\n'}, ctx(ws))
    assert 'replaced' in out
    main = execute('write_file', {'path': MAIN_FILE,
                                  'content': 'result = 2\n'}, ctx(ws))
    assert 'entry script' in main


def test_write_file_needs_content(ws):
    with pytest.raises(ToolError):
        execute('write_file', {'path': 'a.py'}, ctx(ws))


def test_edit_file_applies_one_exact_passage(ws):
    out = execute('edit_file', {'path': 'helpers.py',
                                'search': 'return x * 2',
                                'replace': 'return x * 3'}, ctx(ws))
    assert 'edited helpers.py' in out
    with open(os.path.join(ws, 'helpers.py'), encoding='utf-8') as handle:
        assert 'x * 3' in handle.read()


def test_edit_file_refuses_ambiguous_or_missing_search(ws):
    with pytest.raises(ToolError) as err:
        execute('edit_file', {'path': 'helpers.py', 'search': 'nothing here',
                              'replace': 'x'}, ctx(ws))
    assert '0 times' in str(err.value)
    with open(os.path.join(ws, 'helpers.py'), 'a', encoding='utf-8') as handle:
        handle.write('return 1\nreturn 1\n')
    with pytest.raises(ToolError) as err:
        execute('edit_file', {'path': 'helpers.py', 'search': 'return 1',
                              'replace': 'return 2'}, ctx(ws))
    assert '2 times' in str(err.value)


def test_edit_file_refuses_a_no_op(ws):
    with pytest.raises(ToolError) as err:
        execute('edit_file', {'path': 'helpers.py', 'search': 'x * 2',
                              'replace': 'x * 2'}, ctx(ws))
    assert 'changes nothing' in str(err.value)


# ------------------------------------------------------------- running

def test_run_node_formats_the_record():
    record = {'ok': True, 'stdout': 'hello', 'stderr': '', 'error': None,
              'result': 2, 'digest': ['a <- n:str']}
    out = execute('run_node', {}, {'workspace': '.', 'run_node': lambda: record})
    assert '[ok]' in out and 'hello' in out and '$ result' in out


def test_run_node_without_a_runner_is_refused():
    with pytest.raises(ToolError):
        execute('run_node', {}, {'workspace': '.'})


# ------------------------------------------------------------- asking

def test_ask_user_returns_the_question():
    out = execute(ASK_TOOL, {'question': 'Which folder?',
                             'options': ['a', 'b']}, {'workspace': '.'})
    assert 'Which folder?' in out and 'a, b' in out
    with pytest.raises(ToolError):
        execute(ASK_TOOL, {}, {'workspace': '.'})


# ------------------------------------------------------------- terminal

def test_terminal_runs_a_command_in_the_workspace(ws):
    session = ShellSession(timeout=10)
    try:
        out = execute('terminal', {'command': 'echo hi'}, ctx(ws, terminal=session))
        assert 'hi' in out and '[exit 0]' in out
    finally:
        session.close()


def test_terminal_answers_a_waiting_prompt(ws):
    session = ShellSession(timeout=1)
    try:
        command = '"%s" -c "print(input())"' % sys.executable
        out = execute('terminal', {'command': command, 'timeout': 1},
                      ctx(ws, terminal=session))
        assert 'still running' in out
        out = execute('terminal', {'input': 'typed\n'}, ctx(ws, terminal=session))
        assert 'typed' in out
    finally:
        session.close()


def test_terminal_kills_a_job(ws):
    session = ShellSession(timeout=1)
    try:
        command = '"%s" -c "import time; time.sleep(60)"' % sys.executable
        execute('terminal', {'command': command, 'timeout': 1},
                ctx(ws, terminal=session))
        out = execute('terminal', {'kill': True}, ctx(ws, terminal=session))
        assert '[killed]' in out
        assert session.job is None
    finally:
        session.close()


# ------------------------------------------------------------- envelope

def test_envelope_parses_reply_and_actions():
    raw = json.dumps({'reply': 'Reading it.',
                      'actions': [{'name': 'read_file',
                                   'arguments': {'path': 'helpers.py'}}]})
    turn = parse_envelope(raw)
    assert turn['reply'] == 'Reading it.'
    assert turn['actions'][0]['name'] == 'read_file'


def test_envelope_survives_a_fence_and_prose():
    raw = ('Sure:\n```json\n{"reply": "done", "actions": []}\n```\n')
    assert parse_envelope(raw)['reply'] == 'done'


def test_envelope_absent_for_code_replies():
    assert parse_envelope('```python\nresult = 1\n```') is None
    assert parse_envelope('just an answer') is None
    assert parse_envelope('') is None


def test_envelope_refuses_a_malformed_actions_block():
    with pytest.raises(ValueError):
        parse_envelope('{"reply": "x", "actions": {"name": "read_file"}}')
    with pytest.raises(ValueError):
        parse_envelope('{"reply": "x", "actions": [{"arguments": {}}]}')


def test_dsml_markup_becomes_actions():
    raw = ('looking<|DSML| invoke name="read_file"><|DSML| parameter '
           'name="path" string="true">helpers.py</|DSML| parameter>'
           '</|DSML| invoke>')
    turn = parse_envelope(raw)
    assert turn['actions'] == [{'name': 'read_file',
                                'arguments': {'path': 'helpers.py'}}]


def test_partial_reply_shows_the_reply_value_only():
    raw = '{"reply": "read the fil'
    assert partial_reply(raw) == 'read the fil'
    assert partial_reply('{"acti') == ''


# ------------------------------------------------------------- routing

def test_route_criteria_offer_the_answer_option():
    criteria = agent_tools.route_criteria()
    assert agent_tools.ROUTE_ANSWER in criteria
    assert 'read_file' in criteria and 'write_file' not in criteria


def test_route_arguments_take_what_the_sentence_offers():
    assert agent_tools.route_arguments('search', "search for 'result'") == {
        'pattern': 'result'}
    assert agent_tools.route_arguments('search', 'search the code') is None
    assert agent_tools.route_arguments('read_file', 'open helpers.py') == {
        'path': 'helpers.py'}
    assert agent_tools.route_arguments('read_file', 'show the code') == {}
    assert agent_tools.route_arguments('list_files', 'what is here') == {}
