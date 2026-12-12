# Arrow Node Runbook

Reference for reading and authoring Arrow chains: what every node does, the
role of every port it exposes, and how the wiring composes behaviour.

> Generated from `LoOper/player/builder/runbook.py` — edit the source, then
> run `python -m player.builder.runbook --write`.

## Ports carry roles, not just names

An Arrow chain has two kinds of edge, and they are never interchangeable:

- **Execution edges** decide *when* a node runs: `output` (exec out) into
  `input` (exec in). A conditional routes on `true` / `false`; a FILE-LOOP
  conditional (`loop_type` + `sequence_file`) exposes a single `output`.
- **Data edges** decide *what* a node sees, and every destination port has
  its own meaning: `input.data -> llm.prompt` REPLACES the prompt template;
  `llm.context -> context.ctx_in` STORES that turn; `context.ctx_out ->
  llm.context` SERVES the pool; code nodes use their declared NAMED IO
  ports (their base `output` only carries execution, `error` is the failure
  branch); an orchestrator LLM takes chains on `tools` and sub-brains on
  `brains`. A context pool is PASSIVE: never executed, only written and
  consulted through its data ports.

## How chains are built

The builder chat changes only what the user SELECTED: `edit_node`
writes declared settings on a selected node, `wire_nodes` connects or
disconnects the wire between exactly two selected nodes. It never creates,
deletes or records anything. Chains are authored on the canvas (nodes + their
dialogs) and recorded with the recorders; the panel can load documents into a
selected node's own field — a context node's Documents / Skills streams, an
LLM's system message, a sequence's recording path.


## Node reference

### Input (`input`)

Data injection / asking: resolves a value (agent slot, default, carry, or a user question) and feeds it downstream; decision mode also judges it and routes true/false.

- **Inputs:** `input`, `data`
- **Outputs:** `output`, `data`

**Fields:**
- `label` — the slot's name; agent_modifiable slots are advertised by this label (bind_input targets it)
- `default_value` — value used when nothing else resolves
- `user_prompt` — the question shown in agent mode
- `passthrough` — data-only mode: no screen typing, just the value
- `web_mode` — resolve from the shared browser page instead of asking
- `agent_modifiable` — the agent (or a bound value) fills this slot
- `question_mode` — how the node asks: free text / yes-no / choices
- `choices` — the fixed answer set for choice questions
- `route_on_answer` — yes/no answers drive the true/false ports
- `accept_text` — accept free text alongside a choice question
- `decision_mode` — the node itself judges the resolved value
- `decision_criterion` — natural-language criterion for the judgement
- `decision_evaluator` — llm (one small turn) or laya (embedded, typed)
- `decision_model` — provider:model for the judgement; blank borrows the chain LLM node, else the app default
- `decision_default` — the fail-closed branch a decision takes when the judgement cannot run
- `accept_images` — accept pasted/attached images as the value
- `accept_documents` — accept attached documents as the value
- `tts_enabled` — speak the resolved value
- `tts_text` — spoken text instead of the raw value
- `description` — what this slot is for, in full (the Builder fills it, the dialog edits it)

**Modes:**
- `passthrough` — data-only: resolves the value and forwards it; nothing is typed on screen
- `ask` — asks the user (question_mode text/yes_no/choice); route_on_answer drives the true/false ports on yes/no
- `web` — web_mode: types the resolved value into the shared browser's focused editable instead of the desktop
- `agent slot` — agent_modifiable: the agent (or bind_input) fills it; advertised to the planner by its label
- `decision` — decision_mode: judges its own resolved value against decision_criterion (evaluator llm or laya) and routes true/false; decision_default picks the fail-closed branch

**Use it when:**
- A chain needs a parameter or the user's goal before acting.
- A step needs a yes/no gate (decision mode + route_on_answer).
- The agent should fill a value at run time (agent_modifiable).

**Ask the user when:**
- What the slot means / the exact question wording.
- The choice set or default value when the goal does not say it.

**Example:** Input 'query' (agent_modifiable, question_mode=free) -> drives a search sequence.

