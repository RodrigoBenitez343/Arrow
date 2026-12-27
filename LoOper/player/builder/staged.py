"""staged.py — describe a chain ONE CONNECTION AT A TIME.

A single turn over a whole canvas needs the whole canvas in one prompt (the
digest, the index, the selection: ~34k characters), and a small local model
refuses it or drowns in it.  This module asks the same questions in passes, so
every prompt stays a few hundred tokens:

1. **Nodes** (no model).  ``describe.does_of`` reads each node's own settings,
   artifact and type, so every node already has its sentence.
1b. **Artifacts** (one call each, more for a long program).  A step whose
   meaning lives inside what it carries — a sequence's ACTIONS, a code node's
   SOURCE, an LLM node's PROMPT — otherwise gets only the mechanism as its
   sentence ("clicks New tab ×3", "runs Python: import os").  The intent is
   asked for once per node and kept in front of it.  A code node is stripped
   into its pieces first (order and who calls whom, from the AST), each slice
   summarised, and the intent composed from that strip — one call over raw
   source read its imports and stopped.
2. **Index** (no model).  Those sentences are clipped and attached to the node
   identity the model needs (id, type, name) plus the chain's execution order —
   the "what exists and in what order" the model reasons from.
3. **Connections** (one model call each).  For every wire — execution and data,
   in walk order — the model receives only the source node, the target node and
   the ports that wire joins, and answers with one sentence: what that
   connection hands on and what the target does with it.
4. **The box** (one model call).  The canvas draws ONE box around the whole
   chain, so the box's words are the chain's: the summary states what the
   automation is FOR, and the box prints it.  Cutting the chain into parts gave
   a box per stretch that recited that stretch's clicks and never said what the
   automation achieves.
"""

import ast
import re
import textwrap
from types import SimpleNamespace

from . import artifacts as _artifacts
from . import describe as _describe
from . import flow as _flow
from . import ports as _ports

#: A node sentence as the MODEL sees it.  The full sentence is what gets
#: stored; this is the summary it is described from (recordings run long).
MAX_LINE = 260
#: One sentence per connection is the contract; a runaway answer is clipped.
MAX_ANSWER = 400
#: A recording's intent: it LEADS its node's line.  Length is the step's own
#: business (one action is a phrase, ten actions name ten outcomes); this is
#: only the net for a runaway answer, never a cut of a real one.
MAX_INTENT = 1200
#: Wires beyond this are not a chain a per-wire pass can describe.
MAX_CONNECTIONS = 200
#: Text one recording's intent call may read (its action phrases).
INTENT_ACTIONS_CHARS = 900
#: Source a code node's intent call may read (the piece that runs, whole).
INTENT_CODE_CHARS = 3000
#: Text one LLM node's intent call may read (its prompt + system message).
INTENT_LLM_CHARS = 1500

#: A recording's ACTIONS are the mechanism ("clicks New tab ×3"); what they add
#: up to ("opens one tab per job link") has no deterministic source, so it is
#: asked for — one call per recording — and kept IN FRONT of the actions.
_RECORDING_TYPES = ('sequence', 'web_sequence')

_INTENT_SYSTEM = (
    "You name what ONE recorded step of an automation is FOR. You are given the "
    "actions it replays, in order. Answer with the plain intent, third person, "
    "present tense, STARTING WITH THE VERB, in as many words as the step itself "
    "needs: ONE action is a phrase ('clicks the Gemini button'), FIVE actions "
    "name the five outcomes briefly in one clause. Never a paragraph, never a "
    "theory. The label already sits under the step, so never open with 'This "
    "step', 'The step' or 'The robot'. No padding: no purpose clause ('in "
    "order to', 'so that', 'ensuring', 'before proceeding'), no adjectives "
    "about the user, the cursor or their attention, no restating why it "
    "matters. RIGHT: 'opens one tab per pending application'. WRONG: 'focuses "
    "on the complete targeting of the cursor over a button named Gemini "
    "ensuring the user has clear access to it in order to interact'. Never "
    "mention coordinates, keys, file names, node ids or window titles. No "
    "quotes, no lists, no headings, no preamble."
)

#: What an LLM node is FOR lives in its prompt: the mechanism sentence quotes
#: the template's first words but never says the job, and the per-wire pass,
#: given only that, invented purposes (measured: a summarisation step
#: described as a classifier).  So the task is asked for once per node — the
#: same shape as a recording's intent — and kept IN FRONT of the mechanism.
_LLM_INTENT_SYSTEM = (
    "You name what ONE LLM step of an automation is FOR. You are given the "
    "prompt the step sends its model, and its system message when it has one. "
    "Answer with the plain task, third person, present tense, STARTING WITH "
    "THE VERB, in ONE clause: the job the prompt asks the model to do — 'turns "
    "the intake notes into a verbatim list', 'classifies the job post as "
    "relevant or not'. Name the OUTPUT the prompt asks for, never the persona "
    "it assigns ('You are a precise text analyst' is a role, not the job) and "
    "never the mechanics ('writes text', 'uses a model'). No paragraph, no "
    "theory, no purpose clause ('in order to', 'so that', 'ensuring'). The "
    "label already sits under the step, so never open with 'This step', 'The "
    "step' or 'The model'. No quotes, no lists, no headings, no preamble."
)

