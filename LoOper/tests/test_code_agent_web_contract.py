"""The Code node agent's WEB-mode contract (JavaScript, one script).

The toggle said 'js' but the prompt still handed the model Python-shaped
examples (``helpers.py``, "every other project file sits beside it"), so a
small model copied the examples and wrote a Python project - dead code the
shared browser can never run.

Run:  python -m pytest LoOper/tests/test_code_agent_web_contract.py
"""
import os

import pytest

from player.code_agent_ops import agent_tools
from player.code_agent_ops.agent_tools import ToolError, execute
from player.code_agent_ops.constants import MAIN_FILE
from player.code_agent_ops.prompts import agent_system


@pytest.fixture()
def ws(tmp_path):
    root = str(tmp_path)
    with open(os.path.join(root, MAIN_FILE), 'w', encoding='utf-8') as handle:
        handle.write('var result = 1;\n')
    return root


def _ctx(root, language):
    return {'workspace': root, 'main_file': MAIN_FILE, 'language': language}


# ---------------------------------------------------------------------------
# The catalogue the model reads
# ---------------------------------------------------------------------------


def test_web_prompt_offers_no_python_examples():
    system = agent_system('js')
    assert 'helpers.py' not in system
    assert 'JavaScript' in system
    assert 'There are no modules' in system
    # The Python prompt keeps its module example (that mode really has them).
    assert 'helpers.py' in agent_system('python')


def test_web_protocol_states_the_single_script_contract():
    protocol = agent_tools.protocol('js')
    assert 'helpers.py' not in protocol
    assert 'script.py is the only script' in protocol


# ---------------------------------------------------------------------------
# The tools enforce it
# ---------------------------------------------------------------------------


def test_web_mode_refuses_a_python_module(ws):
    with pytest.raises(ToolError) as err:
        execute('write_file',
                {'path': 'helpers.py', 'content': 'def double(x):\n    return x * 2\n'},
                _ctx(ws, 'js'))
    assert 'WEB mode' in str(err.value)
    assert not os.path.exists(os.path.join(ws, 'helpers.py'))


def test_web_mode_refuses_a_js_helper_too(ws):
    with pytest.raises(ToolError):
        execute('write_file',
                {'path': 'helpers.js', 'content': 'var x = 1;\n'},
                _ctx(ws, 'js'))


def test_web_mode_still_writes_the_script_and_data_files(ws):
    out = execute('write_file',
                  {'path': MAIN_FILE,
                   'content': 'var result = document.title;\n'},
                  _ctx(ws, 'js'))
    assert 'entry script' in out
    execute('write_file', {'path': 'data/seed.json', 'content': '{}'},
            _ctx(ws, 'js'))
    assert os.path.isfile(os.path.join(ws, 'data', 'seed.json'))


def test_python_mode_still_allows_modules(ws):
    out = execute('write_file',
                  {'path': 'helpers.py', 'content': 'def double(x):\n    return x * 2\n'},
                  _ctx(ws, 'python'))
    assert out.startswith('created helpers.py')
    assert os.path.isfile(os.path.join(ws, 'helpers.py'))
