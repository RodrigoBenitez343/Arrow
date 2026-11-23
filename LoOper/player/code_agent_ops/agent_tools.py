"""agent_tools.py — the Code node agent's toolset: what it may DO.

Same shape as the builder's tools (``player/builder/tools.py``), which is the
mechanism this panel was missing:

- ``TOOL_SPECS`` is the catalogue the system prompt lists (name, arguments,
  one-sentence meaning), so the model learns its options instead of guessing
  a reply shape;
- ``execute(name, arguments, ctx)`` is the deterministic Python for one call;
- every refusal RAISES ``ToolError`` — a refused change is a fact the model
  reports, never a silent no-op that teaches it the wrong thing.

The scope is the node's workspace: ``script.py`` is the entry script, every
other file is a project module/data file, and no path escapes the folder.
Reading, writing and editing are filesystem work only (no Qt), so a batch runs
off the UI thread; the panel syncs the editor from disk when the batch lands.

The four decisions the model makes per message map onto these tools:
talk (``reply`` + ``read_file``/``search``), change files (``write_file`` /
``edit_file``), use the terminal (``terminal`` / ``run_node``), or ask the
user (``ask_user``).
"""
import os
import re

from player.code_agent_ops import parsing
from player.code_agent_ops.constants import (
    MAIN_FILE,
    PROJECT_SKIP_DIRS,
)
from player.code_agent_ops.devtools import _format_run_record

__all__ = [
    'TOOL_SPECS',
    'TOOL_NAMES',
    'WRITE_TOOLS',
    'ASK_TOOL',
    'ROUTE_ANSWER',
    'ToolError',
    'execute',
    'protocol',
    'route_criteria',
    'route_arguments',
]

#: Lines returned by one read_file call (a whole module still arrives; a
#: 4000-line file is served in windows the model asks for by number).
MAX_READ_LINES = 800
#: Files listed by list_files.
MAX_LISTED_FILES = 200
#: Chars of one tool result carried back into the model's next turn.
RESULT_CLIP = 4000

#: The tool that ends the turn and hands the decision back to the user.
ASK_TOOL = 'ask_user'

#: Tools that CHANGE the workspace.  A batch that used one makes the panel
#: re-read the project, persist it on the node and (for script.py) run it.
WRITE_TOOLS = ('write_file', 'edit_file')

TOOL_SPECS = (
    {
        'name': 'read_file',
        'arguments': '{"path": "helpers.py", "start": 1, "end": 120}',
        'description': (
            'Read one project file with line numbers. "path" defaults to '
            'script.py; start/end are optional line numbers. Read before you '
            'edit: an edit\'s SEARCH side must match the file exactly.'),
    },
    {
        'name': 'list_files',
        'arguments': '{}',
        'description': (
            'Every file in the node project with its size. Call it when you '
            'do not know what already exists.'),
    },
    {
        'name': 'search',
        'arguments': '{"pattern": "<text or regex>", "path": "*"}',
        'description': (
            'Find a string/regex across the project (file:line:text). "path" '
            'narrows it to one file.'),
    },
    {
        'name': 'write_file',
        'arguments': '{"path": "helpers.py", "content": "<the whole file>"}',
        'description': (
            'Create or overwrite ONE file with complete content. "path" '
            '"script.py" replaces the node\'s entry script. Use edit_file for '
            'a small change to a file that already exists.'),
    },
    {
        'name': 'edit_file',
        'arguments': ('{"path": "script.py", "search": "<exact current '
                      'lines>", "replace": "<new lines>"}'),
        'description': (
            'Replace ONE exact, unique passage of a file (whitespace '
            'included). The panel applies it mechanically: a SEARCH side that '
            'matches zero or several times is refused, so copy the lines from '
            'a read_file result.'),
    },
    {
        'name': 'run_node',
        'arguments': '{}',
        'description': (
            'Execute script.py the way the chain does and return stdout, '
            'stderr, traceback and the result value. Use it to verify a '
            'change.'),
    },
    {
        'name': 'terminal',
        'arguments': ('{"command": "<shell command>", "input": "<stdin>", '
                      '"kill": false, "timeout": 60}'),
        'description': (
            'The node\'s own shell (cwd = project folder, the node venv on '
            'PATH). "command" starts a job and returns what it printed; pass '
            '"input" to answer a prompt that is still waiting, "kill": true to '
            'stop it. Use it for pip, tests, git, dir/list — anything the '
            'node script itself does not do.'),
    },
    {
        'name': ASK_TOOL,
        'arguments': '{"question": "<what you need to know>", '
                     '"options": ["<choice>", "<choice>"]}',
        'description': (
            'Ask the user ONE question and end the turn with their answer '
            'pending. Use it for a decision that is genuinely theirs (a name, '
            'a target, a trade-off). Never ask what reading the project can '
            'answer, and never ask to be told whether to run something you '
            'can run yourself.'),
    },
)