_CODE_FACTS_SYSTEM = (
    "You read the code one automation step runs and fill THREE lines, exactly "
    "in this form, present tense, no preamble, nothing else:\n"
    "INPUT: where the value it works on comes from\n"
    "DOES: what it does with it, in a few words\n"
    "OUTPUT: the value it leaves behind, and where it goes\n"
    "Only what the code shows — no purpose, no benefit, no theory. An early "
    "return that stops on a bad input is a guard, NOT the output: the output is "
    "what the code hands over at the END, its result (copied, returned, "
    "written). Read to the last line before answering OUTPUT."
)

_CODE_SYSTEM = (
    "You name what ONE step of an automation is FOR. You are given, one line "
    "each, the facts about what its code does. Answer with the plain intent, "
    "third person, present tense, STARTING WITH THE VERB, in ONE clause (two "
    "at most for a long program): the result it produces — never its statements "
    "one by one, never its inputs one by one, never how it is written. Answer "
    "the whole step, NEVER the job of ONE piece inside it: a step that scrapes "
    "a page and writes a file scrapes and writes, it does not 'find a link in "
    "the parsed html'. "
    "The label already sits under the step, so never open with 'This step', "
    "'The step' or 'The code'. No padding, no purpose clause ('in order to', "
    "'so that', 'ensuring'), no praise. Name a variable only when the value IS "
    "the thing the step produces ('leaves the parsed rows'). No quotes, no "
    "code snippets, no file names, no lists, no preamble."
)

_SYSTEM = (
    "You describe ONE wire of an automation chain at a time. You are given what "
    "the source node does, what the target node does and the ports the wire "
    "joins. Answer with ONE sentence of at most 40 words, third person, present "
    "tense: what this connection hands from the source to the target, and what "
    "the target does with it. Say what it ACHIEVES — do not restate the two "
    "sentences you were given. Never mention node names, recording file names "
    "or node ids; name only actions and values. No lists, no headings, no "
    "quotes, no preamble. Name only values the nodes you were given actually "
    "mention."
)

#: The summary is the ONE call that needs the whole picture: a paragraph built
#: only from the box note recites it ("it clicks Apply, then it fills the
#: form…") and never says what the automation is FOR.  These are its bounds.
SUMMARY_NODES_CHARS = 2600
SUMMARY_NOTE_CHARS = 300
SUMMARY_FACTS = 6

_SUMMARY_SYSTEM = (
    "You explain an automation chain to the colleague who will maintain it. "
    "From the parts below, write ONE paragraph of at most 100 words. Say first "
    "what the automation is FOR — the job it does for a person, in plain "
    "language, in the first sentence (\"invoices get filed\", not \"it "
    "clicks Save and types a number\"). Then how it works in execution order: "
    "the loop it repeats, the branches that skip or leave, what makes it move "
    "on. Then what it produces or leaves behind. Do not recite the wiring, do "
    "not list the nodes, do not repeat a sentence you were given verbatim. No "
    "headings, no lists, no preamble. A chain ENDS when a step's output is not "
    "wired to another step, and a check may end a branch the same way: that is "
    "how execution finishes, never a defect, never worth a sentence. If a fact "
    "below is a real defect (an illegal wire, an unreachable step, a missing "
    "recording), the chain still has a purpose: say the purpose and note the gap "
    "in passing. Say nothing the parts do not show: no loop that is not wired, "
    "no invoice, no schedule, no result nobody produces — a small model fills "
    "those gaps with fiction (measured: a one-step scraper described as a chain "
    "that \"automatically files invoices\" and \"repeats while there is new "
    "data\")."
)


def _clip(text, limit):
    """Whitespace-collapsed text, never longer than *limit* characters."""
    text = ' '.join(str(text or '').split())
    if len(text) <= limit:
        return text
    return text[:max(0, limit - 1)] + '…'


def _clip_block(text, limit):
    """Source text AS WRITTEN, cut on a line boundary when it is too long.

    ``_clip`` collapses whitespace, which is right for a sentence and fatal for
    code: an indented ``main`` arrived as one endless line (``def main() ->
    None: url = … if url is None: …``), so the model could not follow the
    branches and answered with the plumbing it could still see.

    Over the limit the TAIL is kept too: a step's result is handed over in its
    last lines (``pyperclip.copy(report)``), and a head-only cut described the
    early guard as the output (measured).
    """
    text = str(text or '').replace('\r\n', '\n').strip('\n')
    if len(text) <= limit:
        return text
    head = text[:int(limit * 0.7)].rsplit('\n', 1)[0]
    tail = text[len(head) + 20:][-(limit - len(head) - 20):].split('\n', 1)[-1]
    return head + '\n# … (middle clipped)\n' + tail


