"""Tests for Code-node WEB mode (JavaScript in the shared browser).

Contract:
- a node without ``code_language`` keeps running Python (every old chain);
- ``code_language`` 'js'/'javascript'/'web' routes the node to the SHARED
  browser driver (``ensure_workbench_session``), never to the Python ``exec``;
- the script receives ``input_data``/``args`` and returns ``result``;
  ``console.log`` lines become the terminal output;
- a returned object also exposes the declared output ports by key, and the
  result is mirrored into the port store like the Python path;
- an isolated (disposable) browser run is a hard error, not a silent
  fallback onto another profile;
- a failing script goes out of the 'error' port.

Run:  python -m pytest LoOper/tests/test_code_node_web_mode.py
"""
import sys

import pytest

from player.code_agent_ops.constants import code_language
from player.multi_sequence.worflow_interpreter_modules.executor_modules import (
    code_ops,
)
from player.multi_sequence.worflow_interpreter_modules.executor_modules.core import (
    WorkflowExecutor,
)


# ---------------------------------------------------------------------------
# Fakes
# ---------------------------------------------------------------------------


class _FakeLLM:
    def __init__(self):
        self.variables = {}
        self.workflow_graph = None

    def get_variable(self, name, default=None):
        return self.variables.get(name, default)

    def set_variable(self, name, value):
        self.variables[name] = value

    def get_all_variables(self):
        return dict(self.variables)


class _StubFallback:
    """fallback_handler with no path_resolver."""


class _FakeDriver:
    """Records the script and replays a canned return value."""

    def __init__(self, payload=None, raises=None):
        self.payload = payload
        self.raises = raises
        self.scripts = []
        self.args = []
        self.script_timeout = None

    def set_script_timeout(self, seconds):
        self.script_timeout = seconds

    def execute_script(self, script, *args):
        self.scripts.append(script)
        self.args.append(args)
        if self.raises is not None:
            raise self.raises
        return self.payload


class _FakeWebSession:
    SHARED_WEB_SCOPE = 'default'

    def __init__(self, driver):
        self.driver = driver
        self.scopes = []

    def ensure_workbench_session(self, chain_key=None):
        self.scopes.append(chain_key)
        return self.driver


class _FakeSequenceExecutor:
    def __init__(self, web_chain_key=None, web_profile_key=None,
                 web_isolated=False):
        self.web_chain_key = web_chain_key
        self.web_profile_key = web_profile_key
        self.web_isolated = web_isolated


def _make_node(code, language=None, input_vars=None, output_vars=None,
               inputs=None, output_variable='result'):
    data = {
        'code': code,
        'file_path': '',
        'execute_on_input': True,
        'output_variable': output_variable,
        'timeout': 10,
        'input_vars': input_vars or [],
        'output_vars': output_vars or [],
    }
    if language is not None:
        data['code_language'] = language
    return {
        'type': 'code',
        'id': 'code1',
        'node_id': 'code1',
        'data': data,
        'inputs': inputs or [],
    }


@pytest.fixture
def exe(tmp_path):
    executor = WorkflowExecutor({}, None, _FakeLLM(), _StubFallback())
    executor.chain_id = 'test_chain'
    executor._runtime_initialized = True
    executor._chain_runtime_dir = str(tmp_path / 'runtime')
    executor._venv_python = sys.executable
    executor._ensure_chain_venv = lambda: None
    executor._install_code_dependencies = lambda code_str, local_dirs=None: {
        'installed': [], 'failed': [], 'skipped': [],
        'pip_stdout': '', 'pip_stderr': '',
    }
    return executor


@pytest.fixture
def fake_web(monkeypatch):
    """Install a fake web session module and return it."""

    def install(driver):
        session = _FakeWebSession(driver)
        monkeypatch.setattr(code_ops, '_web_session', lambda: session)
        return session

    return install


# ---------------------------------------------------------------------------
# Language property
# ---------------------------------------------------------------------------


def test_code_language_defaults_to_python():
    assert code_language({}) == 'python'
    assert code_language({'code_language': ''}) == 'python'
    assert code_language({'code_language': 'python'}) == 'python'


def test_code_language_js_aliases():
    assert code_language({'code_language': 'js'}) == 'js'
    assert code_language({'code_language': 'JavaScript'}) == 'js'
    assert code_language({'code_language': 'web'}) == 'js'


# ---------------------------------------------------------------------------
# Python stays the default
# ---------------------------------------------------------------------------


def test_python_node_still_runs_in_process(exe, fake_web):
    """A node with no code_language never touches the browser."""
    driver = _FakeDriver(payload={'__looper': 'WRONG', 'logs': []})
    session = fake_web(driver)
    node = _make_node('result = 2 + 2')
    exe._execute_code_node(node, stop_flag=lambda: False)
    assert exe.llm_executor.get_variable('node_code1_result') == 4
    assert session.scopes == []      # the browser was never resolved