TOOL_NAMES = tuple(spec['name'] for spec in TOOL_SPECS)

#: The key the router returns when a plain-language turn is an ANSWER, not a
#: request for a tool (Laya's `choice` needs that option to exist, or it must
#: force the sentence into some tool).
ROUTE_ANSWER = 'respond'

#: Tools a prose request may be routed to: inspection only.  A writer needs
#: content and a command needs a command line - neither can be inferred from
#: a sentence, so those stay the model's to call.
ROUTE_TOOLS = ('read_file', 'list_files', 'search', 'run_node')


class ToolError(Exception):
    """A tool refused or could not do its job.  The text is model-facing."""


# ---------------------------------------------------------------- helpers

def _workspace(ctx):
    ws = str((ctx or {}).get('workspace') or '')
    if not ws or not os.path.isdir(ws):
        raise ToolError(
            'this Code node has no project folder on disk yet, so its files '
            'cannot be read or written')
    return ws


def _main_file(ctx):
    return str((ctx or {}).get('main_file') or MAIN_FILE)


def _web_mode(ctx):
    """True when this node runs JavaScript inside the shared browser."""
    lang = str((ctx or {}).get('language') or 'python').strip().lower()
    return lang in ('js', 'javascript', 'web')


def _rel(arguments, default=''):
    rel = str((arguments or {}).get('path')
              or (arguments or {}).get('file') or '').strip()
    if not rel:
        rel = str(default or '')
    return rel.replace('\\', '/').strip('/')


def _abs(ctx, rel):
    """Absolute path inside the workspace, or a refusal (never an escape)."""
    try:
        return parsing._safe_join(_workspace(ctx), rel)
    except ValueError:
        raise ToolError(
            '%r is not inside the node project — give a path relative to its '
            'folder, e.g. "helpers.py" or "data/seed.json"' % rel)


def _read(path):
    with open(path, 'r', encoding='utf-8', errors='replace') as handle:
        return handle.read()


def _write(path, text):
    folder = os.path.dirname(path)
    if folder:
        os.makedirs(folder, exist_ok=True)
    with open(path, 'w', encoding='utf-8', newline='\n') as handle:
        handle.write(text)


# ---------------------------------------------------------------- tools

def read_file(ctx, arguments):
    rel = _rel(arguments, _main_file(ctx))
    path = _abs(ctx, rel)
    if not os.path.isfile(path):
        raise ToolError(
            'there is no project file %r — list_files shows what exists' % rel)
    text = _read(path)
    lines = text.splitlines()
    try:
        start = max(1, int((arguments or {}).get('start') or 1))
    except (TypeError, ValueError):
        start = 1
    end = (arguments or {}).get('end')
    try:
        end = int(end) if end else len(lines)
    except (TypeError, ValueError):
        end = len(lines)
    end = max(start, min(end, len(lines) or 1))
    window = '\n'.join('%4d | %s' % (i, lines[i - 1])
                       for i in range(start, end + 1)
                       if i - 1 < len(lines))
    head = '%s (lines %d-%d of %d)' % (rel, start, end, len(lines))
    if end < len(lines):
        window += ('\n... [%d line(s) below; read on with start=%d]'
                   % (len(lines) - end, end + 1))
    return head + '\n' + (window or '(empty file)')


def list_files(ctx, arguments):
    root = _workspace(ctx)
    entries = []
    for base, dirs, names in os.walk(root):
        dirs[:] = sorted(d for d in dirs if d not in PROJECT_SKIP_DIRS)
        for name in sorted(names):
            full = os.path.join(base, name)
            rel = os.path.relpath(full, root).replace('\\', '/')
            try:
                size = os.path.getsize(full)
            except OSError:
                size = -1
            entries.append((rel, size))
    if not entries:
        return '(the project folder is empty — write_file creates the first file)'
    entries.sort()
    lines = ['PROJECT FILES (%d)' % len(entries)]
    for rel, size in entries[:MAX_LISTED_FILES]:
        lines.append('  %-48s %8s' % (rel, '?' if size < 0 else size))
    if len(entries) > MAX_LISTED_FILES:
        lines.append('  ... %d more' % (len(entries) - MAX_LISTED_FILES))
    return '\n'.join(lines)


