"""Arrow Native stepped build: HTML shell, prose chunks, engine routing.

Sweep tests run the REAL embedder: retrieval is the thing under test, so a
fake vector would test nothing.  Grounding is deterministic (numbers, names,
shared words) and needs no judge.
"""

import ast
import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from AI import arrow_native as an  # noqa: E402
from AI.llama_cpp_engine import LlamaCppEngine  # noqa: E402


@pytest.fixture(scope="module")
def real_models():
    """The shipped embedder, no stand-in: retrieval has to be real."""
    from AI import embedding_server
    path = embedding_server._resolve_embedding_model_path()
    assert os.path.exists(path), f"embedding model missing: {path}"
    assert embedding_server.embed_texts(["probe"]), \
        "embedding server gave no vectors"
    yield


BIG = "content line " * 30          # > _MIN_FIRST, real content
DECAF = "de-caf " * 40              # single big chunk
IMAGE = "images/photo-bob.jpg"


class StageEngine:
    """Engine stand-in that answers per ROLE, not per call index."""

    def __init__(self, chunks=(), plan="aa\nbb", skeleton="1. aa\n2. bb",
                 review="OK", closer="", css="", content="It is a real page.",
                 notes="explain the topic", digest="note"):
        self.chunks = list(chunks)
        self.plan = plan
        self.skeleton = skeleton
        self.review = review
        self.closer = closer
        self.css = css
        self.content = content
        self.notes = notes
        self.digest = digest
        self.prompts = []
        self.kwargs = []

    @staticmethod
    def _reply(text):
        return {"response": text, "done": True, "truncated": False}

    def _next_content(self):
        if isinstance(self.content, list):
            return self.content.pop(0) if self.content else ""
        return self.content

    def generate(self, prompt, **kwargs):
        self.prompts.append(prompt)
        self.kwargs.append(kwargs)
        if an.DIGEST in prompt or an.COMBINE in prompt:
            return self._reply(self.digest)
        if an.PLANNER in prompt or an.PLANNER_TOPICS in prompt:
            return self._reply(self.plan)
        if an.ARCHITECT in prompt:
            return self._reply(self.skeleton)
        if an.REVIEWER in prompt:
            return self._reply(self.review)
        if an.CSSWRITER in prompt:
            return self._reply(self.css)
        if an.DIRECTOR in prompt:
            return self._reply(self.notes)
        if an.CODE_DIRECTOR in prompt:
            return self._reply(self.notes)
        if an.CODE_LINE in prompt:
            return self._reply(self._next_content())
        if an.CONTENT in prompt:
            return self._reply(self._next_content())
        if an.CLOSER in prompt:
            return self._reply(self.closer)
        return self._reply(self.chunks.pop(0) if self.chunks else "")

    def writer_prompts(self):
        return [p for p in self.prompts
                if an.WRITER in p or an.CLOSER in p]

    def content_prompts(self):
        return [p for p in self.prompts if an.CONTENT in p]


# ---------------------------------------------------------------- kinds
def test_detect_kind_reads_the_artifact_the_task_asks_for():
    assert an.detect_kind("make me an html file with animations") == "html"
    assert an.detect_kind("write a python script that renames files") == "python"
    assert an.detect_kind("give me the css for a blue button") == "css"
    assert an.detect_kind("summarise this email") == "text"


def test_needs_build_only_for_requests_that_ask_for_something_built():
    assert not an.needs_build("make an html page", an.STEP_TOKENS)
    assert not an.needs_build("say hi", 4096)
    assert an.needs_build("make an html page about me", 4096)
    assert an.needs_build("write a python script that renames files", 4096)
    assert an.needs_build("write a report about " + "bees " * 60, 4096)
    assert not an.needs_build("", 4096)


def test_a_lead_in_phrase_still_asks_for_code():
    """The 2026-11-25 chain: verb in the SECOND clause, whole task one pass."""
    task = ("basing yourself on the requirements, create a complete piece "
            "of code that covers all the points mentioned by the prompt")
    assert an.detect_kind(task) == "python"
    assert an.needs_build(task, 4096)
    assert an.needs_build("first read the spec, then write a python script",
                          4096)