def _skeleton(text):
    """The code with the noise a reader does not need, its structure intact.

    Comments and blank lines go; a ``print`` keeps only its name — a 3B pays for
    every message string and stops early on them (measured: main's opening guard
    was reported as the step's output).  Indentation is kept, so blocks still
    read, and a line is never left looking empty (``...``).
    """
    kept = []
    for line in str(text or '').splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        pad = ' ' * (len(line) - len(line.lstrip()))
        if stripped.startswith('#'):
            kept.append(pad + '...')
        elif re.match(r'print\s*\(', stripped):
            kept.append(pad + 'print(...)')
        else:
            kept.append(line)
    return '\n'.join(kept)


def intent_prompt(actions_text, actions=0):
    """The prompt for ONE recording: what it replays, and the question.

    The length rule is stated in terms of the step's own size: a one-action
    recording gets a phrase, a long one names each outcome.  The answer is NOT
    trimmed afterwards — a step with eight actions is allowed eight outcomes.
    """
    return ('WHAT THE RECORDING REPLAYS (%d action(s), in order):\n%s\n\n'
            'What is this step, plainly? %s'
            % (actions, _clip(actions_text, INTENT_ACTIONS_CHARS),
               'Tell it in a phrase: what does the click do?' if actions <= 1
               else 'Name what the %d actions add up to, one clause.'
               % actions))


def llm_intent_prompt(prompt, system_message=''):
    """The prompt for ONE LLM node: what it tells its model, and the question.

    The prompt is read as it is (whitespace collapsed, clipped): the job is
    what the template ASKS for, which is why the mechanism sentence alone —
    'writes text with the model X — from "<first words>"' — left the per-wire
    pass nothing true to say about the step.
    """
    parts = []
    if system_message:
        parts.append('SYSTEM MESSAGE:\n%s'
                     % _clip(system_message, INTENT_LLM_CHARS))
    parts.append('PROMPT:\n%s' % _clip(prompt or '(none)', INTENT_LLM_CHARS))
    parts.append('What does this step ask its model to do, plainly?')
    return '\n\n'.join(parts)


def code_prompt(code):
    """The prompt for ONE code node: its source, and the question.

    The source is read as it is: the first line of a program names its
    imports, which is why ``describe.acting`` alone read ``runs Python:
    import os, json`` and never what the code does.
    """
    return ('WHAT THE STEP RUNS (%d chars of code):\n%s\n\n%s'
            'What is this step, plainly?'
            % (len(code), _clip_block(_skeleton(code), INTENT_CODE_CHARS),
               ('This code %s.\n' % ' and '.join(code_io(code)))
               if code_io(code) else ''))


def _piece_calls(node, names):
    """The top-level names this definition calls, in source order."""
    found = []
    for child in ast.walk(node):
        if not isinstance(child, ast.Call):
            continue
        func = child.func
        name = (func.id if isinstance(func, ast.Name)
                else func.attr if isinstance(func, ast.Attribute) else '')
        if name in names and name not in found:
            found.append(name)
    return found


def _piece_head(node, calls):
    """One header line: what a definition is called and what it calls."""
    args = ('(%s)' % ' '.join(ast.unparse(node.args).split())
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            else '')
    doc = (ast.get_docstring(node) or '').strip().splitlines()
    return '- %s%s%s%s' % (
        node.name, args,
        ('  # ' + doc[0]) if doc else '',
        ('  calls ' + ', '.join(calls)) if calls else '')


def code_parts(code):
    """The pieces a Python step is made of, in the order they run.

    ``[]`` when there is nothing to decompose (a flat script — one piece is
    the whole program) and ``None`` when the source is not Python (a JS step
    stays one piece).  A helper comes before the definition that calls it, so
    the strip reads as the pipeline instead of as a file listing.
    """
    try:
        tree = ast.parse(code)
    except (SyntaxError, ValueError):
        return None
    lines = code.splitlines()
    defs = [node for node in tree.body
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef,
                                 ast.ClassDef))]
    if not defs:
        return []
    names = {node.name for node in defs}
    by_name = {node.name: node for node in defs}
    calls = {node.name: _piece_calls(node, names) for node in defs}

    ordered, placed, visiting = [], set(), set()

    def place(name):
        if name in placed or name in visiting:
            return              # a cycle keeps the source order it fell into
        visiting.add(name)
        for callee in calls.get(name) or ():
            place(callee)
        placed.add(name)
        ordered.append(by_name[name])

    for node in defs:
        place(node.name)

    def body_of(node):
        text = '\n'.join(lines[node.lineno - 1:node.end_lineno])
        return textwrap.dedent(text).strip()

    parts = []
    # The top level is what actually RUNS when the node fires; a def only runs
    # when called.  Imports alone are noise, not behaviour, so they are left
    # out of the strip.
    top = [node for node in tree.body
           if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef,
                                    ast.ClassDef))]
    code_only = [node for node in top
                 if not isinstance(node, (ast.Import, ast.ImportFrom))]
    if code_only:
        span = [line for index, line in enumerate(lines, 1)
                if not any(node.lineno <= index <= node.end_lineno
                           for node in defs)]
        statement = textwrap.dedent('\n'.join(span)).strip()
        if statement:
            parts.append({'head': '# top level — what runs first',
                          'body': statement})
    for node in ordered:
        parts.append({'head': _piece_head(node, calls.get(node.name) or ()),
                      'body': body_of(node)})
    return parts


