"""Every node type says what it DOES, from its own settings.

Field report: the boxes and the digest were full of scaffolding — "replays the
web recording … 1 action(s), kinds: click x1", "holds the memory pool and
serves it through its data ports" — and never said what a check evaluates, what
a recording clicks, what a pool contains or what an output prints.  A reader
(and the model that writes the boxes) got the structure and none of the content.

This file pins the CONTENT, one assertion per type.  It reads like the sentence
a user should see.

Run:  python -m pytest LoOper/tests/test_builder_node_content.py
"""

import json
import os
from types import SimpleNamespace

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest  # noqa: E402


def say(node_type, **props):
    from player.builder import describe

    node = SimpleNamespace(type=node_type, name='n', properties=props)
    return describe.acting(node)


# ------------------------------------------------------------------ 1. records

def _recording(tmp_path, actions, start_url=''):
    folder = tmp_path / 'web_sequences'
    folder.mkdir(exist_ok=True)
    path = folder / 'session.json'
    payload = {'mode': 'web', 'metadata': {'name': 'my session',
                                           'start_url': start_url},
               'actions': actions}
    path.write_text(json.dumps(payload), encoding='utf-8')
    return str(path)


def test_a_web_recording_says_what_it_clicks_not_how_many_actions(tmp_path):
    from player.builder import artifacts

    locator = {'tag': 'a', 'text': 'Easy Apply',
               'aria_label': 'Easy Apply to this job'}
    path = _recording(tmp_path, [
        {'type': 'scroll', 'locator': {'text': 'CVEdit'}},
        {'type': 'scroll', 'locator': {'text': 'CVEdit'}},
        {'type': 'click', 'locator': locator}],
        start_url='https://www.linkedin.com/jobs/1?x=2&y=3')

    text = artifacts.describe('web_sequence', {'session_file': path})['text']

    assert 'on www.linkedin.com' in text, text
    assert 'scrolls the page ×2' in text, text
    assert 'clicks "Easy Apply"' in text, text
    assert 'action(s)' not in text and 'kinds:' not in text, text
    assert 'y=3' not in text, 'the query string is not content'
    # Verbs lead: the line used to open with 'replays the web recording
    # "<file>"', and readers (and the describe loop) talked about the file.
    assert text.index('scrolls') < text.index('www.linkedin.com'), text


def test_a_recording_named_after_its_file_leads_with_its_action(tmp_path):
    """The recorder stores the FILE NAME as the name ('next.json_copy' after a
    copy).  That stale identity is traceability, not behaviour: it must not
    lead the sentence, and a name that says nothing over the filename adds
    nothing at all."""
    from player.builder import artifacts

    folder = tmp_path / 'web_sequences'
    folder.mkdir(exist_ok=True)
    path = folder / 'next.json'
    path.write_text(json.dumps({
        'mode': 'web',
        'metadata': {'name': 'next.json_copy',
                     'start_url': 'https://www.linkedin.com/jobs/view/1'},
        'actions': [{'type': 'click', 'locator': {'text': 'Next'},
                     'url': 'https://www.linkedin.com/jobs/view/1'}]}),
        encoding='utf-8')

    text = artifacts.describe('web_sequence', {'session_file': str(path)})['text']

    assert text == 'clicks "Next"', text


def test_a_desktop_recording_names_its_actions_never_the_focused_app(tmp_path):
    """The focused app (``app_context``) is per ACTION, so a multi-step
    recording inherited a window list that pushed the descriptor to talk about
    apps instead of actions.  Recordings keep it (replay needs it); the
    sentence does not."""
    from player.builder import artifacts

    folder = tmp_path / 'sequences'
    folder.mkdir(exist_ok=True)
    path = folder / 'desk.json'
    path.write_text(json.dumps({
        'actions': [
            {'type': 'click', 'coordinates': "{'x': 359, 'y': 880}",
             'element': "{'label': 'File Explorer', 'rect': [1, 2, 3, 4]}",
             'app_context': "{'title': 'Documents', 'process_name': 'explorer'}"},
            {'type': 'type_string', 'text': 'notepad',
             'app_context': "{'title': 'Search', 'process_name': 'Search.exe'}"},
            {'type': 'keystroke', 'key': 'enter',
             'app_context': "{'title': 'Search', 'process_name': 'Search.exe'}"},
        ]}), encoding='utf-8')

    text = artifacts.describe('sequence', {'sequence_file': str(path)})['text']

    assert 'clicks "File Explorer"' in text, text
    assert 'types "notepad"' in text, text
    assert 'presses enter' in text, text
    assert 'Documents' not in text and 'Search' not in text, text


