"""Describing a chain ONE CONNECTION AT A TIME.

A whole-canvas prompt does not fit a small local model, and the point of the
staged pass is that nothing has to fit: nodes are read from their own settings,
and the model is asked one wire at a time — source node, target node, ports.

These tests pin the contract:

* one model call per wire, one per ARTIFACT step (recording or code: what it
  achieves) and one for the chain summary — never one for a part;
* every wire prompt is small and carries exactly one WIRE line;
* every node still gets its sentence, with no model at all;
* there is ONE box, it holds the whole chain, and its text is the summary —
  what the automation is FOR, not a transcript of the clicks inside it;
* an unanswered wire is reported, and the rest of the pass still lands.

Run:  python -m pytest LoOper/tests/test_builder_staged_describe.py
"""

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest  # noqa: E402


def _chain(count=4):
    """A linear chain of *count* input nodes, wired exec -> exec."""
    from player.builder import ports
    from player.builder.snapshot import Edge, NodeView, PortView, Snapshot

    nodes, edges = {}, []
    for index in range(count):
        node_id = '0x%02d' % index
        nodes[node_id] = NodeView(
            id=node_id, type='input', name='step %d' % index, role='VALUE',
            position=(0.0, float(index * 100)),
            properties={'label': 'value %d' % index, 'passthrough': True},
            inputs=[PortView('input', 'in', ports.EXEC_IN, 'run', [])],
            outputs=[PortView('output', 'out', ports.EXEC_OUT, 'hand on', [])],
        )
        if index:
            edges.append(Edge(src_id='0x%02d' % (index - 1), src_port='output',
                              src_role=ports.EXEC_OUT, dst_id=node_id,
                              dst_port='input', dst_role=ports.EXEC_IN,
                              kind='exec'))
    return Snapshot(nodes=nodes, edges=edges, order=list(nodes))


def _recording_chain(tmp_path):
    """One desktop sequence node, replaying a three-action recording."""
    import json

    from player.builder import ports
    from player.builder.snapshot import NodeView, PortView, Snapshot

    path = tmp_path / 'three-tabs.json'
    path.write_text(json.dumps({'actions': [
        {'type': 'click', 'element': {'name': 'New tab'}},
        {'type': 'click', 'element': {'name': 'New tab'}},
        {'type': 'click', 'element': {'name': 'New tab'}},
    ]}), encoding='utf-8')
    node = NodeView(
        id='0x10', type='sequence', name='three-tabs.json', role='ACTION',
        position=(0.0, 0.0), properties={'sequence_file': str(path)},
        inputs=[PortView('input', 'in', ports.EXEC_IN, 'run', [])],
        outputs=[PortView('output', 'out', ports.EXEC_OUT, 'hand on', [])],
    )
    return Snapshot(nodes={'0x10': node}, edges=[], order=['0x10'])


class _Model:
    """A stand-in for the model: records every prompt, answers in turn."""

    def __init__(self, fail_on=None):
        self.prompts = []
        self.systems = []
        self._fail_on = fail_on or ()

    def __call__(self, prompt, system, settings=None):
        self.prompts.append(prompt)
        self.systems.append(system)
        for needle in self._fail_on:
            if needle in prompt:
                raise RuntimeError('gateway is down')
        return 'Outcome %d of the wire.' % len(self.prompts)


def test_one_model_call_per_connection_never_one_for_the_chain():
    from player.builder import staged

    snap = _chain(4)                      # 3 execution wires
    model = _Model()
    result = staged.describe(snap, model)

    assert result['total'] == 3
    assert result['done'] == 3
    assert result['failed'] == []
    # 3 wires + 1 summary for the chain.  A whole-chain prompt would be ONE.
    wire_prompts = [p for p in model.prompts if 'WIRE:' in p]
    assert len(wire_prompts) == 3, model.prompts
    assert len(model.prompts) == 4, model.prompts
    assert 'THE CHAIN, IN BOXES' in model.prompts[-1]

    for prompt in wire_prompts:
        assert prompt.count('WIRE:') == 1, prompt
        assert prompt.count('SOURCE ') == 1 and prompt.count('TARGET ') == 1
        # Small on purpose: two node summaries and the wire between them.
        assert len(prompt) < 1200, len(prompt)