def _piece_name(head):
    """A piece's name alone: no docstring, no list of what it calls.

    Both are copied verbatim by a small model — measured: a step answered with
    a helper's own docstring, "leaves behind a compact list of lines describing
    the company".
    """
    name = str(head or '').lstrip('- ')
    for cut in ('  # ', ' calls '):
        name = name.split(cut)[0]
    return _clip(name.strip(), 80)


def _entry_position(parts):
    """1-based position of the piece that FIRES when the step runs.

    A `main` definition wins when the top level merely calls it — that is where
    the effect is decided.  Otherwise the top level itself; failing both, the
    parts are all helpers and nothing is singled out.
    """
    top = next((part for part in parts
                if str(part['head']).lstrip('- ').startswith('# top level')), None)
    main = next((position for position, part in enumerate(parts, 1)
                if _piece_name(part['head']).startswith('main(')), 0)
    if main and (top is None or 'main(' in str(top['body'])):
        return main
    if top is not None:
        return parts.index(top) + 1
    return 0


def code_entry_prompt(parts, entry):
    """The prompt for ONE code node: the code that FIRES, and nothing else.

    The SOURCE, not summaries of it.  A per-piece pass wrote notes like "loads a
    page headless", and the final answer then described the plumbing ("uses a
    web driver") instead of the point.

    The helpers are NOT listed.  A roster of names is an invitation: measured on
    a real node, the model answered one block PER NAME ("takes in a BeautifulSoup
    soup object and multiple names…"), the naming call sampled two of those
    blocks, and a whole site scraper came out as "extracts meaningful paragraphs
    from a BeautifulSoup object and returns an empty list".  The entry's own
    source shows the calls it makes, which is all the reader needs.
    """
    name = _piece_name(parts[entry - 1]['head'])
    body = parts[entry - 1]['body']
    io = code_io(body)
    return ('WHAT RUNS WHEN THE STEP FIRES — %s:\n%s\n\n%s'
            'Fill INPUT, DOES and OUTPUT for it.'
            % (name, _clip_block(_skeleton(body), INTENT_CODE_CHARS),
               ('This code %s.\n' % ' and '.join(io)) if io else ''))


def code_name_prompt(facts):
    """The prompt for the SECOND call: the facts, and the one-clause name."""
    return ('WHAT THE STEP LITERALLY DOES:\n%s\n\n'
            'What does this step do? Answer in ONE clause, starting with a '
            'verb: what it takes from its input and the value it leaves for the '
            'next step (\'scrapes the site at the url on the clipboard and puts '
            'the email it finds back on the clipboard\'). Use only the lines '
            'above — one clause for the STEP, not for one operation inside it; '
            'name no library, no browser, no parsing step, no helper.'
            % _clip_block(facts, INTENT_CODE_CHARS))


_WORD = re.compile(r'[A-Za-z_][A-Za-z0-9_]{2,}')

#: What the code does around itself, read straight off its source.  A 3B read
#: main's seventy lines and answered with its opening guard ("leaves the url
#: taken from the clipboard, or puts invalid url back") — the hand-over the step
#: exists for is a FACT in the source, so it is stated, not inferred.
_IO_FACTS = (
    ('pyperclip.paste', 'reads the clipboard'),
    ('pyperclip.copy', 'puts its result back on the clipboard'),
)

#: Appended to the naming prompt when the answer is not the step's.
_RETRY = ('\n\n%s Answer again: ONE clause, starting with a verb, naming no '
          'library, no class and no helper.')


def code_io(code):
    """The hand-overs the source shows: ``['reads the clipboard', …]``."""
    text = str(code or '')
    return [fact for call, fact in _IO_FACTS if call in text]


_COPY = re.compile(r'pyperclip\.copy\(\s*([^)]*)\)')


def _guard_words(code):
    """The literals copied BEFORE the last hand-over: its early exits.

    ``pyperclip.copy("invalid url")``, then ``pyperclip.copy("error")``, then
    ``pyperclip.copy(report)`` — an answer that repeats the first two described
    the guard, not the step (measured).
    """
    args = _COPY.findall(str(code or ''))
    return [literal.lower()
            for arg in args[:-1]
            for literal in re.findall(r'''["']([^"']{3,})["']''', arg)]


def _wrong(code, answer):
    """Why this answer is not the step's, or ``''`` when it is.

    Three deterministic tests, all measured on real nodes: it quoted the code's
    early exit, it named the code's own plumbing (a helper, a library), or it
    dropped the clipboard hand-over entirely.
    """
    said = str(answer or '').lower()
    guards = [word for word in _guard_words(code) if word in said]
    if guards:
        return ('You described its early exit ("%s"), not what the step does.'
                % _clip(guards[0], 60))
    named = _plumbing(code, answer)
    if named:
        return ('You named %s — that is HOW the step does it, not what the step '
                'does.' % _clip(', '.join(named), 120))
    if 'clipboard' in ' '.join(code_io(code)) and 'clipboard' not in said:
        return 'The step puts its result on the clipboard and you never said so.'
    return ''