# ---------------------------------------------------------------- 2. decisions

def test_a_written_intent_leads_a_desktop_recording_sentence(tmp_path):
    """A recording's actions say what it PERFORMS.  What it ACHIEVES is the
    node's own ``description``; when someone wrote it, it leads."""
    from player.builder import describe, artifacts

    folder = tmp_path / 'sequences'
    folder.mkdir(exist_ok=True)
    path = folder / 'tabs.json'
    path.write_text(json.dumps({'actions': [
        {'type': 'click', 'element': {'name': 'New tab'}},
        {'type': 'click', 'element': {'name': 'New tab'}},
    ]}), encoding='utf-8')
    node = SimpleNamespace(type='sequence', name='tabs.json', properties={
        'sequence_file': str(path),
        'description': 'opens one tab per pending application'})

    text = describe.acting(node)

    assert text.startswith('opens one tab per pending application'), text
    assert 'actions:' in text and 'clicks "New tab" ×2' in text, text
    # No authored intent: the actions stand alone, as before.
    assert artifacts.describe('sequence', {'sequence_file': str(path)})['text'] \
        .startswith('clicks "New tab" ×2')


def test_a_line_the_pass_rendered_is_not_rendered_again(tmp_path):
    """The describe pass writes its rendered line into the node's
    ``description``; reading that back as an intent appended the mechanism
    again, so one label held the same sentence three times."""
    from player.builder import artifacts, describe

    folder = tmp_path / 'sequences'
    folder.mkdir(exist_ok=True)
    path = folder / 'one.json'
    path.write_text(json.dumps({'actions': [
        {'type': 'click', 'element': {'name': 'New tab'}}]}), encoding='utf-8')
    props = {'sequence_file': str(path)}
    detail = artifacts.describe('sequence', props)['text']
    node = SimpleNamespace(type='sequence', name='one', properties=dict(
        props, description='opens a new tab — actions: ' + detail))

    text = describe.acting(node)

    assert text == 'opens a new tab — actions: ' + detail, text
    assert text.count(' — actions: ') == 1, text


def test_a_nameless_recording_does_not_quote_its_file_name(tmp_path):
    """``metadata.name`` absent used to fall back to the FILE NAME, so every
    unnamed recording ended with `the recording calls itself "2"`."""
    from player.builder import artifacts

    folder = tmp_path / 'sequences'
    folder.mkdir(exist_ok=True)
    path = folder / '2.json'
    path.write_text(json.dumps({'actions': [
        {'type': 'keystroke', 'key': 'enter'}]}), encoding='utf-8')

    text = artifacts.describe('sequence', {'sequence_file': str(path)})['text']

    assert text == 'presses enter', text


def test_a_code_check_shows_the_expression_it_evaluates():
    text = say('conditional', condition_type='code',
               code='# decide\nresult = len(rows) > 0')
    assert 'runs a code test "result = len(rows) > 0"' in text, text
    assert '# decide' not in text, 'a comment is not the criterion'


def test_an_llm_check_shows_the_question_it_asks():
    text = say('conditional', condition_type='llm',
               llm_prompt='Does the page say the application was sent?')
    assert 'asks the model' in text, text
    assert 'application was sent' in text, text


def test_a_web_check_says_which_element_it_looks_for():
    locator = json.dumps({'css': 'div#root > button', 'text': 'Review',
                          'tag': 'button'})
    text = say('conditional', condition_type='web',
               web_condition_type='element_located',
               web_element_locator=locator)
    assert 'checks that the element "Review" is on the page' in text, text
    assert 'div#root' not in text, text