def search(ctx, arguments):
    pattern = str((arguments or {}).get('pattern')
                  or (arguments or {}).get('query') or '')
    if not pattern:
        raise ToolError('search needs "pattern": the text to look for')
    root = _workspace(ctx)
    spec = _rel(arguments, '*') or '*'
    main_rel = _main_file(ctx)
    try:
        main_text = _read(os.path.join(root, main_rel))
    except OSError:
        main_text = ''
    rel_files = []
    for base, dirs, names in os.walk(root):
        dirs[:] = [d for d in dirs if d not in PROJECT_SKIP_DIRS]
        for name in names:
            rel = os.path.relpath(os.path.join(base, name), root)
            rel = rel.replace('\\', '/')
            if rel != main_rel:
                rel_files.append(rel)
    return parsing._run_grep(pattern, spec, root, main_text, rel_files)


def write_file(ctx, arguments):
    rel = _rel(arguments, _main_file(ctx))
    if not rel:
        raise ToolError('write_file needs "path": the file to write')
    _refuse_code_module(ctx, rel)
    content = (arguments or {}).get('content')
    if content is None:
        content = (arguments or {}).get('text')
    if content is None:
        raise ToolError('write_file needs "content": the whole file text')
    path = _abs(ctx, rel)
    existed = os.path.isfile(path)
    _write(path, str(content))
    return ('%s %s (%d line(s))%s'
            % ('replaced' if existed else 'created', rel,
               len(str(content).splitlines()),
               ' — this is the node\'s entry script' if rel == _main_file(ctx)
               else ''))


def edit_file(ctx, arguments):
    rel = _rel(arguments, _main_file(ctx))
    if not rel:
        raise ToolError('edit_file needs "path": the file to edit')
    _refuse_code_module(ctx, rel)
    path = _abs(ctx, rel)
    if not os.path.isfile(path):
        raise ToolError(
            'there is no project file %r — write_file creates a new file'
            % rel)
    pairs = _hunks(arguments)
    current = _read(path)
    new_text, ok, error = parsing._apply_hunks(current, pairs)
    if not ok:
        raise ToolError(error)
    if new_text == current:
        raise ToolError('the edit changes nothing — the NEW side is identical '
                        'to the current file')
    _write(path, new_text)
    return ('edited %s (%d hunk(s))%s'
            % (rel, len(pairs),
               ' — this is the node\'s entry script' if rel == _main_file(ctx)
               else ''))


def _refuse_code_module(ctx, rel):
    """WEB mode has ONE script: a helper .py/.js is never imported or run.

    The browser executes only the entry script's text, so a module written
    beside it is dead weight that also teaches the model it is writing a
    normal Python project.  Refusing loudly keeps the turn on the contract.
    """
    if not _web_mode(ctx) or rel == _main_file(ctx):
        return
    if rel.lower().endswith(('.py', '.pyw', '.js')):
        raise ToolError(
            'this Code node is WEB mode: %s is ONE JavaScript script that '
            'runs inside the shared browser page, and no other script is '
            'imported or run. Put the logic in %s; a data file may be '
            '.json/.txt/.csv.' % (_main_file(ctx), _main_file(ctx)))


def _hunks(arguments):
    """``[(search, replace)]`` from one pair or an explicit list."""
    args = arguments or {}
    raw = args.get('hunks')
    pairs = []
    if isinstance(raw, list) and raw:
        for item in raw:
            if not isinstance(item, dict):
                raise ToolError('every entry of "hunks" needs "search" and '
                                '"replace"')
            pairs.append((_side(item, 'search'), _side(item, 'replace')))
    else:
        pairs.append((_side(args, 'search'), _side(args, 'replace')))
    empty = [i for i, (search, _r) in enumerate(pairs) if not search.strip()]
    if empty:
        raise ToolError('a SEARCH side cannot be empty — copy the exact lines '
                        'from a read_file result')
    return pairs


def _side(item, key):
    value = item.get(key)
    if value is None:
        value = item.get('old' if key == 'search' else 'new')
    if value is None:
        raise ToolError('edit_file needs "search" and "replace" (the exact '
                        'current lines and what they become)')
    return str(value).replace('\r\n', '\n')


def run_node(ctx, arguments):
    runner = (ctx or {}).get('run_node')
    if not callable(runner):
        raise ToolError('run_node is not available in this panel state')
    record = runner() or {}
    body = _format_run_record(record) or '(no output)'
    return '[%s]\n%s' % ('ok' if record.get('ok') else 'failed', body)