#: Module names that are also plain English: an answer "names" no library by
#: using the word ("by the time", "random" order).
_COMMON = {'time', 'random', 'datetime', 'copy', 'string', 'math', 'types'}


def _plumbing(code, answer):
    """The answer's words that the CODE itself names: a helper, module or class.

    Measured on a real node: a whole site scraper came out as "extracts
    meaningful paragraphs from a BeautifulSoup object" — one helper's job, named
    by the library it uses.  ``main`` is the step, so it is no tell.
    """
    names = set()
    try:
        tree = ast.parse(textwrap.dedent(str(code or '')))
    except (SyntaxError, ValueError):
        return []
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef,
                             ast.ClassDef)):
            names.add(node.name.lower())
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            for alias in node.names:
                names.add((alias.asname or alias.name).split('.')[0].lower())
                names.add(alias.name.split('.')[-1].lower())
    names.discard('main')
    names -= _COMMON
    return sorted({word for word in _WORD.findall(str(answer or ''))
                   if word.lower() in names})


def _named(code, prompt, generate, settings):
    """Ask for the step's name; if the answer is not the step's, say why and ask
    ONCE more.

    One retry, never a loop: the second answer is taken as it comes, and the
    first stands if the retry comes back empty.
    """
    answer = generate(prompt, _CODE_SYSTEM, settings)
    why = _wrong(code, answer)
    if not why:
        return answer
    again = generate(prompt + _RETRY % why, _CODE_SYSTEM, settings)
    return again if _clean_reply(again).strip() else answer


def _facts_then_name(source, code, generate, settings):
    """Two calls: fill what the code does, then name the step from those lines."""
    facts = generate(source, _CODE_FACTS_SYSTEM, settings)
    if not _clean_reply(facts).strip():
        # No facts to name: ask the one-clause question of the code itself.
        return _named(code, source, generate, settings)
    return _named(code, code_name_prompt(facts), generate, settings)


def code_intent(code, generate, settings=None):
    """The intent of ONE code node, in TWO calls sized for a 3B model.

    Reading code and abstracting it in one answer is what a 3B fails at: it
    echoes the plumbing or invents a purpose.  So the first call only lists what
    the code literally does (input, operations, output), and the second names
    the step from those lines ALONE — no code, nothing to read literally.

    ``code_parts`` is only used to FIND the code that runs (ast, no model).
    """
    parts = code_parts(code)
    entry = _entry_position(parts) if parts else 0
    if not entry:
        # Flat script, non-Python source, or definitions nothing calls from the
        # top level: the file itself is the program.
        return _facts_then_name(code_prompt(code), code, generate, settings)
    return _facts_then_name(code_entry_prompt(parts, entry), code, generate,
                            settings)


def meaning_jobs(snapshot, lines):
    """``[(node_id, ask)]`` — one per step whose MEANING is inside an artifact
    it carries: a recording's actions, a code node's source, an LLM node's
    prompt.  ``ask(generate, settings)`` returns the intent, so a code node can
    spend more than one call on its program (``code_intent``).

    Skipped: a node whose sentence is the author's own wording.  A sentence the
    PASS produced is written into the same property by the panel
    (``_write_descriptions``), so it is recognised and written again —
    ``split_description`` for a recording or code node, ``llm_description``
    for an LLM node (whose stored deterministic line has no marker to be
    recognised by) — otherwise re-describing a chain changed nothing at all.
    An empty recording, code box or prompt is skipped too: nothing to read, and
    the digest reports the defect.
    """
    jobs = []
    for node_id in lines:
        node = snapshot.node(node_id)
        kind = str(getattr(node, 'type', '') or '').lower()
        props = getattr(node, 'properties', None) or {}
        if kind == 'llm':
            # The orchestrator's purpose is its goal — deterministic — and its
            # sentence never reads the description an intent call writes.
            if str(props.get('orchestrator_mode') or '').strip().lower() in (
                    'true', '1', 'yes', 'on'):
                continue
            _intent, author_wrote = _describe.llm_description(props)
            if author_wrote:
                continue
            prompt = str(props.get('prompt') or '').strip()
            system = str(props.get('system_message') or '').strip()
            if not (prompt or system):
                continue
            jobs.append((node_id,
                         lambda g, s, p=prompt, m=system:
                         g(llm_intent_prompt(p, m), _LLM_INTENT_SYSTEM, s)))
            continue
        authored, derived = _describe.split_description(props.get('description'))
        if authored and not derived:
            continue
        if kind in _RECORDING_TYPES:
            artifact = _artifacts.describe(node.type, props)
            if artifact['text']:
                # The ARTIFACT, never ``lines[node_id]``: that sentence already
                # carries the intent written last time, and a small model given
                # its own old wording as "what the recording replays" handed it
                # back — re-describing changed nothing.
                text = artifact['text']
                count = artifact.get('actions') or 0
                jobs.append((node_id,
                             lambda g, s, t=text, n=count:
                             g(intent_prompt(t, n), _INTENT_SYSTEM, s)))
        elif kind == 'code':
            code = str(props.get('code') or '')
            if code.strip():
                jobs.append((node_id,
                             lambda g, s, c=code: code_intent(c, g, s)))
    return jobs