def test_web_condition_aliases_say_the_page_check_not_the_token():
    """The engine (web_conditions.evaluate) dispatches on alias names per
    variant (visual_trigger, text/loop, js, ai, layout).  Each must describe
    the page condition it checks, never leak the raw type token -- and a web
    check reads the live page, so no sentence may mention an image."""
    loc = json.dumps({'text': 'Review'})
    cases = {
        'visual_trigger': ('element', 'checks that the element "Review"'),
        'text': ('text_present', 'checks that the page shows the text'),
        'loop': ('text_present', 'checks that the page shows the text'),
        'js': ('browser_js', 'runs a page script'),
        'ai': ('llm', 'asks the model'),
        'layout': ('layout_match', 'scrolls the page until the element'),
    }
    for alias, (ctype, expect) in cases.items():
        props = dict(condition_type='web', web_condition_type=alias,
                     web_element_locator=loc, web_layout_locator=loc,
                     web_target_text='application was sent', web_js='return 1')
        text = say('conditional', **props)
        assert expect in text, '%s => %s' % (alias, text)
        assert 'image' not in text.lower(), 'web checks never use images'
        assert '"%s"' % alias not in text, 'leaked the raw type token'


# ------------------------------------------------------------- 3. the content

def test_a_memory_pool_says_what_it_holds():
    documents = json.dumps(['C:/Users/x/Documents/resumes/Rodrigo_Benitez.md'])
    text = say('context', label='user information', documents=documents,
               skills=json.dumps(['Python', 'Docker']))
    assert 'Rodrigo_Benitez.md' in text, text
    assert 'Python, Docker' in text, text
    assert 'serves it through its data ports' not in text, text


def test_an_empty_pool_says_it_is_empty():
    text = say('context', label='user information', documents='[]',
               skills='[]')
    assert 'nothing is attached' in text, text


def test_an_output_prints_its_own_text():
    assert say('output', label='final reply') == 'prints "final reply"'
    assert say('output', tts_text='filling the form') == \
        'prints "filling the form"'


def test_a_form_filler_says_which_fields_and_that_it_verifies():
    text = say('form_filler', instruction='Fill the form from the context.',
               fields_include='first_name,email', fields_skip='phone',
               verify='true', model='qwen:2b')
    assert 'first_name,email' in text and 'phone' in text, text
    assert 'verifies what it typed' in text, text


def test_an_mcp_node_names_the_tool_the_server_and_the_arguments():
    text = say('mcp', tool_name='browser_navigate',
               mcp_folder='C:/mcp/playwright',
               tool_args='{"url": "https://x.test"}', keep_alive=True)
    assert 'browser_navigate' in text and 'playwright' in text, text
    assert 'https://x.test' in text and 'kept alive' in text, text


def test_an_isolated_agent_node_names_the_agent_and_its_limits():
    text = say('container', iso_path='C:/agents/scraper.agent',
               memory_mb='2048', cpu_cores='2', output_variable='result')
    assert 'scraper.agent' in text, text
    assert '2048 MB of memory' in text and '2 core(s)' in text, text
    assert 'no agent file is attached' in say('container')


def test_a_single_action_node_says_what_it_does():
    assert say('action', action_type='click', details='(359, 880)') == \
        'performs the click "(359, 880)"'
    assert say('action', action_type='key', details='enter') == \
        'performs the key "enter"'


def test_a_vision_node_says_what_it_acts_on():
    assert 'the blue Apply button' in say('handle', action_type='click',
                                          goal_description='the blue Apply button')
    text = say('handle', action_type='drag', goal_description='the file icon',
               target_description='the desktop folder')
    assert 'drags "the file icon" onto "the desktop folder"' in text, text


def test_an_llm_node_says_the_model_the_instruction_and_the_variable():
    text = say('llm', model='qwen3.8:2b', prompt='Write a short polite reply',
               output_variable='support_response')
    assert 'qwen3.8:2b' in text and 'Write a short polite reply' in text, text
    assert 'support_response' in text, text


def test_an_llm_node_names_the_model_its_engine_runs_not_the_stale_property():
    """A local engine runs its GGUF (``_execute_llamacpp`` sends
    ``llamacpp_model_path``); the ``model`` property is the hidden dialog
    combo's stale text there — reporting it named a model the run never used."""
    text = say('llm', engine='llamacpp', use_llamacpp='true',
               model='BitNet-b1.58-2B-4T/ggml-model-i2_s.gguf',
               llamacpp_model_path='llama-3.2-3b-instruct-q8_0.gguf',
               prompt='extract the patient information')
    assert 'llama-3.2-3b-instruct-q8_0.gguf' in text, text
    assert 'BitNet' not in text, text