def terminal(ctx, arguments):
    session = (ctx or {}).get('terminal')
    if session is None:
        raise ToolError('the terminal is not available in this panel state')
    args = arguments or {}
    return session.run(
        command=args.get('command') or args.get('cmd') or '',
        cwd=_workspace(ctx),
        path_prefix=str((ctx or {}).get('path_prefix') or ''),
        input_text=args.get('input') if 'input' in args else None,
        kill=bool(args.get('kill')),
        timeout=args.get('timeout'),
    )


def ask_user(ctx, arguments):
    question = str((arguments or {}).get('question')
                   or (arguments or {}).get('message') or '').strip()
    if not question:
        raise ToolError('ask_user needs "question": the one thing you need')
    options = (arguments or {}).get('options') or []
    if isinstance(options, str):
        options = [options]
    listed = ', '.join(str(o) for o in options if str(o).strip())
    return ('asked the user: %s%s — the request ends here; their next message '
            'is the answer.' % (question, (' (options: %s)' % listed)
                                if listed else ''))


def execute(name, arguments, ctx):
    """Run ONE tool call.  Raises ``ToolError`` on every failure."""
    name = str(name or '').strip()
    if not isinstance(arguments, dict):
        raise ToolError('tool %r arguments must be an object' % name)
    if name == 'read_file':
        return read_file(ctx, arguments)
    if name == 'list_files':
        return list_files(ctx, arguments)
    if name == 'search':
        return search(ctx, arguments)
    if name == 'write_file':
        return write_file(ctx, arguments)
    if name == 'edit_file':
        return edit_file(ctx, arguments)
    if name == 'run_node':
        return run_node(ctx, arguments)
    if name == 'terminal':
        return terminal(ctx, arguments)
    if name == ASK_TOOL:
        return ask_user(ctx, arguments)
    raise ToolError('unknown tool %r — the only tools are: %s'
                    % (name, ', '.join(TOOL_NAMES)))


def protocol(language='python'):
    """The tool block of the system prompt (catalogue + envelope).

    The examples follow the node's language: a WEB-mode node has one script,
    so offering ``helpers.py`` there invites a Python module the browser can
    never run (and a model that copies examples over rules writes one).
    """
    js = str(language or 'python').strip().lower() in ('js', 'javascript', 'web')
    example = 'script.py' if js else 'helpers.py'
    lines = [
        'Reply with ONE JSON object and nothing else:',
        '{"reply": "<what you say to the user>", "actions": [{"name": "...", '
        '"arguments": {...}}]}',
        '"actions" may be [] when the reply alone answers. Each action runs; '
        'its result comes back before your next reply.',
        '',
        'TOOLS',
    ]
    for spec in TOOL_SPECS:
        args = spec['arguments'].replace('helpers.py', example)
        desc = spec['description'].replace('helpers.py', example)
        lines.append('- %s %s' % (spec['name'], args))
        lines.append('    %s' % desc)
    lines.append('')
    if js:
        lines.append(
            'WEB MODE: %s is the only script - JavaScript running inside the '
            'browser page. Write JavaScript in it; never Python, and never a '
            'helper module (nothing else is imported or run).' % example)
    lines.append('The only tool names are %s — never invent one.'
                 % ', '.join(TOOL_NAMES))
    lines.append('Never emit tool-call markup (DSML / XML invoke blocks): a '
                 'call is an entry in "actions" and nothing else.')
    return '\n'.join(lines)


def route_criteria():
    """``{tool: meaning}`` for Laya's ``choice``, answer option included.

    The runner shell asks ONE encoder pass which tool a plain-language request
    asks for.  Only the catalogue's first sentence is offered, so the choice
    stays about the ACTION rather than about the phrasing.
    """
    specs = {spec['name']: spec for spec in TOOL_SPECS}
    criteria = {ROUTE_ANSWER: 'No tool: the text is an answer, not a request'}
    for name in ROUTE_TOOLS:
        spec = specs.get(name)
        if spec:
            criteria[name] = spec['description'].split('. ')[0]
    return criteria


def route_arguments(name, text):
    """Arguments a routed tool can take from the sentence itself.

    ``None`` means the sentence carries nothing usable (a search with no
    pattern), so the caller treats the turn as an answer instead of running a
    tool that would only refuse.
    """
    body = str(text or '')
    quoted = re.findall(r"['\"`]([^'\"`]{1,120})['\"`]", body)
    if name == 'search':
        if not quoted:
            return None
        return {'pattern': quoted[0]}
    if name == 'read_file':
        token = re.search(
            r'[A-Za-z0-9_./-]+\.(?:py|pyw|json|txt|md|js|csv|ya?ml|ini|toml)',
            body)
        return {'path': token.group(0)} if token else {}
    return {}