def _kind_word(node):
    """What a failure calls this node: "recording" or its own type."""
    kind = str(getattr(node, 'type', '') or '').lower()
    return 'recording' if kind in _RECORDING_TYPES else (kind or 'node')


def prompt_summary(text):
    """A stored node sentence as the MODEL sees it.

    A recording's sentence ends with the URLs it opens (sometimes two of them).
    The URLs are worth keeping in the file and worthless in a prompt: one of
    them ate the whole budget, and a summary written from it talked about a
    query string (``the text "Senior Gen AI" appears``) instead of an action.
    Everything from ``opens:`` to the end goes.
    """
    text = re.sub(r'\s*[—-]?\s*opens:.*$', '', str(text or ''))
    return _clip(text, MAX_LINE)


# ------------------------------------------------------------ stage 1 + 2

def node_lines(snapshot):
    """``{node id: its full sentence}`` — stage 1, deterministic."""
    return {node.id: _describe.does_of(snapshot, node)
            for node in snapshot.nodes.values()}


def order_of(snapshot):
    """The execution order of the chain (ids), from the digest's own walk."""
    _lines, order, _visited, _steps = _describe.walk(snapshot)
    return list(order)


def order_line(snapshot, order):
    """The chain's shape in one line: ``ask → draft → check``.

    Names, not ids: the model echoes what it is given, and an id-laden order
    line came back as prose full of hex ("check 0x245756429e0 triggers…").
    """
    names = []
    for node_id in order:
        node = snapshot.node(node_id)
        if node is not None:
            names.append(_clip(node.name or node.type or node.id, 40))
    return _clip(' → '.join(names) or '(nothing runs)', 400)


# ------------------------------------------------------------- connections

def _branch(role):
    return {_ports.BRANCH_TRUE: ' (TRUE branch)',
            _ports.BRANCH_FALSE: ' (FALSE branch)',
            _ports.BRANCH_EXHAUSTED: ' (element-set-exhausted branch)',
            _ports.LOOP_OUT: ' (loop-back output)'}.get(role, '')


def _wire_label(edge):
    if edge.kind == 'exec':
        return '%s.%s%s --execution--> %s.%s' % (
            edge.src_id, edge.src_port, _branch(edge.src_role),
            edge.dst_id, edge.dst_port)
    return '%s.%s --data--> %s.%s' % (edge.src_id, edge.src_port,
                                      edge.dst_id, edge.dst_port)


def connections(snapshot, order=None):
    """Every wire, as one describe job: execution first, in walk order."""
    order = order if order is not None else order_of(snapshot)
    rank = {node_id: index for index, node_id in enumerate(order)}
    far = len(rank) + 1
    branch_rank = {_ports.EXEC_OUT: 0, _ports.BRANCH_TRUE: 1,
                   _ports.BRANCH_FALSE: 2, _ports.LOOP_OUT: 3}
    edges = list(snapshot.edges)
    exec_edges = sorted(
        (e for e in edges if e.kind == 'exec'),
        key=lambda e: (rank.get(e.src_id, far), branch_rank.get(e.src_role, 9),
                       rank.get(e.dst_id, far)))
    data_edges = sorted((e for e in edges if e.kind != 'exec'),
                        key=lambda e: (rank.get(e.src_id, far),
                                       rank.get(e.dst_id, far)))
    jobs = []
    for edge in exec_edges + data_edges:
        jobs.append({'src': edge.src_id, 'dst': edge.dst_id,
                     'kind': edge.kind, 'label': _wire_label(edge)})
        if len(jobs) >= MAX_CONNECTIONS:
            break
    return jobs


def prompt_for(job, snapshot, short, order_text):
    """The whole prompt for ONE wire: two nodes, one wire, one question."""
    src, dst = snapshot.node(job['src']), snapshot.node(job['dst'])
    lines = ['CHAIN ORDER: ' + order_text,
             'SOURCE %s (%s "%s"): %s' % (src.id, src.type,
                                          _clip(src.name, 40),
                                          short.get(src.id, '')),
             'TARGET %s (%s "%s"): %s' % (dst.id, dst.type,
                                          _clip(dst.name, 40),
                                          short.get(dst.id, '')),
             'WIRE: ' + job['label'],
             'In one sentence: what does this wire hand from the source to the '
             'target, and what does the target do with it?']
    return '\n'.join(lines)


def _clean_reply(reply):
    """A model reply without list markers, quotes or a "Wire:" label."""
    text = ' '.join(str(reply or '').split())
    text = text.lstrip('-*·>#').strip().strip('"\'“”')
    if ':' in text[:24]:
        head, rest = text.split(':', 1)
        if len(head.split()) <= 3 and rest.strip():
            text = rest.strip()          # "Wire: ..." / "Outcome: ..."
    return text


def answer_text(reply):
    """One usable sentence from a model reply ('' when there is none)."""
    return _clip(_clean_reply(reply), MAX_ANSWER)


# --------------------------------------------------------------- assembly