def test_a_recording_is_asked_what_it_achieves_not_what_it_clicks(tmp_path):
    """"Clicks New tab ×3" is the mechanism; "opens a tab per link" is what a
    reader needs.  The meaning has no deterministic source, so it is asked for
    ONCE per recording and kept in front of the actions."""
    from player.builder import staged

    snap = _recording_chain(tmp_path)
    model = _Model()
    result = staged.describe(snap, model)

    intent_prompts = [p for p in model.prompts if 'WHAT THE RECORDING REPLAYS' in p]
    assert len(intent_prompts) == 1, model.prompts
    assert 'clicks "New tab"' in intent_prompts[0], intent_prompts[0]

    line = {entry['node']: entry['does'] for entry in result['flow']['nodes']}['0x10']
    assert line.startswith('Outcome 1 of the wire.'), line
    assert 'actions:' in line and 'clicks "New tab"' in line, line
    assert result['failed'] == []


def test_the_intent_is_not_trimmed_and_follows_the_step_size():
    """No clamping: a long answer for a long step is kept as the model wrote
    it.  Length is the step's business — the PROMPT says a one-action step is a
    phrase and an eight-action step names eight outcomes."""
    from player.builder import staged

    one = staged.intent_prompt('clicks "New tab"', 1)
    many = staged.intent_prompt(('clicks "New tab", clicks "New tab", '
                                 'types "job"'), 8)
    assert '1 action(s)' in one and 'a phrase' in one, one
    assert '8 action(s)' in many and '8 actions' in many, many
    assert 'No padding' in staged._INTENT_SYSTEM
    assert 'as many words as the step itself needs' in staged._INTENT_SYSTEM


def _llm_snapshot(prompt='Summarise the intake notes verbatim',
                  system='', description='', orchestrator=False):
    """One LLM node, nothing else: the smallest chain an intent call can run
    over."""
    from player.builder import ports
    from player.builder.snapshot import NodeView, PortView, Snapshot

    node = NodeView(
        id='0x20', type='llm', name='LLM', role='THINK', position=(0.0, 0.0),
        properties={'prompt': prompt, 'system_message': system,
                    'model': 'qwen3.8:2b', 'description': description,
                    'orchestrator_mode': orchestrator},
        inputs=[PortView('input', 'in', ports.EXEC_IN, 'run', [])],
        outputs=[PortView('output', 'out', ports.EXEC_OUT, 'hand on', [])])
    return Snapshot(nodes={'0x20': node}, edges=[], order=['0x20'])


class _PurposeModel:
    """Answers the LLM intent call with a purpose clause; everything else
    plainly.  Records every prompt so a call that must NOT happen is visible."""

    def __init__(self):
        self.prompts = []

    def __call__(self, prompt, system, settings=None):
        self.prompts.append(prompt)
        if 'PROMPT:' in prompt:
            return 'turns the intake notes into a verbatim list'
        return 'The chain summarises the intake notes.'


def test_an_llm_node_is_asked_what_its_prompt_asks_for():
    """'writes text with the model X — from "<first words>"' is the mechanism;
    what the step is FOR has no deterministic source, so it is asked for once
    per node — over the node's OWN prompt — and kept in front of the mechanism.
    Without it the per-wire pass, given only the mechanism, invented purposes
    (measured: a summarisation step described as a classifier)."""
    from player.builder import staged

    model = _PurposeModel()
    result = staged.describe(_llm_snapshot(), model)

    intent_prompts = [p for p in model.prompts if 'PROMPT:' in p]
    assert len(intent_prompts) == 1, model.prompts
    assert 'Summarise the intake notes verbatim' in intent_prompts[0], \
        intent_prompts[0]
    line = result['flow']['nodes'][0]['does']
    assert line.startswith('turns the intake notes into a verbatim list —'), line
    assert 'qwen3.8:2b' in line, line
    assert result['failed'] == []