### Output (`output`)

Result sink: names the finished value and shows it to the user/agent (agent_visible, render_mode, popup_on_finish).

- **Inputs:** `input`
- **Outputs:** `output`

**Fields:**
- `label` — what the result is called
- `variable_name` — variable the result publishes under
- `agent_visible` — the agent (chat mode) can read this result
- `overlay_visible` — show it on the canvas overlay
- `popup_on_finish` — pop a dialog when the chain finishes
- `render_mode` — how it is rendered: text | audio | image | html | markdown
- `show_rating` — show the thumbs-rating control on the popup (feedback feeds description repair)
- `image_source` — the image to show in image render mode
- `tts_enabled` — speak the result
- `tts_text` — spoken text instead of the raw result
- `description` — what this result is, in full (the Builder fills it, the dialog edits it; the box and the digest quote it, so never a headline)

**Modes:**
- `agent_visible` — the agent (chat mode) can read this result
- `overlay_visible` — post it to the agent chat overlay
- `popup_on_finish` — pop a dialog when the chain finishes (manual runs)
- `tts` — speak the collected content (tts_text as the fallback)

**Use it when:**
- A system chain needs to hand a result back to the user/agent.
- A scraping/extraction chain must expose what it found.

**Ask the user when:**
- Whether the result should be agent-visible or a UI popup.

**Example:** Output variable_name='jobs' agent_visible=true.

### LLM (`llm`)

Reasoning/generation: a prompt over a model; orchestrator_mode makes it the goal-loop brain over chains wired to tools, with sub-brains on brains.

- **Inputs:** `input`, `prompt`, `context`, `+ orchestrator: tools, brains`
- **Outputs:** `output`, `context`, `+ orchestrator: trace, route`

**Fields:**
- `prompt` — the prompt template ({variable} placeholders allowed); text wired to the 'prompt' port REPLACES it
- `system_message` — system instructions (never replaced by ports)
- `model` — provider:model for BYOK/cloud, an Ollama tag, or a GGUF name for the local engine; blank = chain/app default
- `temperature` — sampling temperature
- `max_tokens` — generation budget
- `api_url` — override the gateway URL for this node
- `write_text` — type the answer on screen
- `use_vision` — send a screenshot to a vision model
- `vision_model` — the vision model used when use_vision is on
- `screenshot_enabled` — capture the screen for the call
- `input_source` — where input text comes from (none/clipboard/...)
- `orchestrator_mode` — ON = this node becomes the system brain
- `orch_max_steps` — maximum orchestrator steps per run
- `orch_goal` — the standing goal the brain loops toward
- `orch_synthesize` — synthesize a final answer after the loop
- `orch_synthesis_system` — system prompt for that synthesis
- `orch_use_goal_ledger` — track goal progress in a ledger across orchestrator steps
- `orch_headless` — run the orchestrator's web work headless
- `use_llamacpp` — run against the built-in llama.cpp engine
- `llamacpp_model_path` — GGUF file for the engine
- `llamacpp_kv_type` — KV cache quant level (auto/q8_0/f16/q4_0...)
- `web_mode` — reason over the shared browser page
- `semantic_description` — what this node does (agent routing)
- `output_variable` — variable the answer publishes under
- `use_async` — run the call on a worker (UI stays responsive)
- `ocr_region` — screen region read with OCR before the call
- `ocr_confidence` — OCR acceptance floor for that read
- `typing_batch_size` — characters per batch when write_text types
- `typing_batch_delay` — delay between typing batches (seconds)
- `rag_top_k` — retrieved chunks fed from the direct RAG store
- `description` — what this step does, in full (the Builder fills it, the dialog edits it; the digest quotes it)

**Modes:**
- `vanilla` — orchestrator_mode OFF: one prompt over a model; text wired to the prompt port REPLACES the template
- `orchestrator` — orchestrator_mode ON: the system brain: a goal loop (orch_goal) over the chains wired to tools, sub-brains on brains, trace/route outputs; orch_max_steps caps one activation
- `vision` — use_vision + screenshot_enabled: the call carries a screenshot to vision_model
- `web` — web_mode: reasons over the shared browser page