def test_an_llm_node_with_no_stored_model_still_names_its_gguf():
    """The dialog never persists a model for a local engine, so ``model`` is
    empty on most llama.cpp nodes: the GGUF that runs must still be named
    instead of an invented 'default model'."""
    text = say('llm', use_llamacpp=True,
               llamacpp_model_path='SmolLM3-Q4_K_M.gguf', model='',
               prompt='summarise the text')
    assert 'SmolLM3-Q4_K_M.gguf' in text, text
    assert 'default model' not in text, text


def test_an_api_engine_still_reports_its_stored_model():
    text = say('llm', engine='ollama', model='deepseek:deepseek-flash',
               prompt='critique the input')
    assert 'deepseek:deepseek-flash' in text, text


def test_an_llm_node_says_which_external_reader_feeds_it():
    """The executor dispatches on ``input_source`` (get_input_text): a node
    reading the screen by OCR is not one waiting for a wire, and the sentence
    used to say nothing about it."""
    text = say('llm', input_source='ocr', prompt='extract')
    assert 'reads screen text by OCR first' in text, text
    text = say('llm', input_source='ocr', web_mode='true', prompt='extract')
    assert 'reads the page by OCR first' in text, text
    text = say('llm', input_source='clipboard', prompt='extract')
    assert 'reads the clipboard first' in text, text
    text = say('llm', input_source='none', prompt='extract')
    assert 'OCR' not in text and 'clipboard' not in text, text


def test_an_llm_node_says_what_the_wired_prompt_and_context_feed_it():
    """A value on the prompt port REPLACES the template and the context port
    carries the material — neither is in the node's settings, so the sentence
    read from a snapshot must fold the wires in."""
    from player.builder import describe
    from player.builder.snapshot import Edge, NodeView, PortView, Snapshot

    llm = NodeView(id='0x01', type='llm', name='LLM', role='THINK',
                   position=(0.0, 0.0), properties={'prompt': 'answer'},
                   inputs=[], outputs=[])
    pool = NodeView(id='0x02', type='context', name='patient pool',
                    role='MEMORY', position=(0.0, 100.0),
                    properties={'label': 'patient pool'},
                    inputs=[], outputs=[])
    goal = NodeView(id='0x03', type='input', name='user goal', role='VALUE',
                    position=(0.0, 200.0), properties={'label': 'goal'},
                    inputs=[], outputs=[])
    snap = Snapshot(nodes={'0x01': llm, '0x02': pool, '0x03': goal}, edges=[
        Edge(src_id='0x02', src_port='context', src_role='data', dst_id='0x01',
             dst_port='context', dst_role='data', kind='data'),
        Edge(src_id='0x03', src_port='output', src_role='data', dst_id='0x01',
             dst_port='prompt', dst_role='data', kind='data'),
    ], order=['0x01', '0x02', '0x03'])
    text = describe.acting(llm, snap)
    assert 'patient pool' in text, text
    assert 'user goal' in text and 'replaces its template' in text, text
    # Without a snapshot the same node says nothing about wires it cannot see.
    assert 'patient pool' not in describe.acting(llm), text


def test_the_snapshot_sees_the_llm_nodes_own_settings():
    """The whitelist IS what the canvas describer gets: a field the node
    really carries but the list drops was invisible to every digest, the
    node detail and the assistant (engine, RAG, the llama.cpp path…)."""
    from player.builder import node_templates

    fields = set(node_templates.fields_of('llm'))
    for name in ('engine', 'use_direct_rag', 'rag_embedding_model',
                 'llamacpp_model_path', 'tool_descriptions',
                 'use_context_consolidation'):
        assert name in fields, name


def test_an_llm_node_leads_with_the_purpose_a_pass_derived():
    """The intent call stores its clause in ``description``; the sentence must
    lead with it and keep the mechanism after — and re-deriving from the
    written-back line must print it once, never inside itself."""
    line = ('turns the intake notes into a verbatim list — writes text with '
            'the model "qwen3.8:2b" — from "Summarise the intake notes"')
    text = say('llm', model='qwen3.8:2b', prompt='Summarise the intake notes',
               description=line)
    assert text == line, text
    again = say('llm', model='qwen3.8:2b', prompt='Summarise the intake notes',
                description=text)
    assert again == line, again


def test_a_stored_deterministic_llm_sentence_is_never_an_intent():
    """Older chains carry the pass's own deterministic line in ``description``
    (no purpose was derived — the intent call failed, or the chain predates LLM
    intents).  It is not author wording: quoting it back would print the
    sentence inside itself."""
    stored = 'writes text with the model "qwen3.8:2b" — from "Summarise"'
    text = say('llm', model='qwen3.8:2b', prompt='Summarise',
               description=stored)
    assert text == stored, text