def test_an_orchestrator_llm_node_gets_no_intent_call():
    """Its purpose is the wired goal — deterministic — and its sentence never
    reads the description an intent call would write."""
    from player.builder import staged

    model = _PurposeModel()
    staged.describe(_llm_snapshot(orchestrator=True), model)
    assert not [p for p in model.prompts if 'PROMPT:' in p], model.prompts


def test_an_llm_node_with_no_prompt_gets_no_intent_call():
    """Nothing to read: the digest reports the gap, a purpose is not invented."""
    from player.builder import staged

    model = _PurposeModel()
    staged.describe(_llm_snapshot(prompt='', system=''), model)
    assert not [p for p in model.prompts if 'PROMPT:' in p], model.prompts


def test_an_authored_llm_description_blocks_the_intent_call():
    """The author's own wording wins, exactly as for a recording or a code
    node: a description the user typed is never overwritten by a pass."""
    from player.builder import staged

    model = _PurposeModel()
    staged.describe(_llm_snapshot(description='Greet the patient politely'),
                    model)
    assert not [p for p in model.prompts if 'PROMPT:' in p], model.prompts


def test_a_derived_llm_purpose_is_refreshed_not_treated_as_authorship():
    """The panel copies the rendered line into ``description``; the next pass
    must read it as its OWN output (purpose clause + mechanism seam) and ask
    again — otherwise a prompt edited after the first describe keeps the old
    purpose forever."""
    from player.builder import staged

    stored = ('turns the intake notes into a verbatim list — writes text with '
              'the model "qwen3.8:2b" — from "Summarise the intake notes"')
    model = _PurposeModel()
    result = staged.describe(_llm_snapshot(description=stored), model)

    assert len([p for p in model.prompts if 'PROMPT:' in p]) == 1, model.prompts
    line = result['flow']['nodes'][0]['does']
    # The sentence appears once: the stored purpose is not quoted into itself.
    assert line.count('writes text with') == 1, line
    assert line.startswith('turns the intake notes into a verbatim list —'), line


def test_a_code_node_is_asked_what_its_code_does():
    """A code node's line used to be the first non-comment line — `runs Python:
    import os, json` — so the custom code inside it was never described."""
    from player.builder import ports, staged
    from player.builder.snapshot import NodeView, PortView, Snapshot

    code = ('import os, json\n'
            "path = os.path.join(os.path.expanduser('~'), '.counter.json')\n"
            "result = json.load(open(path))['count'] + 1")
    node = NodeView(
        id='0x2', type='code', name='counter', role='COMPUTE',
        position=(0.0, 0.0), properties={'code': code},
        inputs=[PortView('input', 'in', ports.EXEC_IN, 'run', [])],
        outputs=[PortView('output', 'out', ports.EXEC_OUT, 'hand on', [])])
    snap = Snapshot(nodes={'0x2': node}, edges=[], order=['0x2'])

    model = _Model()
    result = staged.describe(snap, model)

    asked = [p for p in model.prompts if 'WHAT THE STEP RUNS' in p]
    assert len(asked) == 1, model.prompts
    assert '.counter.json' in asked[0], asked[0]   # the code itself was read

    line = {e['node']: e['does'] for e in result['flow']['nodes']}['0x2']
    # The facts call answered first; the naming call is what becomes the line.
    assert line.startswith('Outcome 2 of the wire.'), line
    assert 'runs Python' in line, line
    assert result['failed'] == []