def test_a_critique_of_code_is_prose_not_a_script():
    """Reviewing code asks for a list of corrections, not for more code."""
    request = ("critique the code you got as context and respond with a "
               "list of corrections to be made on it")
    assert an.detect_kind(request) == "text"
    assert an._leads_with(an._PRODUCE_LEAD, request)
    material = "def add(a, b):\n    return a - b\n" * 12
    body = material + "\n\n" + request
    assert an._split("", [{"role": "user", "content": body}])[1] == request


def test_a_pass_answer_cut_by_the_cap_is_continued(monkeypatch):
    """Measured live 2026-11-25: a chain answer ended inside an open fence.

    The server reported ``truncated=False`` on that 256-token answer, so the
    completion token count is what has to drive the continuation.
    """
    eng = _native_engine()
    calls = []

    def raw(prompt, **kwargs):
        calls.append(prompt)
        if len(calls) == 1:
            return {"response": "def add(a, b):\n```", "done": True,
                    "truncated": False,
                    "usage": {"completion_tokens": 256}}
        return {"response": "return a + b\n```", "done": True,
                "truncated": False,
                "usage": {"completion_tokens": 9}}

    monkeypatch.setattr(eng, "_generate_raw", raw)
    out = an.ArrowNativeAgent(eng).generate("say hi", max_tokens=4096)
    assert out["mode"] == "pass"
    assert "return a + b" in out["response"]
    assert len(calls) == 2


def test_cut_prose_is_finished_by_the_guided_loop():
    """The pipeline asked for on 2026-11-25: chunk -> analyse -> list -> write.

    Plain continuation was worse than the cut answer (it repeated the last
    paragraph and spewed ``</s></s><<ENDINPUT>>``); the loop names what is
    missing and writes one item at a time instead.
    """
    raw = AgentEngine(plain="The office is in Lisbon and it", used=256,
                      todos=["state the opening hours", "DONE"],
                      items=["It opens at nine."])
    out = _agent(raw).generate("describe the office", max_tokens=4096)
    assert out["mode"] == "pass"
    assert "The office is in Lisbon and it" in out["response"]
    assert "It opens at nine." in out["response"]
    assert any(an.NEXT in p for p in raw.prompts)
    assert any(an.ITEM in p for p in raw.prompts)
    assert "state the opening hours" in [p for p in raw.prompts
                                         if an.ITEM in p][0]


def test_adjacency_flags_a_piece_that_opens_with_the_tail():
    """NCM's adjacency penalty (10,4,0.5) at the piece level."""
    text = "The office opens at nine and the staff use ceramics."
    assert an._adjacent("The office opens at nine.", text)
    assert not an._adjacent("Ceramics are fired on the first floor.", text)


def test_a_piece_reusing_old_words_is_refused():
    """NCM's allowance/deficit: a piece must bring words the answer lacks."""
    text = "The office is in Lisbon and it opens at nine."
    assert an._novel("Wooden floors run through every room.", text) == 1.0
    assert an._novel("The office is in Lisbon.", text) < an._NOVEL_RATIO


def test_the_loop_drops_a_piece_that_only_repeats():
    raw = AgentEngine(plain="The office is in Lisbon and it", used=256,
                      todos=["state the hours"],
                      items=["The office is in Lisbon and it"] * 4)
    out = _agent(raw).generate("describe the office", max_tokens=4096)
    assert out["response"] == "The office is in Lisbon and it"


def test_the_loop_stops_when_nothing_is_missing():
    raw = AgentEngine(plain="Bob is a person.", used=256, todos=["DONE"])
    out = _agent(raw).generate("say hi", max_tokens=4096)
    assert out["response"] == "Bob is a person."
    assert not any(an.ITEM in p for p in raw.prompts)