def test_an_authored_llm_description_wins():
    """The dialog edits ``description``: the author's own wording leads the
    sentence, exactly as for a recording or a code node."""
    text = say('llm', model='m', prompt='p',
               description='Greet the patient politely and keep it short')
    assert text.startswith(
        'Greet the patient politely and keep it short —'), text


def test_an_input_says_what_it_asks_and_what_the_choices_are():
    text = say('input', label='topic', user_prompt='What is it about?',
               question_mode='choice', choices='["a", "b"]')
    assert 'asks the user "What is it about?" to pick one of "a", "b"' \
        in text, text
    assert '[' not in text and ']' not in text, \
        'raw JSON is not a sentence: %s' % text


def test_an_input_names_the_default_it_takes_as_is():
    """demo.json's intake node: a default is set and no question is — the
    executor uses the default VERBATIM and never opens a dialog, so the
    sentence must carry the value, not the word "input"."""
    text = say('input', default_value='D:\\arrow demo\\arrowdemo-intake.pdf')
    assert 'D:\\arrow demo\\arrowdemo-intake.pdf' in text, text
    assert 'as-is' in text, text
    assert 'asks the user' not in text, text


def test_an_input_with_the_default_empty_choices_says_nothing_about_them():
    """Every chain stores choices="[]" — a non-empty STRING that parses to an
    empty list.  The old line printed it raw: "one of []" on every node."""
    text = say('input', label='goal', choices='[]')
    assert 'one of' not in text and '[]' not in text, text
    assert 'supplies the value "goal"' in text, text


def test_a_bare_input_says_it_carries_the_chain_value():
    """Nothing set: the executor carries the upstream input (or the chain
    input context) and FAILS when neither exists — say so."""
    text = say('input')
    assert 'carries' in text, text
    assert 'supplies the value "input"' not in text, text


def test_an_agent_modifiable_input_says_the_agent_fills_it():
    text = say('input', label='budget', agent_modifiable=True,
               default_value='100')
    assert 'agent fills it' in text, text
    assert 'as-is' not in text, text


def test_an_input_asking_yes_no_says_the_shape_and_the_question():
    text = say('input', user_prompt='should i continue?',
               question_mode='yes_no')
    assert 'yes/no question' in text and 'should i continue?' in text, text


def test_an_input_routing_on_the_answer_says_so():
    """``route_on_answer`` routes true/false too — the old line only looked at
    ``decision_mode`` and called a routing gate a plain typed value."""
    text = say('input', user_prompt='continue?', question_mode='yes_no',
               route_on_answer=True)
    assert 'routes true/false on the answer' in text, text


def test_a_decision_input_judges_its_value():
    text = say('input', label='answer', decision_mode=True,
               decision_criterion='is the answer positive?')
    assert 'judges the value against "is the answer positive?"' in text, text
    assert 'routes true/false' in text, text


def test_an_asking_input_falls_back_to_its_default():
    text = say('input', user_prompt='what do you want to apply to?',
               default_value='Senior Gen AI')
    assert 'asks the user "what do you want to apply to?"' in text, text
    assert 'falling back to "Senior Gen AI"' in text, text


def test_an_input_says_the_extra_media_it_accepts():
    text = say('input', label='report', accept_images=True,
               accept_documents=True)
    assert 'also accepts images and documents' in text, text


def test_a_code_node_says_what_it_hands_on():
    text = say('code', code='rows = [r for r in input_data]',
               output_vars='rows')
    assert 'runs Python: rows = [r for r in input_data]' in text, text
    assert 'hands on rows' in text, text


@pytest.mark.parametrize('node_type', [
    'input', 'output', 'llm', 'code', 'conditional', 'sequence',
    'web_sequence', 'chain_import', 'form_filler', 'handle', 'context',
    'action', 'mcp', 'container'])
def test_no_type_falls_back_to_its_bare_purpose(node_type):
    """A type with no settings must still say something about ITSELF, and a
    type WITH settings must not answer with the generic purpose line."""
    from player.builder import describe, runbook

    generic = runbook.purpose_line(node_type) or ''
    text = describe.acting(SimpleNamespace(type=node_type, name='n',
                                           properties={}))
    assert text, node_type
    assert text != generic or not generic, (node_type, text)