def _summary_text(reply):
    """The paragraph a summary call returned, clipped as a SUMMARY.

    ``answer_text`` clips at one sentence's budget (``MAX_ANSWER``), which cut
    every summary mid-word -- a chain described as "...and finally run…".
    """
    return _clip(_clean_reply(reply), _flow.MAX_SUMMARY)


def _sentence(text, limit=None):
    """A reply as one clean sentence (capitalised, closed)."""
    text = _clip(text, MAX_ANSWER if limit is None else limit)
    if not text:
        return ''
    text = text[0].upper() + text[1:]
    return text if text[-1] in '.!?…' else text + '.'


def _lower_first(text):
    return text[:1].lower() + text[1:] if text else text


def _section_notes(snapshot, boxes, outcomes, lines):
    """Fill each box's note from the wires that touch it.

    Inside first: the sentences of the wires between the box's OWN members are
    what the stretch does.  Then OUT — every wire that leaves the box, one per
    branch — because that is the outcome a reader needs: a check hands the
    chain down two different paths and a note that keeps only one of them is
    wrong about half of the chain.

    A box with no wire between its members (one node, or a leaf) falls back to
    its members' own sentences: a note that talks only about the NEXT box never
    says what this one holds — that is how a box about "not interested" ended
    up describing the review click after it.  ``lines`` is the pass's OWN map,
    not ``does_of(snapshot)``: the snapshot still holds the sentence stored by
    the last run, so the stale wording was copied into the box and repeated by
    the summary (measured: an old "extracts and prints a valid about URL …"
    survived a re-describe inside the chain summary).
    """
    for box in boxes:
        member_ids = list(box['nodes'])
        members = set(member_ids)
        parts = [_sentence(text)
                 for (src, dst, _kind), text in outcomes.items()
                 if src in members and dst in members]
        if not parts:
            parts = [_sentence(prompt_summary(lines.get(nid) or
                                              _describe.does_of(
                                                  snapshot, snapshot.node(nid))))
                     for nid in member_ids if snapshot.node(nid) is not None]
        exits = [_sentence(text)
                 for (src, dst, kind), text in outcomes.items()
                 if kind == 'exec' and src in members and dst not in members]
        if exits:
            parts.append('Then ' + _lower_first(exits[0]))
            parts.extend(exits[1:3])
        if parts:
            box['note'] = _clip(' '.join(p for p in parts if p),
                                _flow.MAX_NOTE)
    return boxes


def _summary_prompt(snapshot, boxes, lines, order, order_text):
    """Everything the summary call needs, and only that.

    The box notes are a transcript of the wires; a summary written from them
    alone is a transcript with the connections sanded off.  So this call also
    gets the execution order, one line per node and the wiring's own defects —
    enough to say what the chain is FOR, which is the only thing a reader
    actually wants.  Bounded by ``SUMMARY_NODES_CHARS``, so a long chain still
    fits a small model's window.
    """
    node_lines, used = [], 0
    # The walk skips a pool, and a pool the summary never heard of is a hole in
    # the explanation: the off-walk nodes are listed after the walk order.
    walked = set(order)
    sequence = list(order) + [node.id for node in
                              sorted(snapshot.nodes.values(),
                                     key=lambda n: n.position)
                              if node.id not in walked]
    total = len(sequence)
    for position, node_id in enumerate(sequence):
        node = snapshot.node(node_id)
        if node is None:
            continue
        line = '- %s: %s' % (_clip(node.name or node.type or node.id, 40),
                             prompt_summary(lines.get(node_id, '')))
        if used + len(line) > SUMMARY_NODES_CHARS:
            node_lines.append('- … %d more node(s)' % (total - position))
            break
        node_lines.append(line)
        used += len(line) + 1

    parts = ['CHAIN ORDER: ' + order_text,
             'WHAT EACH NODE DOES:\n' + ('\n'.join(node_lines) or '- (none)'),
             'THE PARTS, IN EXECUTION ORDER:\n' + '\n'.join(
                 '%s — %s' % (box['title'], _clip(box['note'],
                                                  SUMMARY_NOTE_CHARS))
                 for box in boxes)]
    facts = _facts(snapshot)
    if facts:
        parts.append('TOPOLOGY FACTS:\n' + '\n'.join('- ' + f for f in facts))
    parts.append('Write the summary paragraph for this chain.')
    return 'THE CHAIN, IN BOXES:\n' + '\n\n'.join(parts)


def _facts(snapshot):
    """What the wiring itself says: branches, dead ends, illegal wires.

    Without this the summary guesses the strategy ("once the form fills, the
    triggering text appears") instead of reading it: a check hands execution
    down TWO named branches and they decide what the automation does next.
    """
    found = []
    for node_id in _describe.walk(snapshot)[1]:
        node = snapshot.node(node_id)
        if node is None or node.type != 'conditional':
            continue
        exits = []
        for role, word in ((_ports.BRANCH_TRUE, 'true'),
                           (_ports.BRANCH_FALSE, 'false'),
                           (_ports.LOOP_OUT, 'loop')):
            targets = [snapshot.node(e.dst_id) for e in snapshot.edges
                       if e.src_role == role and e.src_id == node_id
                       and e.kind == 'exec']
            names = [_clip(t.name or t.type or t.id, 34) for t in targets if t]
            if role == _ports.LOOP_OUT and not names:
                continue          # not a loop node: silence, not a dead end
            exits.append('%s → %s' % (word, ', '.join(names) if names
                                      else 'nothing wired'))
        found.append('check "%s": %s'
                     % (_clip(node.name or node.type or node.id, 34),
                        '; '.join(exits)))
        if len(found) >= SUMMARY_FACTS:
            break
    _lines, _order, visited, _steps = _describe.walk(snapshot)
    # What the branch list above already says is not repeated as a defect.
    found.extend(_clip(text, 160)
                 for text in _describe.violations(snapshot, visited)
                 if 'has no wire on its' not in text)
    return found[:SUMMARY_FACTS]