def test_a_code_node_shows_the_code_that_runs_and_names_the_helpers():
    """A per-piece pass wrote notes like "loads a page headless", and the step
    was then described by its plumbing ("uses a web driver").  The code that
    FIRES goes to the model as it is; helpers are only named, never read."""
    from player.builder import ports, staged
    from player.builder.snapshot import NodeView, PortView, Snapshot

    code = ("def main():\n"
            "    rows = load()\n"
            "    return clean(rows)\n"
            "\n"
            "def load():\n"
            "    return read_lines('in.csv')\n"
            "\n"
            "def clean(rows):\n"
            "    return [r for r in rows if r.strip()]\n")
    node = NodeView(
        id='0x3', type='code', name='pipeline', role='COMPUTE',
        position=(0.0, 0.0), properties={'code': code},
        inputs=[PortView('input', 'in', ports.EXEC_IN, 'run', [])],
        outputs=[PortView('output', 'out', ports.EXEC_OUT, 'hand on', [])])
    snap = Snapshot(nodes={'0x3': node}, edges=[], order=['0x3'])

    model = _Model()
    staged.describe(snap, model)

    asked = [p for p in model.prompts if 'WHAT RUNS WHEN THE STEP FIRES' in p]
    assert len(asked) == 1, model.prompts    # ONE call reads the program
    prompt = asked[0]
    assert 'rows = load()' in prompt and 'clean(rows)' in prompt, prompt
    assert 'read_lines' not in prompt, prompt        # helper body stays out
    assert 'def main():' in prompt, prompt
    # Source, not prose: a collapsed `def main(): rows = …` cannot be read.
    assert '\n    rows = load()' in prompt, repr(prompt)
    # A roster of helper names is answered one block per name, so there is none.
    assert 'BY NAME ONLY' not in prompt and 'def load' not in prompt, prompt
    assert 'Fill INPUT, DOES and OUTPUT' in prompt, prompt

    # A 3B model cannot read code AND abstract it in one answer: the facts
    # call answers first, and the naming call sees only those facts.
    named = [p for p in model.prompts if 'WHAT THE STEP LITERALLY DOES' in p]
    assert len(named) == 1, model.prompts
    assert 'Outcome 1 of the wire.' in named[0], named[0]
    assert 'rows = load()' not in named[0], named[0]
    assert 'ONE clause' in named[0] and 'the value it leaves' in named[0], \
        named[0]


def test_a_name_that_mentions_the_plumbing_is_asked_once_more():
    """Measured: a whole scraper came out as "extracts meaningful paragraphs
    from a BeautifulSoup object" — a helper's job named by its library.  The
    answer is checked against the code's own names and asked again ONCE."""
    from player.builder import staged

    code = ("from bs4 import BeautifulSoup\n"
            "def meaningful_paragraphs(soup):\n"
            "    return []\n"
            "def main():\n"
            "    meaningful_paragraphs(BeautifulSoup('', 'html.parser'))\n")
    assert staged._plumbing(
        code, 'extracts paragraphs from a BeautifulSoup object') \
        == ['BeautifulSoup'], staged._plumbing(
            code, 'extracts paragraphs from a BeautifulSoup object')
    # A plain sentence that names none of it is not touched.
    assert staged._plumbing(code, 'scrapes the company site') == []

    answers = iter(['extracts paragraphs from a BeautifulSoup object',
                    'scrapes the site and copies a summary to the clipboard'])
    seen = []

    def model(prompt, system, settings=None):
        seen.append(prompt)
        return next(answers)

    got = staged._named(code, 'NAME IT', model, None)

    assert got == 'scrapes the site and copies a summary to the clipboard'
    assert len(seen) == 2, seen          # one retry, never a loop
    assert 'You named BeautifulSoup' in seen[1], seen[1]
    assert seen[1].startswith('NAME IT'), seen[1]