def test_template_tokens_never_reach_the_caller(monkeypatch):
    """The screenshot of 2026-11-25: ``</s></s><<ENDINPUT>>`` repeated."""
    raw = AgentEngine(plain="The office is in Lisbon.</s></s><<ENDINPUT>>")
    out = _agent(raw).generate("say hi")
    assert out["response"] == "The office is in Lisbon."
    assert "ENDINPUT" not in out["response"]


def test_a_finished_answer_is_not_continued(monkeypatch):
    eng = _native_engine()
    calls = []

    def raw(prompt, **kwargs):
        calls.append(prompt)
        return {"response": "Bob is a person.", "done": True,
                "truncated": False,
                "usage": {"completion_tokens": 256}}

    monkeypatch.setattr(eng, "_generate_raw", raw)
    out = an.ArrowNativeAgent(eng).generate("say hi", max_tokens=4096)
    assert out["response"] == "Bob is a person."
    assert len(calls) == 1


def test_a_form_field_is_never_a_build():
    """Measured live 2026-11-24: a form fill wrote a whole web page.

    The request was ``Value for 'Website URL':`` - it names a website, so the
    noun matched the html profile even though nothing asked for a file.
    """
    request = "Value for 'Website URL':"
    assert an.detect_kind(request) == "html"       # the trap this guards
    assert not an.needs_build(request, 1024)
    assert not an.needs_build("Value for 'Write a Python script':", 1024)


# ----------------------------------------------------------------- html
def test_html_page_is_a_valid_closed_document():
    engine = StageEngine(content="Autism is a neurological difference.")
    out = an.stepped_generate(engine, "make an html page about autism")
    assert out.startswith("<!DOCTYPE html>")
    assert out.endswith("</html>")
    assert "<title>" in out and "<style>" in out and "@keyframes" in out
    assert out.lower().count("<body") == 1
    assert an._html_open_tags(out) == []


def test_html_page_uses_the_models_section_words():
    engine = StageEngine(plan="senses\nroutine\nstrengths",
                         content="Sounds can feel too loud.")
    out = an.stepped_generate(engine, "make an html page about autism")
    assert out.count("Sounds can feel too loud.") >= 3
    assert "senses" in out and "routine" in out


def test_html_page_escapes_model_text():
    engine = StageEngine(content='<script>alert("x")</script> real words')
    out = an.stepped_generate(engine, "make an html page about me")
    assert "<script>alert" not in out
    assert "real words" in out


def test_html_page_includes_sane_model_css():
    engine = StageEngine(css=".card { border: 2px solid #f00; }")
    out = an.stepped_generate(engine, "make an html page about me")
    assert ".card { border: 2px solid #f00; }" in out
    assert out.index(".card { border") < out.index("</style>")


def test_html_page_drops_unbalanced_or_hiding_css():
    for bad in ("body { color: red;", "body { display: none; }",
                "<!DOCTYPE html><html><body>x</body></html>"):
        engine = StageEngine(css=bad)
        out = an.stepped_generate(engine, "make an html page about me")
        assert "display: none" not in out
        assert out.lower().count("<!doctype") == 1
        assert out.count("{") == an._BASE_CSS.count("{")


def test_content_loop_writes_one_line_per_call_and_carries_the_instruction():
    engine = StageEngine(content="Sensory overload feels like static.",
                         notes="say what overload feels like\nsay what helps")
    lines = an._content_lines(engine, "page", "senses", 192)
    assert len(lines) == an._LINES_PER_SECTION
    prompts = engine.content_prompts()
    assert len(prompts) == an._LINES_PER_SECTION
    # Step 1 follows the editor's first instruction, step 2 the second.
    assert "Instruction: say what overload feels like" in prompts[0]
    assert "Instruction: say what helps" in prompts[1]
    # Each step is primed with the lines already written (state in Python).
    assert "Sensory overload feels like static." in prompts[1]
    # No context-window pressure: every step is a small single-line call.
    assert all(k["max_tokens"] < an.STEP_TOKENS for k in engine.kwargs
               if k in engine.kwargs[-3:])