def describe(snapshot, generate, settings=None, progress=None, cancel=None):
    """Describe *snapshot* wire by wire -> ``{'flow', 'total', 'done', 'failed'}``.

    ``generate(prompt, system, settings)`` is the model call
    (``reasoning.generate``).  A wire the model cannot answer is recorded in
    ``failed`` and the pass CONTINUES — one bad answer must not throw away the
    twenty good ones — but the caller is told exactly how many and which.
    """
    def _say(text):
        if callable(progress):
            progress(text)

    def _stop():
        return bool(callable(cancel) and cancel())

    lines = node_lines(snapshot)
    outcomes, failed = {}, []

    # Stage 1b: what each step ACHIEVES whose meaning lives inside an artifact
    # it carries — a recording's actions, a code node's source.  Its line is
    # otherwise only the mechanism ("clicks New tab ×3", "runs Python: import
    # os, json"), and the meaning has no deterministic source.  The answer is
    # kept in FRONT of that mechanism by ``describe.acting`` itself, with the
    # intent passed as the node's ``description``: one sentence, one format.
    jobs_1b = meaning_jobs(snapshot, lines)
    for index, (node_id, ask) in enumerate(jobs_1b, 1):
        if _stop():
            break
        node = snapshot.node(node_id)
        name = _clip(node.name or node.type or node_id, 40)
        _say('intent %d/%d — %s' % (index, len(jobs_1b), name))
        try:
            reply = ask(generate, settings)
        except Exception as exc:          # one node, not the whole pass
            failed.append(('the %s %s' % (_kind_word(node), name),
                           str(exc) or exc.__class__.__name__))
            continue
        intent = _clip(_clean_reply(reply), MAX_INTENT)
        if not intent:
            failed.append(('the %s %s' % (_kind_word(node), name),
                           'the model answered nothing usable'))
            continue
        lines[node_id] = _describe.acting(SimpleNamespace(
            type=node.type, name=node.name,
            properties=dict(node.properties or {}, description=intent)))

    short = {node_id: prompt_summary(text) for node_id, text in lines.items()}
    order = order_of(snapshot)
    order_text = order_line(snapshot, order)
    jobs = connections(snapshot, order)

    for index, job in enumerate(jobs, 1):
        if _stop():
            break
        _say('connection %d/%d — %s' % (index, len(jobs), job['label']))
        try:
            reply = generate(prompt_for(job, snapshot, short, order_text),
                             _SYSTEM, settings)
        except Exception as exc:          # one wire, not the whole pass
            failed.append((job['label'], str(exc) or exc.__class__.__name__))
            continue
        text = answer_text(reply)
        if not text:
            failed.append((job['label'], 'the model answered nothing usable'))
            continue
        outcomes[(job['src'], job['dst'], job['kind'])] = text

    boxes = _flow.sections(snapshot, {})
    boxes = _section_notes(snapshot, boxes, outcomes, lines)
    # Stage 4: the ONE call over the whole chain.  ``_section_notes`` already
    # wrote the glued wires, so a failed call keeps a note instead of losing it.
    summary = ''
    if boxes and not _stop():
        _say('summary — the chain')
        try:
            summary = _summary_text(generate(
                _summary_prompt(snapshot, boxes, lines, order, order_text),
                _SUMMARY_SYSTEM, settings))
        except Exception as exc:
            failed.append(('the chain summary',
                           str(exc) or exc.__class__.__name__))
    if not summary and boxes:
        summary = boxes[0]['note']
    # The one box IS the chain: it prints the summary, so the canvas says what
    # the automation is FOR instead of reciting each stretch's actions.
    boxes = _flow.sections(snapshot, {'summary': summary})

    # Canvas order, not walk order: `flow.complete` reads these the same way.
    by_position = sorted(snapshot.nodes.values(), key=lambda n: n.position)
    flow = {
        'summary': _clip(summary, _flow.MAX_SUMMARY),
        'sections': boxes,
        'steps': [],
        'nodes': [{'node': node.id,
                   'does': _clip(lines[node.id], _flow.MAX_DOES),
                   # Stamped: the abstract recording intent above is prose, not
                   # something a refresh can derive again (``complete_static``
                   # keeps a stored line only for the node version it names).
                   'stamp': _flow.node_stamp(node.type, node.properties)}
                  for node in by_position],
        'stamp': '',
    }
    return {'flow': flow, 'total': len(jobs), 'done': len(outcomes),
            'failed': failed}