def test_a_name_that_drops_the_clipboard_hand_over_is_asked_once_more():
    """Measured: a scraper that puts the email it finds back on the clipboard
    was described as its opening guard — "leaves the url taken from the
    clipboard, or puts invalid url back".  The hand-over is IN the source, so
    the prompt states it and the answer must say it."""
    from player.builder import staged

    code = ("import pyperclip\n"
            "def main():\n"
            "    url = pyperclip.paste()\n"
            "    if not url:\n"
            "        pyperclip.copy('invalid url')\n"
            "    email = find_email(url)\n"
            "    pyperclip.copy(email)\n")
    parts = staged.code_parts(code)
    prompt = staged.code_entry_prompt(parts, staged._entry_position(parts))
    assert 'This code reads the clipboard and puts its result back on the ' \
        'clipboard.' in prompt, prompt

    answers = iter(['leaves the url taken from the clipboard, or puts invalid '
                    'url back on the clipboard and stops',
                    'scrapes the site and puts its email back on the clipboard'])
    seen = []

    def model(p, system, settings=None):
        seen.append(p)
        return next(answers)

    got = staged._named(code, prompt, model, None)

    assert got == 'scrapes the site and puts its email back on the clipboard'
    assert len(seen) == 2, seen          # the early exit is not the step
    assert 'You described its early exit' in seen[1], seen[1]


def test_a_clean_name_costs_no_retry():
    from player.builder import staged

    seen = []

    def model(prompt, system, settings=None):
        seen.append(prompt)
        return 'scrapes the company site and copies a summary'

    got = staged._named('import os\n', 'NAME IT', model, None)

    assert got == 'scrapes the company site and copies a summary'
    assert len(seen) == 1, seen


def test_the_piece_that_fires_is_the_one_read():
    """Top level alone calls main: main is what the step does, not the call."""
    from player.builder import staged

    parts = [{'head': '# top level — what runs first', 'body': 'main()'},
             {'head': '- helper()', 'body': 'pass'},
             {'head': '- main() calls helper', 'body': "helper()"}]
    prompt = staged.code_entry_prompt(parts, staged._entry_position(parts))

    assert '- main():' not in prompt, prompt            # the source, not a row
    assert 'helper()' in prompt and 'def ' not in prompt, prompt
    assert 'Fill INPUT, DOES and OUTPUT' in prompt, prompt


def test_a_flat_script_is_still_one_call():
    """Nothing to decompose: one call, as before."""
    from player.builder import staged

    assert staged.code_parts('x = 1\nprint(x)') == []
    assert staged.code_parts('const x = document.querySelector("#go");') is None, \
        'not Python: the source is handed over as it is'
    # Indentation survives: `_clip` collapsed it into one unreadable line.
    flat = staged.code_prompt('for r in rows:\n    print(r)\n')
    assert '\n    print(...)' in flat, repr(flat)   # the string is just noise
    assert 'for r in rows:' in flat, repr(flat)
    # Over the limit BOTH ends survive: the result is handed over at the end.
    long_code = 'first = 1\n' + 'x = 2\n' * 99 + 'pyperclip.copy(result)\n'
    cut = staged._clip_block(long_code, 120)
    assert cut.startswith('first = 1') and cut.rstrip().endswith('copy(result)'), \
        repr(cut)
    assert '(middle clipped)' in cut, repr(cut)


def test_the_box_and_summary_never_repeat_the_sentence_stored_last_run():
    """The snapshot is taken BEFORE the new sentence is written, so its node
    still carries last run's wording.  The box fell back to that wording and
    the summary repeated it: an old "extracts and prints a valid about URL"
    survived a re-describe inside the chain summary."""
    from player.builder import ports, staged
    from player.builder.snapshot import NodeView, PortView, Snapshot

    stale = ('Extracts and prints a valid about URL from an HTML soup based on '
             'hints provided — runs Python')
    node = NodeView(
        id='0x4', type='code', name='scraper', role='COMPUTE',
        position=(0.0, 0.0),
        properties={'code': 'result = 1', 'description': stale},
        inputs=[PortView('input', 'in', ports.EXEC_IN, 'run', [])],
        outputs=[PortView('output', 'out', ports.EXEC_OUT, 'hand on', [])])
    snap = Snapshot(nodes={'0x4': node}, edges=[], order=['0x4'])

    model = _Model()
    result = staged.describe(snap, model)

    summary_prompt = model.prompts[-1]
    assert 'Extracts and prints' not in summary_prompt, summary_prompt
    assert 'Outcome 2 of the wire.' in summary_prompt, summary_prompt
    assert stale not in result['flow']['sections'][0]['note'], \
        result['flow']['sections'][0]['note']