def test_next_line_drops_echoed_prompt_lines():
    engine = StageEngine(content="You are a writer.\n1. Real sentence here.")
    assert an._next_line(engine, "page", "senses", "", [], 80) == \
        "Real sentence here."


def test_html_page_title_comes_from_the_request():
    engine = StageEngine(content="x")
    out = an.stepped_generate(engine, "make me an html file about bees")
    assert "<title>Bees</title>" in out


def test_subject_strips_the_instruction_and_the_artifact_noun():
    assert an._subject("make me an html file about bees") == "bees"
    assert an._subject(
        "Make me an html file explaining that I am autistic, with animations."
    ) == "I am autistic"
    assert an._subject("create a page for my cat") == "my cat"


# ----------------------------------------------------------------- text
def test_each_stage_gets_its_own_role_prompt():
    engine = StageEngine([BIG])
    out = an.stepped_generate(engine, "write a short report about bees")
    assert "content line" in out
    assert an.PLANNER in engine.prompts[0]
    assert an.ARCHITECT in engine.prompts[1]
    assert an.WRITER in engine.prompts[2]


def test_writer_continues_the_text_it_already_wrote():
    engine = StageEngine([BIG, DECAF])
    an.stepped_generate(engine, "write a short report about bees")
    second = engine.writer_prompts()[1]
    assert "content line" in second
    assert "File so far:" in second


def test_verbatim_loop_stops_the_build():
    engine = StageEngine([BIG, BIG])
    out = an.stepped_generate(engine, "write a short report about bees")
    assert out.count("content line") == 30


def test_reviewer_not_ok_adds_one_more_continuation():
    engine = StageEngine([BIG], review="2")
    out = an.stepped_generate(engine, "write a short report about bees")
    assert "content line" in out


def test_planner_junk_falls_back_to_the_kind_shape():
    engine = StageEngine([BIG], plan='[{"```HTML", "x"]')
    an.stepped_generate(engine, "write a short report about bees")
    assert "introduction" in engine.prompts[1]


def test_build_is_empty_for_empty_task():
    assert an.stepped_generate(StageEngine(["x"]), "  ") == ""


def test_iter_sections_yields_pieces_in_order():
    engine = StageEngine([BIG, DECAF])
    pieces = list(an.iter_sections(engine, "write a short report about bees"))
    assert "content line" in pieces[0]
    assert "de-caf" in pieces[1]


def test_every_step_completion_is_a_raw_single_round_call():
    engine = StageEngine([BIG])
    an.stepped_generate(engine, "write a short report about bees")
    for kwargs in engine.kwargs:
        assert kwargs["native_build"] is False
        assert kwargs["max_rounds"] == 1


def test_clean_lines_drops_numbering_bullets_and_scaffold():
    assert an._clean_lines("- one\n2) two\n# three") == ["one", "two", "three"]
    assert an._clean_lines("Answer:\nRequest: x\nreal line") == ["real line"]


def test_balanced_and_fences_structural_checks():
    assert an._balanced("body { color: red; }")
    assert not an._balanced("body { color: red;")
    assert an._fences_closed("```js\nx\n```")
    assert not an._fences_closed("```js\nx\n")


def test_special_tokens_are_stripped_from_chunks():
    assert an._strip_specials("a<|im_sep|>b") == "ab"


def test_fence_and_label_drift_is_stripped():
    assert an._strip_drift("a{}\n```css\n``` Output:\nb{}") == "a{}\nb{}"


def test_degenerate_filler_is_detected():
    assert an._degenerate(".…" * 200)
    assert not an._degenerate("real sentence " * 20)


# ------------------------------------------------------------- document
def test_long_request_is_read_in_pieces_not_truncated():
    marks = ["ALPHA", "BRAVO", "CHARLIE", "DELTA", "ECHO"]
    task = "\n".join(f"{m} " + "x" * 990 for m in marks)
    engine = StageEngine(content="x")
    an._brief(engine, task, an.STEP_TOKENS)
    digest_prompts = [p for p in engine.prompts if an.DIGEST in p]
    assert len(digest_prompts) == len(marks)
    for mark in marks:
        assert any(mark in p for p in digest_prompts)


