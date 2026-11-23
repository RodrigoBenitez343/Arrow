"""A loop-back must re-arm the loop HEAD, not deadlock the cycle.

Regression for the LinkedIn run (automation.log 17:43:13): the parent chain
was  head(web_sequence) -> conditional -> repair(chain_import) -> head.  The
conditional took its TRUE branch, the repair chain failed, the back-edge
reset the whole cycle, and then EVERY member waited on another member that
had just been un-completed:

    [DEP-CHECK] Node HEAD: gating conditional COND was reset by a loop-back
                and has not decided yet - waiting
    [STALL-DEADEND] Remaining: HEAD(web_sequence), EXIT(web_sequence),
                    COND(conditional), IMP(chain_import)

The head is the loop's entry point: a reset verdict from inside its own cycle
must not hold it.  Dependents OUTSIDE the reset subgraph must still wait for
the fresh verdict.

Run:  python -m pytest LoOper/tests/test_loop_pending_gate.py
"""

from player.multi_sequence.worflow_interpreter_modules.executor_modules.core import (
    WorkflowExecutor,
)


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


def _inp(src, port='output'):
    # input_port is the DESTINATION port name; every exec edge lands on 'input'.
    return {'from_node': src, 'output_type': port, 'input_port': 'input'}


def _node(ntype, inputs=(), connections=None):
    return {
        'type': ntype,
        'connections': connections or {},
        'inputs': list(inputs),
        'data': {},
    }


def _cycle_graph():
    """head -> conditional -> repair -> head, plus one outside dependent."""
    return {
        'ENTRY': _node('chain_import'),
        'HEAD': _node(
            'web_sequence',
            [_inp('COND', 'false'), _inp('IMP'), _inp('ENTRY')],
            {'output': [{'node_id': 'COND'}],
             'entity_exhausted': [{'node_id': 'EXIT'}]},
        ),
        'COND': _node(
            'conditional',
            [_inp('HEAD')],
            {'true': [{'node_id': 'IMP'}, {'node_id': 'SIDE'}],
             'false': [{'node_id': 'HEAD'}]},
        ),
        'IMP': _node('chain_import', [_inp('COND', 'true')],
                     {'output': [{'node_id': 'HEAD'}]}),
        'EXIT': _node('web_sequence', [_inp('HEAD', 'entity_exhausted')]),
        'SIDE': _node('web_sequence', [_inp('COND', 'true')]),
    }


def _reset_executor():
    ex = WorkflowExecutor(_cycle_graph(), None, _FakeLLM(), None)
    ex._pending_decisions = {'COND'}
    ex._loop_path_nodes = {'HEAD', 'COND', 'IMP'}
    return ex


def test_head_is_rearmed_by_a_loop_back():
    ex = _reset_executor()
    assert ex._are_all_dependencies_satisfied('HEAD', {'ENTRY'}) is True, (
        "the loop head must re-run: its own cycle's pending verdict cannot "
        "hold the node the loop re-enters through"
    )


def test_dependent_outside_the_loop_path_still_waits():
    ex = _reset_executor()
    assert ex._are_all_dependencies_satisfied('SIDE', {'ENTRY'}) is False, (
        "a node outside the reset subgraph must still wait for the fresh verdict"
    )


def test_loop_path_clears_once_verdicts_settle():
    ex = _reset_executor()
    ex._are_all_dependencies_satisfied('SIDE', {'ENTRY', 'COND'})
    assert not ex._pending_decisions
    assert ex._loop_path_nodes == set(), (
        "a settled loop must not keep exempting stale path members"
    )