def test_an_authored_sentence_is_never_re_asked(tmp_path):
    """The author's words win (``flow.complete``), so neither a recording nor a
    code node with a ``description`` costs a call."""
    from player.builder import staged

    snap = _recording_chain(tmp_path)
    snap.nodes['0x10'].properties['description'] = 'fills the saved job form'
    model = _Model()
    result = staged.describe(snap, model)

    assert not [p for p in model.prompts if 'WHAT THE RECORDING REPLAYS' in p]
    line = {e['node']: e['does'] for e in result['flow']['nodes']}['0x10']
    assert line.startswith('fills the saved job form'), line


def test_redescribing_rewrites_a_sentence_the_pass_wrote_itself(tmp_path):
    """The panel copies the rendered line into the node's ``description``
    (``_write_descriptions``).  The next pass must read it as its OWN output:
    reading it as an authored intent skipped every node, so re-describing a
    chain changed nothing, and appending the mechanism again put the same
    sentence in one label three times (measured on a real chain)."""
    from player.builder import artifacts, staged

    snap = _recording_chain(tmp_path)
    props = snap.nodes['0x10'].properties
    detail = artifacts.describe('sequence', props)['text']
    props['description'] = 'opens a tab per job link — actions: ' + detail

    model = _Model()
    result = staged.describe(snap, model)

    assert [p for p in model.prompts if 'WHAT THE RECORDING REPLAYS' in p], \
        'the pass wrote this sentence, so it may write it again'
    line = {e['node']: e['does'] for e in result['flow']['nodes']}['0x10']
    assert line.startswith('Outcome 1 of the wire.'), line
    assert line.count(' — actions: ') == 1, line


def test_the_intent_call_reads_the_actions_not_the_old_sentence(tmp_path):
    """A stored sentence carries the intent written last time.  Feeding it back
    as "what the recording replays" made a small model hand the same padded
    wording over again — re-describing looked like a no-op.  Only the artifact
    goes to the model."""
    from player.builder import artifacts, staged

    snap = _recording_chain(tmp_path)
    props = snap.nodes['0x10'].properties
    detail = artifacts.describe('sequence', props)['text']
    props['description'] = ('This step focuses the user\'s attention on the tab '
                            'strip to facilitate opening — actions: ' + detail)

    model = _Model()
    staged.describe(snap, model)

    prompt = [p for p in model.prompts
              if 'WHAT THE RECORDING REPLAYS' in p][0]
    assert 'clicks "New tab"' in prompt, prompt
    assert 'focuses' not in prompt and 'actions:' not in prompt, prompt


def test_a_failed_intent_call_keeps_the_actions(tmp_path):
    """One unanswered call must not cost the step its sentence."""
    from player.builder import staged

    model = _Model(fail_on=('WHAT THE RECORDING REPLAYS',))
    result = staged.describe(_recording_chain(tmp_path), model)

    line = {entry['node']: entry['does'] for entry in result['flow']['nodes']}['0x10']
    assert 'clicks "New tab"' in line, line
    assert any('recording' in str(label) for label, _error in result['failed']), \
        result['failed']


def test_the_written_intent_survives_a_file_refresh(tmp_path):
    """The intent is prose a refresh cannot derive again, so the stored line
    carries the stamp of the node version it was written for."""
    from player.builder import flow as bflow
    from player.builder import staged

    snap = _recording_chain(tmp_path)
    described = staged.describe(snap, _Model())['flow']['nodes']
    stamp = described[0]['stamp']
    assert stamp, described

    chain = {'sequences': [{'node_id': '0x10', 'sequence_file': str(
        tmp_path / 'three-tabs.json')}]}
    refreshed = bflow.complete_static(chain, {'nodes': described})
    assert 'Outcome 1 of the wire.' in refreshed['nodes'][0]['does'], refreshed