def test_notes_are_combined_when_they_do_not_fit():
    task = "\n".join("y" * 1000 for _ in range(5))
    engine = StageEngine(content="x", digest="z" * 700)
    brief = an._brief(engine, task, an.STEP_TOKENS)
    assert any(an.COMBINE in p for p in engine.prompts)
    assert len(brief) < 5 * 700


def test_short_request_skips_digestion():
    engine = StageEngine(content="x")
    text = "make an html page about bees"
    assert an._brief(engine, text) == text
    assert not [p for p in engine.prompts if an.DIGEST in p]


def test_build_digests_a_long_request_once():
    marks = ["ALPHA", "BRAVO", "CHARLIE"]
    task = ("make an html page about bees\n"
            + "\n".join(f"{m} " + "x" * 990 for m in marks))
    engine = StageEngine(content="Bees are insects.")
    out = an.stepped_generate(engine, task)
    assert out.startswith("<!DOCTYPE html>")
    assert len([p for p in engine.prompts if an.DIGEST in p]) == len(marks)


# ------------------------------------------------------------ general agent
class AgentEngine:
    """Scripted `_generate_raw`: probe / answer / compose / guided loop."""

    def __init__(self, answers=(), probes=(), composed="", plain="plain",
                 todos=(), items=(), used=0):
        self.answers = list(answers)
        self.probes = list(probes)
        self.composed = composed
        self.plain = plain
        self.todos = list(todos)
        self.items = list(items)
        self.used = used
        self.prompts = []

    def __call__(self, prompt, **kwargs):
        self.prompts.append(prompt)
        if an.PROBER in prompt:
            reply = self.probes.pop(0) if self.probes else ""
        elif an.NEXT in prompt:
            reply = self.todos.pop(0) if self.todos else ""
        elif an.ITEM in prompt:
            reply = self.items.pop(0) if self.items else ""
        elif "Facts:" in prompt:
            reply = self.composed
        elif "Example:" in prompt:
            reply = self.answers.pop(0) if self.answers else ""
        else:
            reply = self.plain
        return {"response": reply, "done": True, "truncated": False,
                "usage": {"completion_tokens": self.used}}


MATERIAL = ("# Office\nThe office is in Lisbon and opens at 9.\n\n"
            + "\n\n".join("Note %d\nfiller words about nothing." % i
                          for i in range(60)) + "\n\n")


def _agent(raw):
    return an.ArrowNativeAgent(_native_engine_with(raw))


def _native_engine_with(raw):
    eng = _native_engine()
    eng._generate_raw = raw
    return eng


def test_agent_passes_a_short_request_in_one_call():
    raw = AgentEngine(plain="hello there")
    result = _agent(raw).generate("say hi")
    assert result["response"] == "hello there"
    assert result["mode"] == "pass"
    assert len(raw.prompts) == 1


FORM_FILL = (
    "You fill ONE form field at a time from the user's source documents. "
    "Return ONLY the value to enter in the field - no explanation, no quotes, "
    "no field name.\n\n"
    "Field: Website URL\nTask: fill the box\nEvidence:\n"
    + "# Resume\nRodrigo Benitez - portfolio at rodrigoprobe.com.\n"
    + "\n".join("Project %d: local automation tooling." % i for i in range(30))
    + "\n\nValue for 'Website URL':")


def test_agent_answers_a_form_field_instead_of_building_a_page():
    raw = AgentEngine(plain="https://rodrigoprobe.com")
    result = _agent(raw).generate(FORM_FILL, max_tokens=1024)
    assert result["mode"] == "pass"
    assert not result["stepped"]
    assert "<" not in result["response"]
    assert result["response"] == "https://rodrigoprobe.com"