# ---------------------------------------------------------------------------
# WEB mode
# ---------------------------------------------------------------------------


def test_js_node_runs_in_shared_browser(exe, fake_web):
    driver = _FakeDriver(payload={'__looper': 'Bob', 'logs': ['found: Bob']})
    session = fake_web(driver)
    node = _make_node(
        'var el = document.querySelector("#name");\n'
        'console.log("found: " + el.textContent);\n'
        'result = el.textContent;',
        language='js',
        input_vars=[{'name': 'html', 'type': 'string'}],
        inputs=[{'from_node': 'web1', 'output_type': 'ctx_out',
                 'input_port': 'html'}],
    )
    exe.port_store.set_output('test_chain', 'web1', 'ctx_out', '<p>Bob</p>')

    nxt = exe._execute_code_node(node, stop_flag=lambda: False)

    assert nxt == '__done__'
    assert session.scopes == ['default']          # the app-wide shared browser
    script = driver.scripts[0]
    assert 'querySelector("#name")' in script
    assert 'var html = __vars[' in script         # wired port is a JS local
    assert '__done(result)' in script
    assert driver.args[0][3] == {'html': '<p>Bob</p>'}
    assert exe.llm_executor.get_variable('node_code1_result') == 'Bob'
    assert exe.llm_executor.get_variable('node_code1_terminal_output') == \
        'found: Bob'
    assert exe.port_store.get_output('test_chain', 'code1', 'output') == 'Bob'


def test_js_node_receives_input_data_port(exe, fake_web):
    """The base 'input' edge feeds input_data (never a JS local)."""
    driver = _FakeDriver(payload={'__looper': 'ok', 'logs': []})
    fake_web(driver)
    exe.port_store.set_output('test_chain', 'in1', 'data', 'PAYLOAD')
    node = _make_node(
        'result = input_data === "PAYLOAD" ? "ok" : "bad";',
        language='js',
        inputs=[{'from_node': 'in1', 'output_type': 'data',
                 'input_port': 'input'}],
    )
    exe._execute_code_node(node, stop_flag=lambda: False)
    assert driver.args[0][0] == 'PAYLOAD'
    assert 'var input =' not in driver.scripts[0]


def test_js_node_custom_output_variable(exe, fake_web):
    driver = _FakeDriver(payload={'__looper': 41, 'logs': []})
    fake_web(driver)
    node = _make_node('answer = 41;', language='js',
                      output_variable='answer')
    exe._execute_code_node(node, stop_flag=lambda: False)
    assert 'typeof answer' in driver.scripts[0]
    assert exe.llm_executor.get_variable('node_code1_result') == 41


def test_js_node_named_outputs_from_object(exe, fake_web):
    driver = _FakeDriver(payload={'__looper': {'total': 7, 'label': 'x'},
                                  'logs': []})
    fake_web(driver)
    node = _make_node('result = {total: 7, label: "x"};', language='js',
                      output_vars=[{'name': 'total', 'type': 'int'},
                                   {'name': 'label', 'type': 'string'}])
    exe._execute_code_node(node, stop_flag=lambda: False)
    assert exe.port_store.get_output('test_chain', 'code1', 'total') == 7
    assert exe.port_store.get_output('test_chain', 'code1', 'label') == 'x'
    assert exe.llm_executor.get_variable('node_code1_output_total') == 7


def test_js_node_uses_the_chain_browser_scope(exe, fake_web):
    """GUI playback: the code node rides on the chain's own web scope."""
    driver = _FakeDriver(payload={'__looper': 'ok', 'logs': []})
    session = fake_web(driver)
    exe.sequence_executor = _FakeSequenceExecutor(web_chain_key='chain-42')
    node = _make_node('result = "ok";', language='js')
    exe._execute_code_node(node, stop_flag=lambda: False)
    assert session.scopes == ['chain-42']


def test_js_node_failure_goes_to_error_port(exe, fake_web):
    fake_web(_FakeDriver(raises=RuntimeError('javascript error: boom')))
    node = _make_node('result = nope();', language='js',
                      inputs=[], output_vars=[])
    node['connections'] = {'error': [{'node_id': 'handler'}]}
    assert exe._execute_code_node(node, stop_flag=lambda: False) == 'handler'
    assert node['last_output_port'] == 'error'
    assert 'boom' in exe.llm_executor.get_variable('node_code1_error')


def test_js_node_refuses_isolated_browser(exe, fake_web):
    """An isolated (recording) run has no shared browser to hijack."""
    driver = _FakeDriver(payload={'__looper': 'ok', 'logs': []})
    session = fake_web(driver)
    exe.sequence_executor = _FakeSequenceExecutor(web_isolated=True)
    node = _make_node('result = "ok";', language='js')
    assert exe._execute_code_node(node, stop_flag=lambda: False) is None
    assert session.scopes == []
    assert 'isolated' in exe.llm_executor.get_variable('node_code1_error')