def test_every_node_says_what_it_does_with_no_model_at_all():
    from player.builder import staged

    snap = _chain(4)
    result = staged.describe(snap, _Model())

    described = {entry['node']: entry['does'] for entry in result['flow']['nodes']}
    assert set(described) == set(snap.nodes)
    assert all(text for text in described.values()), described
    assert 'value 2' in described['0x02'], described['0x02']


def test_the_one_box_holds_the_whole_chain_and_prints_the_summary():
    """A box per part recited that part's clicks.  There is ONE box now, and
    what it says is the chain's summary: what the automation is FOR."""
    from player.builder import staged

    snap = _chain(4)
    model = _Model()
    result = staged.describe(snap, model)
    boxes = result['flow']['sections']

    assert len(boxes) == 1, 'one box, the whole chain'
    assert set(boxes[0]['nodes']) == set(snap.nodes)
    assert boxes[0]['note'].strip(), boxes[0]['title']
    assert boxes[0]['note'] == result['flow']['summary'], \
        'the box prints the summary, not a transcript of the wires'

    prompt = model.prompts[-1]
    assert 'value 0' in prompt                     # a member's own sentence
    assert '{"' not in prompt and 'node_id' not in prompt, prompt


def test_the_summary_gets_the_whole_chain_not_only_the_box():
    """A summary built from the box note alone recites it: it clicks Apply,
    then it fills the form… and never says what the automation is FOR.  The
    call gets the order, one line per node and the wiring's own defects."""
    from player.builder import staged

    model = _Model()
    result = staged.describe(_chain(4), model)
    prompt = model.prompts[-1]

    assert 'CHAIN ORDER: ' in prompt
    assert 'WHAT EACH NODE DOES:' in prompt
    assert 'step 2' in prompt, prompt          # a per-node line, not just a box
    assert 'Outcome 1 of the wire.' in prompt  # ...and the box's own words
    assert result['flow']['summary'] == 'Outcome 4 of the wire.'
    # Still a small prompt: 4 wires' words, no canvas dump.
    assert len(prompt) < 6000, len(prompt)


def test_a_failed_summary_call_keeps_a_note():
    """One failed call must not leave an empty frame on the canvas."""
    from player.builder import staged

    model = _Model(fail_on=('WHAT EACH NODE DOES:',))
    result = staged.describe(_chain(4), model)

    assert [box['note'] for box in result['flow']['sections'] if box['note']]
    assert any('summary' in str(error) or 'gateway' in error
               for _label, error in result['failed']), result['failed']


def test_an_unanswered_wire_is_reported_and_the_pass_continues():
    from player.builder import staged

    snap = _chain(4)
    model = _Model(fail_on=('0x01.out',))
    result = staged.describe(snap, model)

    assert result['done'] == 2, result
    assert len(result['failed']) == 1
    label, error = result['failed'][0]
    assert '0x01' in label and 'gateway is down' in error
    # The nodes are still described, and the boxes still exist.
    assert {entry['node'] for entry in result['flow']['nodes']} == set(snap.nodes)
    assert result['flow']['sections']


def test_the_produced_flow_is_valid_metadata():
    """What the pass hands the panel must survive the same validation a model
    answer goes through, or the chain would be left undescribed."""
    from player.builder import flow as bflow
    from player.builder import staged

    metadata = bflow.normalise(staged.describe(_chain(4), _Model())['flow'])

    assert metadata['summary']
    assert metadata['sections'] and metadata['nodes']
    assert len(metadata['sections']) == 1, 'the box is the chain'


def test_cancelling_stops_the_pass_between_wires():
    from player.builder import staged

    model = _Model()
    seen = {'calls': 0}

    def _cancel():
        return seen['calls'] >= 1

    def _generate(prompt, system, settings=None):
        seen['calls'] += 1
        return model(prompt, system, settings)

    result = staged.describe(_chain(4), _generate, cancel=_cancel)
    assert len(model.prompts) == 1, model.prompts
    assert result['done'] == 1
    assert result['flow']['nodes'], 'the node pass runs before any model call'