def test_a_form_value_stops_at_one_line():
    """Measured live: the value came back followed by the whole document."""
    raw = AgentEngine(plain="https://rodrigoprobe.com\n\n---\n\n## Summary\nmore")
    result = _agent(raw).generate(FORM_FILL, max_tokens=1024)
    assert result["response"] == "https://rodrigoprobe.com"
    assert an._pass_stops("Value for 'Website URL':")
    assert not an._pass_stops("say hi")


THREAD = "\n\n".join("Abdul: message %d about onboarding " % i + "x" * 200
                      for i in range(140))


def test_a_summary_of_long_material_is_written_in_pieces(monkeypatch):
    """The 2026-11-25 LLM node: 29k chars in, one 256-token call out."""
    eng = _native_engine()
    stage = StageEngine(plan="first point\nsecond point",
                        chunks=["The thread opens with onboarding. " * 10,
                                "It moves on to automation. " * 10,
                                "It closes with next steps. " * 10])
    monkeypatch.setattr(eng, "_generate_raw", stage.generate)
    prompt = THREAD + "\n\nmake a summary of the contents"
    assert an.wants_long_output(THREAD + "\n\n", "make a summary", 512)
    out = an.ArrowNativeAgent(eng).generate(prompt, max_tokens=512)
    assert out["mode"] == "build"
    # output is written over several calls, not one truncated pass
    text = out["response"]
    assert "opens with onboarding" in text
    assert "moves on to automation" in text
    assert len(text.splitlines()) >= 2
    # the whole thread was read in pieces, and no single call got all of it
    assert len([p for p in stage.prompts if an.DIGEST in p]) >= 10
    assert max(len(p) for p in stage.prompts) <= an._PROMPT_CHARS
    assert any(an.PLANNER in p or an.PLANNER_TOPICS in p
               for p in stage.prompts)


def test_a_form_field_is_still_one_pass(monkeypatch):
    """Long evidence must not turn a field into a build (the 11-24 failure)."""
    assert not an.wants_long_output(THREAD + "\n\n", "Value for 'Website URL':", 512)
    raw = AgentEngine(plain="https://rodrigoprobe.com")
    result = _agent(raw).generate(THREAD + "\n\nValue for 'Website URL':",
                                  max_tokens=1024)
    assert result["mode"] == "pass"
    assert not result["stepped"]


def test_material_too_long_for_the_window_is_digested(monkeypatch):
    """Measured live 2026-11-25: 29120 chars -> 400 -> the node got 0 chars."""
    eng = _native_engine()
    seen = []

    def raw(prompt, **kwargs):
        seen.append(prompt)
        if an.DIGEST in prompt or an.COMBINE in prompt:
            return {"response": "thread about onboarding automation",
                    "done": True, "truncated": False}
        return {"response": "https://rodrigoprobe.com",
                "done": True, "truncated": False}

    monkeypatch.setattr(eng, "_generate_raw", raw)
    prompt = THREAD + "\n\nValue for 'Website URL':"
    assert len(prompt) > an._PROMPT_CHARS
    out = an.ArrowNativeAgent(eng).generate(prompt, max_tokens=512)
    assert out["mode"] == "pass"
    assert max(len(p) for p in seen) <= an._PROMPT_CHARS
    assert out["response"] == "https://rodrigoprobe.com"


def test_agent_sweeps_a_question_over_material(real_models):
    an._BLOCK_VECTORS.clear()
    raw = AgentEngine(answers=["The office is in Lisbon."])
    result = _agent(raw).generate(MATERIAL + "Where is the office?")
    assert result["mode"] == "sweep"
    assert result["response"] == "The office is in Lisbon."
    asserts = [p for p in raw.prompts if "Example:" in p]
    assert asserts and all(len(p) < 3200 for p in asserts)


def test_agent_rejects_an_invented_number(real_models):
    an._BLOCK_VECTORS.clear()
    raw = AgentEngine(answers=["Ana has 12 years of experience."])
    material = MATERIAL + "\n\n### Staff\nAna has 7 years of experience.\n\n"
    out = _agent(raw).generate(material + "How many years does Ana have?")
    assert "12" not in out["response"]
    assert "Ana has 7 years of experience" in out["response"]