**Use it when:**
- A step needs judgement, extraction, or generation.
- A system chain needs its brain: orchestrator_mode=true.
- A nested level needs a sub-brain (its own orchestrator chain).

**Ask the user when:**
- The goal/persona when the user's wording does not state it.
- Which model/provider when the choice matters to them.

**Example:** LLM orchestrator_mode=true, tools port <- scraping chain_import, brains port <- login sub-brain.

### Code (`code`)

Deterministic logic: a self-contained Python script; data travels through NAMED IO ports (the node's IO editor) — it reads the declared input variables and sets the declared outputs (defaults: data in, result out).

- **Inputs:** `input`
- **Outputs:** `output`, `error`

**Fields:**
- `code` — the Python source; reads the named input var, sets the named output var
- `gen_model` — provider:model the coder model uses to write it
- `input_vars` — declared named input ports (JSON [{name,type}]) the code reads
- `output_vars` — declared named output ports (JSON [{name,type}]) the code sets
- `description` — what this step computes, in full (the Builder fills it, the dialog edits it)

**Modes:**
- `static` — the code text IS the program (named input var in, named output var out) — exact every run, no model in the loop
- `generated` — the Code Node Studio chat authors the code from gen_prompt with gen_model; the node still runs the plain text

**Use it when:**
- Parsing/transforming data (JSON, CSV, regex, math).
- Anything that must be exact every run (no model in the loop).

**Ask the user when:**
- What the transformation must produce when the goal is vague.

**Example:** Code: result = [j for j in input_data if j['remote']].

### Conditional (`conditional`)

Branching: routes its true/false output ports on a criterion (one small LLM turn or Laya); web_mode routes on the shared browser page condition instead.

- **Inputs:** `input`
- **Outputs:** `true`, `false`

**Fields:**
- `label` — what the branch decides
- `decision_criterion` — the natural-language condition
- `decision_evaluator` — llm (one small turn) or laya (typed, fast)
- `web_mode` — judge a browser-page condition instead
- `web_condition_type` — which web condition (presence/text/url/...)
- `llm_model` — provider:model for the judgement; blank = default
- `condition_type` — which evaluator routes it (llm / code / presence / ocr / loops — the dialog sets it)
- `llm_prompt` — the criterion an LLM validates (condition_type llm)
- `llm_engine` — ollama | llamacpp — where the evaluator runs
- `llm_use_vision` — let the evaluator read a screenshot too
- `llm_timeout` — evaluator timeout in seconds
- `code` — python for condition_type code: set result True/False
- `image_caption` — what the attached template image SHOWS (written once by the vision model; the description reads it instead of the file name)
- `image_path` — the template the check matches on screen (a captured trigger or a picked image file)
- `image_data` — a pasted template (base64), used when no file is set
- `threshold` — match score the template must reach
- `confidence` — OCR confidence a read must reach
- `timeout` — seconds the check waits for its condition
- `wait_time` — seconds a wait-type check pauses
- `max_attempts` — how many reads the check takes before failing
- `target_text` — the text the check looks for on screen
- `ocr_text` — text expected inside the picked OCR region
- `region` — the picked OCR search box (JSON [x,y,w,h]); blank = the whole screen
- `case_sensitive` — match the text's case exactly
- `target_x` — target box the scroll/layout check aligns to (x)
- `target_y` — target box y
- `target_w` — target box width
- `target_h` — target box height
- `web_timeout` — seconds the browser-page check waits
- `web_element_locator` — locator JSON of the element the web check waits to appear
- `web_layout_locator` — locator JSON the web layout check scrolls to
- `web_text_source` — page | element — where the page text check reads
- `web_text_locator` — locator JSON of the element whose text is read
- `web_target_text` — the text the page check looks for
- `web_js` — javascript for the browser_js check (truthy = true branch)
- `web_llm_prompt` — the page condition an LLM judges (web llm check)
- `web_llm_model` — provider:model for that web judgement
- `web_llm_engine` — ollama | llamacpp — where it runs
- `web_case_sensitive` — match the page text's case exactly
- `description` — what this check decides (orchestrator routing context)
- `loop_type` — file-loop kind (while/until/...); with sequence_file the node loops the file and exposes a single output
- `loop_position` — where the loop sits relative to the file (pre/post)
- `sequence_file` — the recording a FILE-LOOP conditional replays
- `loop_condition` — the criterion the loop re-checks each pass
- `max_loops` — cap on loop passes for a file loop

**Modes:**
- `desktop visual` — web_mode OFF: routes on the screen — presence/absence triggers, OCR, layout match, and while/until loops
- `web` — web_mode ON: routes on the shared browser page; web_condition_type = element_located | text_present | browser_js | llm | layout_match
- `ports` — true / false outputs; the unchosen branch is skipped

**Use it when:**
- The chain must take different paths on a judgement.
- Error/fallback routing (true = happy path, false = recovery).

**Ask the user when:**
- What decides the branch when the goal does not say it.
- Which path is the safe default (fail-open vs fail-closed).

**Example:** Conditional 'page shows results' -> true: extract, false: retry search.

### Chain Import (`chain_import`)

Composition: runs another chain file in place; classify_chain makes it a brain (orchestrator inside) or a tool chain.

- **Inputs:** `input`
- **Outputs:** `output`

**Fields:**
- `chain_file_path` — the chain JSON to run (the spelling a saved chain file uses)
- `chain_file` — the same path on a LIVE node (the canvas spelling)
- `import_mode` — full / sequences_only / nodes_only
- `loop_count` — how many times to run it
- `prefix` — prefix added to the imported node names
- `enabled` — temporarily bypass without deleting
- `description` — what this imported chain is for (orchestrator routing context)

**Modes:**
- `import_mode` — full | sequences_only | nodes_only — how much of the file runs
- `repeat` — loop_count runs the imported chain N times with extra_delay between passes
- `brain vs chain` — kind is decided by content (classify_chain): contains an orchestrator → wired to brains, otherwise a deterministic chain → tools

**Use it when:**
- Compose an existing chain into a system chain (tools port).
- Wire a sub-brain into an orchestrator (brains port).

**Ask the user when:**
- Which existing chain to import (list chains for the user).

**Example:** Chain_import 'linkedin scrape.json' on the tools port.

### Sequence (desktop) (`sequence`)

Recorded desktop actions: replays a sequences/*.json captured by the desktop recorder (clicks, typing, scrolls, drags).

- **Inputs:** `input`
- **Outputs:** `output`, `entity_exhausted`, `fallback`

**Fields:**
- `sequence_file` — the recording file
- `description` — what the recording does (agent routing)
- `loop_count` — run the recording N times
- `extra_delay` — seconds between passes / before replay
- `use_app_opened` — target the app this sequence opened
- `auto_scroll_repeat` — auto-scroll a repeating set to the rows scrolled out of the list's viewport (on by default; off = stop at the rows on screen)
- `click_drift_min` — min random px offset per click (0 = exact)
- `click_drift_max` — max random px offset per click (0 = exact)
- `branch_items` — toggles that ADD branch ports: entity_exhausted (nothing left to click in the Insert-marked repeating set) and fallback (a step could not be performed: no match, error, or its fallback sequence ran). A port only exists while its toggle is on; priority fallback > entity_exhausted > output.
- `step_match` — per-step match strictness: {step index: exact | high | medium | loose}. Each step runs ONE template check at that confidence (exact = element or identical pixels only); a miss FAILS the step and routes fallback - no looser check runs after it.

**Modes:**
- `element-first` — replays by re-finding the recorded UIA element and clicking its live box (survives a moved window / scrolled list)
- `visual` — clicks recorded with right-Ctrl (match='visual') replay by template-matching the recorded image crop
- `captioned clicks` — a click with no UIA name keeps the crop it replays; Describe writes image_caption on the action (via the vision model) so the description says what the click targets instead of a bare coordinate
- `repeating set` — Insert-marked rows: each pass clicks the NEXT unclicked row of the recorded set
- `app guard` — the recorded app (app_context) is verified and focused before replay

**Use it when:**
- A step is mechanical desktop interaction the user demonstrated.
- Login/navigation flows on native apps.

**Ask the user when:**
- Always ask the user to RECORD the step when no recording exists.

**Example:** Sequence 'click apply.json' after a form chain.

### Web Sequence (`web_sequence`)

Recorded DOM actions: replays a web_sequences/*.json captured by the CDP web recorder — element-targeted, cursor never hijacked.

- **Inputs:** `input`
- **Outputs:** `output`, `page_text`, `page_html`, `title`, `url`, `entity_exhausted`

**Fields:**
- `session_file` — the web recording file (recordings live in web_sequences/)
- `sequence_file` — legacy alias for session_file
- `name` — display name of the recording
- `description` — what the recording does (agent routing)
- `loop_count` — run the recording N times
- `speed` — replay speed multiplier
- `headless` — replay without showing the browser window
- `native_actions` — trusted CDP input first (off = JS dispatch)
- `repeat_mode` — count | repeating set (advance the entity set)
- `extra_delay` — seconds before / between passes
- `extract_items` — toggles that ADD output ports: page_text, page_html, title, url (data) and entity_exhausted (a BRANCH port taken instead of `output` once no repeating element is left to click). A port only exists while its toggle is on.

**Modes:**
- `dom replay` — acts on real elements in the shared browser (CDP) — the physical cursor is never hijacked
- `repeating set` — marked element lists advance to the next unhandled entity each pass

**Use it when:**
- The step happens in the shared browser (DOM-driven).
- Prefer this over desktop sequences for any web action.

**Ask the user when:**
- Always ask the user to RECORD the web step when none exists.

**Example:** Web_sequence 'search bar.json' -> 'open profile.json'.

### Form Filler (`form_filler`)

Fills one page of a form with a small LLM: profiles the fields (fields_include/skip), answers each, verifies and repairs; learned answers are reused.

- **Inputs:** `input`, `ctx_in`
- **Outputs:** `output`, `ctx_out`

**Fields:**
- `mode` — web or desktop form
- `instruction` — what the filling should accomplish
- `fields_include` — fields to fill (names/labels)
- `fields_skip` — fields to leave alone
- `engine` — which engine runs the filler
- `model` — provider:model for the per-field answers
- `verify` — verify each answer before submitting
- `repair` — retry/repair failed fields
- `crag_enabled` — screen the retrieved context with CRAG before answering each field
- `crag_decompose_mode` — how CRAG splits the retrieval query (excerption)
- `crag_top_k` — retrieved chunks kept per fill
- `description` — what this fill accomplishes (orchestrator routing context)

**Modes:**
- `web` — mode=web: fills the shared browser page
- `desktop` — mode=desktop: fills the focused desktop window
- `verify / repair` — verify each answer and retry failed fields; learned answers are reused so common fields stop re-generating

**Use it when:**
- A page has many fields and the values come from context.
- Job-application / signup forms with learned answers.

**Ask the user when:**
- Which values the user wants when context does not carry them.

**Example:** Form_filler mode=web, fields_skip='cover letter'.

### Handle (`handle`)

Vision-grounded screen action: locates the goal object on a screenshot (LocateAnything-3B) and clicks or drags it — the fallback when a step is too unstable to record.

- **Inputs:** `input`, `data`
- **Outputs:** `output`, `data`

**Fields:**
- `action_type` — click or drag (which grounded action the node performs)
- `goal_description` — the on-screen goal to locate (click target, or drag source)
- `target_description` — where a drag ends (drag only)
- `description` — what this grounded action does, in full (the Builder fills it, the dialog edits it)

**Modes:**
- `click / drag` — action_type: one grounded action per activation (drag grounds the source, then the target)
- `web` — web_mode: grounds on the shared browser page instead of the desktop screen
- `agent-adaptive` — agent_adaptive: a connected Input (or the user) supplies the goal text when the node has none

**Use it when:**
- A step cannot be recorded because the UI varies each run.
- Recovering from popups/dialogs that move around.

**Ask the user when:**
- Whether the step is stable enough to record instead (prefer recordings; handle is the fallback).

**Example:** Handle prompt='dismiss the cookie banner'.

### Context (`context`)

Persistent memory across turns: stores turn records (SQLite) so the next turn carries what happened.

- **Inputs:** `ctx_in`
- **Outputs:** `ctx_out`

**Fields:**
- `label` — what this memory is about
- `persistent` — keep records across runs
- `clear_on_finish` — wipe the store when the chain completes
- `max_history` — how many turn records to keep
- `scope` — local (this chain only) or global (shared store)
- `documents` — JSON list of file paths (or literal notes) the pool reads and serves as its Documents stream
- `skills` — JSON list of skill files / free-text notes served as its Skills stream
- `index_ephemeral` — index this material for ONE run only (scraped, never read again)
- `description` — what this memory holds, in full (the Builder fills it, the dialog edits it)

**Modes:**
- `persistent` — keep turn records across runs (off = per-run)
- `scope` — local = this chain only; global = shared store other chains can read
- `clear_on_finish` — wipe the store when the chain completes

**Use it when:**
- A repeated agent flow needs to remember previous turns.
- Feed an LLM node's context port across iterations.

**Ask the user when:**
- Whether memory should persist between runs.

**Example:** Context -> ctx_in; LLM context port <- ctx_out.

### Action (`action`)

Legacy single-action node: one simple action with an execution output. Recordings belong to Sequence / Web Sequence and vision-grounded actions to Handle.

- **Inputs:** `input`
- **Outputs:** `output`

**Fields:**
- `label` — what the action does
- `action_type` — the action kind the node performs
- `description` — what this action does (agent routing context)

**Modes:**
- `single action` — performs its one action when execution reaches it, then continues on output

**Use it when:**
- A chain needs one simple action that has no recording.

**Ask the user when:**
- Whether the step should be recorded instead (a Sequence replays exactly what the user showed).

**Example:** (legacy) Action 'press Enter'.

### MCP (`mcp`)

External MCP client (declined for builder creation).

- **Inputs:** `input`
- **Outputs:** `output`

**Fields:**
- `label` — what the MCP node is for
- `description` — what this node does, in full (the Builder fills it, the dialog edits it)

**Use it when:**
- External tools served by an MCP server.

**Ask the user when:**
- Ask the user to add and configure it manually.

**Example:** (user added)

### Container (`container`)

Nested subgraph container (declined for builder creation).

- **Inputs:** `input`
- **Outputs:** `output`

**Fields:**
- `label` — what the container groups
- `description` — what this subgraph does, in full (the Builder fills it, the dialog edits it)

**Use it when:**
- Grouping nodes into a reusable subgraph.

**Ask the user when:**
- Ask the user to add it manually.

**Example:** (user added)

## Connection rules

- Every node has an `input` port (multi-connection) and at least one output; data flows output -> input.
- Roles: sequences/web_sequences ACT, llm/code THINK, conditional and input(decision) CHECK, output SHOWS, context REMEMBERS.
- Conditional nodes expose `true` and `false` outputs; the unchosen branch is skipped.
- A Web Sequence with the `entity_exhausted` toggle on exposes that BRANCH output: execution follows it instead of `output` once the repeating element set is done. Off = the port does not exist and `output` always runs. Its page items (page_text/page_html/title/url) are DATA ports, also only present while toggled on.
- A desktop Sequence exposes the SAME branch ports when toggled on: `entity_exhausted` (the Insert-marked repeating set has nothing left to click) and `fallback` (a step could not be performed: no match, error, or its fallback sequence ran). Per run the node takes `fallback` > `entity_exhausted` > `output`; an untoggled or unwired port never exists and `output` always runs.
- Desktop Sequence steps carry a match strictness (`step_match`, set per step in Sequence Properties -> Steps…): exact = element identity or identical pixels only, high (default) = 0.85, medium 0.75, loose 0.65. The chosen confidence is the ONLY check that runs - a miss is a hard failure that routes `fallback`, never a looser lookalike click.
- The LLM node also takes `prompt` (text REPLACES its prompt template) and `context` (history/data) inputs; its `context` output feeds Context nodes and other LLMs.
- Orchestrator mode adds `tools` (deterministic chains) and `brains` (sub-brains) inputs plus `trace` and `route` outputs.
- Context nodes connect via `ctx_in` -> `ctx_out` (NOT input/output).
- Form Filler and Handle expose a secondary `data`/`ctx_out` channel for passing values without triggering the action.
- A node with several inputs runs only after ALL upstream branches feeding it complete.
- Never wire to a port that does not exist; the builder reads the canvas and only wires real ports.

## System chains (orchestrator mode)

- Shape: input -> LLM node with orchestrator_mode=true -> output.
- The orchestrator's `tools` port takes DETERMINISTIC chains (classify_chain: no orchestrator inside) — scraping chains, sequences, form fillers.
- The `brains` port takes SUB-BRAINS: chains that themselves contain an orchestrator. Nested brains receive a task list; leaf workers a single scoped directive.
- A sub-brain is built as its own chain file and imported with a chain_import node (ask the user for a name; classify_chain decides the port).
- chain_import files that contain an orchestrator are skipped with a wire-it-to-brains warning when placed on `tools`.
- Set the orchestrator's `orch_goal` from the user's request; the loop is observe -> pick -> run -> verify per step.

## When to ask vs when not

- No recording exists for a desktop/web step -> ask the user to record it (this is the primary teaching flow, not an error).
- A branch needs a criterion only the user knows.
- The goal does not name the node/tool that should be created.
- The import target chain name is ambiguous or missing -> ask.
- Destructive or irreversible actions (submit, send, delete) -> confirm before wiring them into a chain.
- Declined node types (mcp, container) -> ask the user to add manually.
- UNANSWERABLE otherwise: prefer asking once over guessing twice.

## Patterns

### Linear

```
[Sequence 1] -> [Sequence 2] -> [Output]
```

Step-by-step automations with no decisions.

### Branch

```
[Conditional] --true-->  [Happy path]
             --false--> [Recovery / fallback]
```

Use for decision points; always wire BOTH branches.

### Loop

```
[Conditional: while] --true--> [Work] --+
        ^--------------------------------+
        --false--> [Continue]
```

Set max iterations; the false branch is the exit.

### Scraping chain (tools port)

```
[Input site] + [Input query] + [Input pages] (agent_modifiable)
  -> [Web sequence: open search] -> [Code: parse results]
  -> [Output variable_name='rows']
```

Many agent_modifiable inputs: chat mode binds them per run (bind_input) instead of re-generating values.

### Brain and Hands (system chain)

```
[Input goal] -> [LLM orchestrator] -> [Output answer]
                   tools  ^             ^ brains
                          |             |
[scrape chain] [form chain]      [login sub-brain]
```

Nested brains get task lists; workers get one scoped directive.

### Memory loop

```
[Work] -> [Context] -> [LLM context port] -> ... -> [Context]
```

Carries what happened across turns of an agent flow.

## Models and providers

- Every model-using field (llm.model, input.decision_model, conditional.llm_model, code.gen_model, form_filler.model, the builder chat model) accepts three forms:
-   - a plain Ollama tag (llama3.2:1b) or a GGUF name for the local engine;
-   - `provider:model` for a configured BYOK provider (openai:gpt-4o-mini, anthropic:claude-3-5-sonnet, ollama:llama3.2:1b, lm-studio:...);
-   - blank = fall back to the chain's LLM node, then the app default / the AI-Settings fallback routing.
- Configure keys and fetch model lists in AI Settings (gear) -> Providers.

Model-using fields: `llm.model`, `input.decision_model`, `conditional.llm_model`, `code.gen_model`, `form_filler.model`.