def test_an_unsupported_answer_is_refused_without_a_judge(real_models):
    """Deterministic grounding: the name Amsterdam is not in the source."""
    an._BLOCK_VECTORS.clear()
    raw = AgentEngine(answers=["The office is in Amsterdam."])
    out = _agent(raw).generate(MATERIAL + "Where is the office?")
    assert "Amsterdam" not in out["response"]
    assert out["response"].startswith("The office is in Lisbon")


def test_grounding_reads_numbers_names_and_shared_words():
    evidence = "### Staff\nAna has 7 years of experience in Lisbon."
    assert an._supported("Ana has 7 years of experience.", evidence)
    assert not an._supported("Ana has 12 years of experience.", evidence)
    assert not an._supported("Ana works in Amsterdam.", evidence)
    assert not an._supported("The kitchen closes at noon.", evidence)


def test_agent_answers_from_the_fact_block_not_the_distractor(real_models):
    """Word overlap alone would answer from the block that repeats the word."""
    an._BLOCK_VECTORS.clear()
    distractor = "### Office trivia\nThe word office appears 20 times in this memo."
    material = MATERIAL.replace("# Office", distractor + "\n\n# Office", 1)
    raw = AgentEngine(answers=["The office is in Lisbon."])
    out = _agent(raw).generate(material + "Where is the office?")
    assert "Lisbon" in out["response"]
    assert "20 times" not in out["response"]


def test_retrieval_fails_loudly_without_the_embedding_model(monkeypatch):
    """Fault injection, no fake model: a dead embedder is a raised error."""
    monkeypatch.setattr(an, "_embed", lambda texts: [])
    raw = AgentEngine(answers=["The office is in Lisbon."])
    with pytest.raises(an.EmbeddingUnavailable):
        an.ArrowNativeAgent(_native_engine_with(raw)).generate(
            MATERIAL + "Where is the office?")


def test_agent_builds_an_artifact_request(monkeypatch):
    eng = _native_engine()
    stage = StageEngine(content="Bees are insects.")
    monkeypatch.setattr(eng, "_generate_raw", stage.generate)
    result = an.ArrowNativeAgent(eng).chat(
        [{"role": "user", "content": "make an html page about bees"}],
        max_tokens=4096)
    assert result["mode"] == "build"
    assert result["response"].startswith("<!DOCTYPE html>")


def test_a_build_keeps_the_material_the_caller_shipped(monkeypatch):
    """The builder used to receive the request alone and drop the evidence."""
    eng = _native_engine()
    seen = []

    def build_stream(task, **kwargs):
        seen.append(task)
        yield "<!DOCTYPE html>"

    monkeypatch.setattr(eng, "native_build_stream", build_stream)
    prompt = ("Resume: Rodrigo builds automation tools in Lisbon.\n"
              + "line of evidence\n" * 60
              + "\nmake an html page about this")
    list(an.ArrowNativeAgent(eng).chat_stream(
        [{"role": "user", "content": prompt}], max_tokens=4096))
    assert seen and "Rodrigo builds automation tools" in seen[0]
    assert seen[0].rstrip().endswith("make an html page about this")


def test_agent_stream_sweeps_one_answer(monkeypatch, real_models):
    an._BLOCK_VECTORS.clear()
    eng = _native_engine()
    raw = AgentEngine(answers=["The office is in Lisbon."],
                      composed="The office is in Lisbon.")
    monkeypatch.setattr(eng, "_generate_raw", raw)
    pieces = list(an.ArrowNativeAgent(eng).chat_stream(
        [{"role": "user", "content": MATERIAL + "Where is the office?"}]))
    assert len(pieces) == 1
    assert "Lisbon" in pieces[0]


# --------------------------------------------------------------- python
def test_python_build_is_a_parsable_script():
    engine = StageEngine(plan="add numbers\ntotal",
                         notes="start the total\nadd one\nshow it",
                         content=["total = 0", "total += 1", "print(total)"])
    out = an.stepped_generate(engine,
                              "write a python script that adds numbers")
    ast.parse(out)
    assert out.startswith('"""')
    assert "def add_numbers():" in out
    assert "    total += 1" in out
    assert out.rstrip().endswith("total()")


def test_python_line_that_will_not_parse_is_resampled():
    engine = StageEngine(plan="loop three times\nshow values",
                         notes="repeat a print",
                         content=["for i in range(3)", "print(i)"])
    out = an.stepped_generate(engine, "write a python script that loops")
    ast.parse(out)
    assert "for i in range(3)\n" not in out
    assert "print(i)" in out


def test_python_build_skips_planner_setup_steps():
    """Measured live 2026-11-25: `def import_json()` and its call in main."""
    engine = StageEngine(plan="import json\nfrom datetime import date\nread the tasks",
                         notes="return []", content=["return []"])
    out = an.stepped_generate(engine, "write a python script that reads tasks")
    ast.parse(out)
    assert "def import_json" not in out
    assert "import_json()" not in out
    assert "def read_the_tasks():" in out


def test_python_function_with_no_usable_lines_gets_pass():
    engine = StageEngine(plan="do nothing\nnothing else", notes="",
                         content=[""])
    out = an.stepped_generate(engine, "write a python script that idles")
    ast.parse(out)
    assert "    pass" in out


# --------------------------------------------------------------- engine
def _native_engine():
    eng = LlamaCppEngine({"server_exe": "fake-llama-server", "model_path": "m"})
    eng.is_running = True
    return eng


def test_engine_chat_builds_a_long_native_request(monkeypatch):
    eng = _native_engine()
    fake = StageEngine(content="Bob is a person.")
    seen = []

    def raw(prompt, **kwargs):
        seen.append(kwargs)
        return fake.generate(prompt, **kwargs)

    monkeypatch.setattr(eng, "_generate_raw", raw)
    result = eng.chat([{"role": "user",
                        "content": "make an html page about bob"}],
                      max_tokens=4096)
    assert result["response"].startswith("<!DOCTYPE html>")
    assert result["response"].endswith("</html>")
    assert "Bob is a person." in result["response"]
    assert result["stepped"] is True
    assert all(kw.get("native_build") is False for kw in seen)


def test_engine_chat_keeps_short_native_requests_single_pass(monkeypatch):
    eng = _native_engine()
    calls = []

    def raw(prompt, **kwargs):
        calls.append(prompt)
        return {"response": "hi there", "done": True, "truncated": False}

    monkeypatch.setattr(eng, "_generate_raw", raw)
    result = eng.chat([{"role": "user", "content": "say hi"}], max_tokens=4096)
    assert result["response"] == "hi there"
    assert len(calls) == 1


def test_engine_chat_stream_builds_and_yields_pieces(monkeypatch):
    eng = _native_engine()
    fake = StageEngine(content="Bob is a person.")

    def raw(prompt, **kwargs):
        return fake.generate(prompt, **kwargs)

    monkeypatch.setattr(eng, "_generate_raw", raw)
    pieces = list(eng.chat_stream(
        [{"role": "user", "content": "make an html page about bob"}],
        max_tokens=4096))
    text = "".join(pieces)
    assert text.startswith("<!DOCTYPE html>")
    assert text.rstrip().endswith("</html>")
    assert "Bob is a person." in text


def test_engine_native_build_false_disables_the_build(monkeypatch):
    eng = _native_engine()
    calls = []

    def raw(prompt, **kwargs):
        calls.append(prompt)
        return {"response": "one pass", "done": True, "truncated": False}

    monkeypatch.setattr(eng, "_generate_raw", raw)
    result = eng.generate("make an html page about me", max_tokens=4096,
                          native_build=False)
    assert result["response"] == "one pass"
    assert len(calls) == 1
