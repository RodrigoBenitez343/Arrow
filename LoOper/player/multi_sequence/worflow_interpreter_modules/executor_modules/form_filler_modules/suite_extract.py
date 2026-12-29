"""One value for one field: prompt, sentinels, yes/no."""

import json

from ._test_support import (
    _Harness,
    _node,
    _wire,
)


def test_extract_returns_first_line_and_skips():
    h = _Harness()
    cfg = h._ff_cfg({})
    h._ff_llm_call = lambda p, s, c, f: "  John Doe  \ntrailing note"
    assert h._ff_extract("Name", "ev", cfg, None) == "John Doe"
    h._ff_llm_call = lambda p, s, c, f: "SKIP."
    assert h._ff_extract("Name", "ev", cfg, None) == ""
    h._ff_llm_call = lambda p, s, c, f: " thinkingplan<｜end▁of▁thinking｜>\nJane"
    assert h._ff_extract("Name", "ev", cfg, None) == "Jane"


def test_empty_reply_retry_shrinks_the_evidence():
    """A prompt that overflows the engine context (observed: n_ctx 512 vs a
    754-token prompt) must be retried with a SHORTER prompt."""
    h = _Harness()
    cfg = h._ff_cfg({"instruction": "fill", "max_tokens": 256,
                     "answer_no": False})
    calls = []

    def _llm(prompt, system, c, f):
        calls.append(len(prompt))
        return "" if len(calls) == 1 else "A value."

    h._ff_llm_call = _llm
    assert h._ff_extract("Field", "E" * 4000, cfg, None) == "A value."
    assert len(calls) == 2
    assert calls[1] < calls[0]        # the retry prompt is SHORTER


def test_llamacpp_call_carries_the_context_size(monkeypatch):
    h = _Harness()
    seen = {}
    h._resolve_api_url = lambda: "http://x"
    monkeypatch.setattr(
        _Harness, "_call_llamacpp_api",
        lambda self, **kw: seen.update(kw) or "ok",
        raising=False,
    )
    cfg = h._ff_cfg({"instruction": "fill", "context_size": 4096})
    assert h._ff_llm_call("p", "s", cfg, None) == "ok"
    assert seen["context_size"] == 4096


def test_switch_and_combo_answer_kinds_are_told_to_the_model():
    """A non-native control has no free-text target, so the model is told what
    the control IS - a toggle answers YES/NO, a dropdown answers one of its
    options - otherwise it answers like a text field and the write bounces."""
    h = _Harness()
    cfg = h._ff_cfg({"instruction": "fill"})
    seen = {}
    h._ff_llm_call = lambda p, s, c, f: seen.update(system=s) or "Yes"
    assert h._ff_extract("I agree to the terms", "ev", cfg, None,
                         kind="switch") == "Yes"
    assert "ON/OFF toggle" in seen["system"]
    h._ff_llm_call = lambda p, s, c, f: seen.update(system=s) or "Springfield"
    got = h._ff_extract("City", "ev", cfg, None, kind="combo",
                        options=["Springfield", "Bristol"])
    assert got == "Springfield"
    assert "search/autocomplete dropdown" in seen["system"]


def test_extract_no_sentinel_is_a_value_not_a_skip():
    """A negation IS an answer, returned as the model wrote it: normalising it
    through a synonym list is a language, not a rule."""
    h = _Harness()
    cfg = h._ff_cfg({"instruction": "fill"})
    h._ff_llm_call = lambda *a, **k: "No"
    assert h._ff_extract("Have you worked?", "ev", cfg, None) == "No"
    h._ff_llm_call = lambda *a, **k: "No."
    assert h._ff_extract("Have you worked?", "ev", cfg, None) == "No."
    # SKIP stays a skip
    h._ff_llm_call = lambda *a, **k: "SKIP"
    assert h._ff_extract("Have you worked?", "ev", cfg, None) == ""


def test_extract_prompt_never_offers_a_skip_escape():
    """The model ANSWERS; leaving a field alone is the harness's decision.  The
    prompt therefore demands a value and names the ONE sentinel ('SKIP') only to
    forbid it - a stray one is still never written into the field."""
    h = _Harness()
    cfg = h._ff_cfg({"instruction": "fill"})
    seen = {}
    h._ff_llm_call = lambda p, s, c, f: seen.update(prompt=p, system=s) or "V"
    assert h._ff_extract("First name", "ev", cfg, None) == "V"
    assert "never reply with the sentinel word SKIP" in seen["system"]
    assert "Value for 'First name':" in seen["prompt"]


def test_extract_includes_choice_options_in_prompt():
    h = _Harness()
    cfg = h._ff_cfg({})
    seen = {}

    def _llm(prompt, system, c, f):
        seen["prompt"] = prompt
        seen["system"] = system
        return "Yes"

    h._ff_llm_call = _llm
    got = h._ff_extract("Sponsorship?", "ev", cfg, None, options=["Yes", "No"])
    assert got == "Yes"
    assert "Yes | No" in seen["prompt"]
    assert "EXACTLY ONE" in seen["system"]


def test_missing_evidence_never_reaches_the_model():
    """With NO evidence the model is not asked at all: it used to be, and it
    answered from nothing - live, an empty evidence block turned 'Are you
    legally authorised to work in Argentina' into 'No'.  The harness writes the
    last-resort N/A instead (or leaves the field alone with that policy off)."""
    h = _Harness()
    _wire(h, fields=[{"id": "q1", "label": "Have you worked before?",
                      "kind": "text"}], evidence="", llm_value="No",
          reads=["N/A"])
    h._execute_form_filling_node(_node(), None)
    summary = json.loads(h.get_variable("node_ff1_output"))
    assert h.llm_calls == [], "nothing retrieved, so nothing is generated"
    assert summary["answered_na"] == 1
    assert h.writes == [("q1", "N/A")]


def test_answer_no_disabled_answers_na_not_no():
    """answer_no OFF means "never answer No for me": the field is then answered
    the last-resort N/A - and with the N/A policy off too it is left alone."""
    h = _Harness()
    _wire(h, fields=[{"id": "q1", "label": "Have you worked before?",
                      "kind": "text"}], evidence="")
    h._execute_form_filling_node(_node(answer_no=False), None)
    assert h.writes == [("q1", "N/A")]
    assert json.loads(h.get_variable("node_ff1_output"))["answered_na"] == 1

    h2 = _Harness()
    _wire(h2, fields=[{"id": "q1", "label": "Have you worked before?",
                       "kind": "text"}], evidence="")
    h2._execute_form_filling_node(_node(answer_no=False, answer_na=False), None)
    assert h2.writes == []
    assert json.loads(h2.get_variable("node_ff1_output"))["skipped"] == 1


def test_model_skip_with_evidence_falls_to_the_na_policy():
    """A stray skip on a field WITH evidence is not a value: the last-resort N/A
    applies.  The harness no longer classifies the question to write 'No'."""
    h = _Harness()
    _wire(h, fields=[{"id": "q1", "label": "Are you authorized to work?",
                      "kind": "text"}], evidence="some evidence",
          llm_value="SKIP", reads=["N/A"])
    h._execute_form_filling_node(_node(), None)
    assert h.writes == [("q1", "N/A")]


def test_extract_prompt_carries_the_required_format():
    h = _Harness()
    cfg = h._ff_cfg({"instruction": "fill"})
    seen = {}
    h._ff_llm_call = lambda p, s, c, f: seen.update(prompt=p) or "2024-01-15"
    got = h._ff_extract("Start date", "ev", cfg, None,
                        format_hint=h._ff_format_spec({"type": "date"}))
    assert got == "2024-01-15"
    assert "Required format:" in seen["prompt"]
    assert "YYYY-MM-DD" in seen["prompt"]


def test_extract_keeps_whole_answer_for_multiline_field():
    h = _Harness()
    cfg = h._ff_cfg({"instruction": "fill"})
    h._ff_llm_call = lambda *a, **k: "First line of the answer.\nSecond line of the answer."
    assert h._ff_extract("Summary", "ev", cfg, None, multiline=True) == \
        "First line of the answer.\nSecond line of the answer."
    # A single-line field still keeps only its first line.
    assert h._ff_extract("Summary", "ev", cfg, None) == "First line of the answer."


def test_extract_escalates_budget_on_empty_reply():
    h = _Harness()
    cfg = h._ff_cfg({"instruction": "fill", "max_tokens": 256, "answer_no": False})
    seen = []

    def _llm(prompt, system, c, f):
        seen.append(c["max_tokens"])
        return "" if len(seen) == 1 else "A grounded value."

    h._ff_llm_call = _llm
    assert h._ff_extract("Field", "ev", cfg, None) == "A grounded value."
    assert seen == [256, 512]      # retried once with double the budget


def test_extract_keeps_the_models_own_negation_spelling():
    """A sentence that merely STARTS with 'No' is a real answer, and a bare
    negation is returned as the model wrote it - the normalisation was a
    synonym list."""
    h = _Harness()
    cfg = h._ff_cfg({"instruction": "fill"})
    h._ff_llm_call = lambda *a, **k: "No prior experience in this area."
    assert h._ff_extract("Experience", "ev", cfg, None) == \
        "No prior experience in this area."
    h._ff_llm_call = lambda *a, **k: "NO"
    assert h._ff_extract("Experience", "ev", cfg, None) == "NO"


def test_extract_discards_an_invented_identifier():
    """An identifier the source does not contain was INVENTED, never
    retrieved - it must not be written (observed: '.../in/yourname' in a URL
    the page accepted, so the repair pass runs too late to help)."""
    h = _Harness()
    cfg = h._ff_cfg({"instruction": "fill"})
    ev = "contact: linkedin.com/in/alex-doe-1234567890"
    h._ff_llm_call = lambda *a, **k: "https://www.linkedin.com/in/yourname"
    assert h._ff_extract("LinkedIn Profile URL", ev, cfg, None) == ""
    # ...while the real one passes, however the model spells it.
    h._ff_llm_call = (
        lambda *a, **k: "https://www.linkedin.com/in/alex-doe-1234567890/"
    )
    assert h._ff_extract("LinkedIn Profile URL", ev, cfg, None) == \
        "https://www.linkedin.com/in/alex-doe-1234567890/"


def test_a_borrowed_but_grounded_value_is_left_to_the_semantic_verdict():
    """A value of the wrong KIND that the source really contains is no longer
    caught by a label keyword list (postal / zip / email) - that rule was
    English-only, so it passed a wrong-kind answer in one language and killed a
    correct one in another.  The page's own native validity (type / pattern)
    catches the machine-checkable half and the semantic verdict the rest."""
    h = _Harness()
    cfg = h._ff_cfg({"instruction": "fill"})
    ev = "Sincerely, Alex · [+1 555 0100](tel:+15550100)"
    h._ff_llm_call = lambda *a, **k: "+1 555 0100"
    assert h._ff_extract("Postal", ev, cfg, None) == "+1 555 0100"


def test_extract_fits_the_field_character_limit():
    """A value longer than the page's own maxlength can NEVER be accepted, so
    the harness fits it instead of letting the page reject it on both attempts
    (observed: a 150-character field answered with 166 characters, twice, and
    the field ended 'failed')."""
    h = _Harness()
    cfg = h._ff_cfg({"instruction": "fill"})
    h._ff_llm_call = lambda *a, **k: "I build local AI tools that ship fast."
    assert h._ff_extract("What makes you unique", "ev", cfg, None,
                         multiline=True, max_chars=20) == "I build local AI"
    # No limit -> the answer is untouched.
    assert h._ff_extract("What makes you unique", "ev", cfg, None,
                         multiline=True) == \
        "I build local AI tools that ship fast."


def test_multiline_flag_comes_from_textarea_tag():
    h = _Harness()
    _wire(h, fields=[{"id": "t0", "label": "Summary", "tag": "textarea"}],
          llm_value="Line one.\nLine two.", reads=["Line one.\nLine two."])
    h._execute_form_filling_node(_node(), None)
    assert h.writes == [("t0", "Line one.\nLine two.")]


def test_on_list_choice_answer_is_returned_unchanged():
    """The rail must cost nothing when the model already answered with an
    option the page has: an exact answer (or its short label) is used as-is,
    with no second generation."""
    h = _Harness()
    cfg = h._ff_cfg({"instruction": "fill"})
    calls = []
    h._ff_llm_call = lambda *a, **k: calls.append(1) or "B2"
    opts = ["A1 (Beginner): Basic everyday expressions.",
            "B2 (Upper-Intermediate): Most goals, complex text."]
    assert h._ff_extract("Level", "ev", cfg, None, options=opts) == opts[1]
    assert len(calls) == 1


def test_off_list_choice_answer_is_mapped_onto_an_option():
    """An off-list answer is re-asked ONCE against the option list and the
    exact option LABEL is returned - the page has no control for anything
    else, so the field could never be selected (observed: LinkedIn's
    multiple-choice answered 'Full professional proficiency' against a CEFR
    list A1..C2, every write bounced and the wizard re-filled the whole 8-field
    form 11 identical times)."""
    h = _Harness()
    cfg = h._ff_cfg({"instruction": "fill"})
    opts = ["A1 (Beginner): Basic everyday expressions.",
            "B2 (Upper-Intermediate): Most goals, complex text.",
            "C2 (Proficiency): Near-native mastery."]
    prompts = []

    def _llm(prompt, system, c, f):
        prompts.append(prompt)
        return "Full professional proficiency" if len(prompts) == 1 else opts[2]

    h._ff_llm_call = _llm
    got = h._ff_extract("English proficiency", "ev", cfg, None, options=opts)
    assert got == opts[2]
    assert len(prompts) == 2                       # exactly one re-ask
    assert "NOT one of the allowed options" in prompts[1]
    assert opts[1] in prompts[1]                   # the list is pinned in it
    assert h._ff_last_raw == "Full professional proficiency"


def test_unmappable_choice_answer_is_never_written():
    """When nothing on the list fits, the field is left to the harness: a
    selection the page does not offer must never be written as its value."""
    h = _Harness()
    cfg = h._ff_cfg({"instruction": "fill", "answer_no": False})
    h._ff_llm_call = lambda *a, **k: "PURPLE"
    assert h._ff_extract("Favourite colour", "ev", cfg, None,
                         options=["Red", "Green", "Blue"]) == ""


def test_laya_picks_the_option_the_prose_answer_means(monkeypatch):
    """A choice answered in PROSE (the small model's usual shape) is resolved by
    Laya's SEMANTIC pick - the option the answer MEANS - not by the string
    rail's loose containment, which pinned a keyword soup to whichever option
    shared a word (observed: the AWS/DataOps answer mapped to the MOST SENIOR
    option, which the source does not support).  Laya answers in ONE pass, so
    no pinned re-ask is spent."""
    import AI.laya_hooks as hooks
    h = _Harness()
    cfg = h._ff_cfg({"instruction": "fill"})
    opts = [
        "I have hands-on production experience with AWS (EC2, Lambda, IAM, "
        "SQS, RDS, Kinesis, Glue, EKS) and tools such as Terraform, GitHub, "
        "Docker, and dbt.",
        "I have strong AWS experience and have worked with some of these "
        "tools, but I have limited exposure to the full AWS/DataOps stack.",
        "I have limited AWS experience and little or no hands-on experience "
        "with Terraform, Docker, dbt, or modern DataOps tooling.",
    ]
    monkeypatch.setattr(hooks, "choose_option", lambda q, a, o: (1, True))
    calls = []
    h._ff_llm_call = lambda *a, **k: calls.append(1) or (
        "AWS (EC2, Lambda, IAM, SQS, RDS, Kinesis, Glue, EKS) with hands-on "
        "production experience using Terraform, Docker and dbt.")
    got = h._ff_extract(
        "Which option best describes your experience with AWS and DataOps "
        "tooling?", "ev", cfg, None, options=opts)
    assert got == opts[1]
    assert len(calls) == 1                 # Laya answered: no pinned re-ask


def test_a_refused_laya_pick_is_not_second_guessed(monkeypatch):
    """When Laya ANSWERS but no option wins clearly, the rail must NOT spend a
    second generation on a blind pick - observed live: a cloud-experience
    question the evidence answered 'no' was filled with the MOST SENIOR option.
    The field is left to the harness, which asks the user."""
    import AI.laya_hooks as hooks
    h = _Harness()
    cfg = h._ff_cfg({"instruction": "fill"})
    opts = ["Solo usé lo básico.",
            "Implementé y desplegué soluciones completas.",
            "No tengo experiencia con la nube."]
    monkeypatch.setattr(hooks, "choose_option", lambda q, a, o: (None, True))
    calls = []
    h._ff_llm_call = lambda *a, **k: calls.append(1) or "He usado AWS Transcribe."
    assert h._ff_extract("Cloud experience", "ev", cfg, None,
                         options=opts) == ""
    assert len(calls) == 1                  # no pinned re-ask was spent


def test_the_source_truth_picks_the_option_when_the_answer_cannot(monkeypatch):
    """The model's answer can be a LOSSY paraphrase ('Buenos Aires') while the
    SOURCE the node was configured with holds the COMPLETE location.  When the
    model-answer rail refuses, every option is scored against the SOURCE and the
    most accurate wins - the city over the sibling province.  Live: the
    'Location (city)*' combo never landed (the model-answer rail refused on
    every pass) and the exact-only combo rule then refilled it forever."""
    import AI.laya_hooks as hooks
    h = _Harness()
    cfg = h._ff_cfg({"instruction": "fill"})
    opts = ["Buenos Aires Province, Argentina",
            "Ciudad Autónoma de Buenos Aires, Argentina"]
    monkeypatch.setattr(hooks, "choose_option", lambda q, a, o: (None, True))
    seen = {}
    monkeypatch.setattr(
        hooks, "choose_option_by_source",
        lambda q, s, o: seen.update(source=s) or (1, True))
    h._ff_llm_call = lambda *a, **k: "Buenos Aires"
    # No option appears verbatim here (that case is the literal rail's, tested
    # below), so the answer has to be placed by the SOURCE phrasing.
    evidence = ("Address: the city of Buenos Aires, Argentina (CABA). "
                "Earlier address: Buenos Aires Province.")
    got = h._ff_extract("Location (city)*", evidence, cfg, None,
                        options=opts, kind="combo")
    assert got == "Ciudad Autónoma de Buenos Aires, Argentina"
    # The scorer was handed the SOURCE's own phrasing, not the model's answer.
    assert "CABA" in seen["source"]


def test_an_option_the_material_holds_verbatim_is_the_answer(monkeypatch):
    """A select whose options are literal VALUES needs no semantics.

    Live: LinkedIn's email picker lists the address itself; the pack held
    'benitezrodrigo169@gmail.com'; the encoder scored the bare address below
    its threshold against 'Email address*' and the field was handed to the
    USER on every run.  The page's own text is the strongest possible
    evidence, so it answers first.
    """
    import AI.laya_hooks as hooks
    h = _Harness()
    cfg = h._ff_cfg({"instruction": "fill"})
    monkeypatch.setattr(
        hooks, "decide_choice",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("must not score")))
    h._ff_llm_call = lambda *a, **k: "benitezrodrigo169@gmail.com"
    evidence = ("[Retrieved knowledge - CRAG verdict: correct]\n"
                "- [header] benitezrodrigo169@gmail.com\n"
                "- [Core Competencies] Applied AI/ML")
    got = h._ff_extract("Email address*", evidence, cfg, None,
                        options=["benitezrodrigo169@gmail.com"], kind="select")
    assert got == "benitezrodrigo169@gmail.com"
    # A yes/no pair is never decided this way: too short to be a value.
    from . import extract as _ex
    assert _ex._ff_option_literal("- [x] Yes, remote work is available",
                                  ["Yes", "No"]) == ""


def test_a_down_engine_falls_through_the_decision_rail_not_crashes(monkeypatch):
    """decide_choice REQUIRES the engine: it retries and then raises
    LayaUnavailable.  Every other laya site in this node degrades instead of
    aborting the pass, and the rail order documents the off-engine fallback -
    so a fault there falls through to the verbatim/string rails instead of
    killing the whole form pass on one field."""
    import AI.laya_hooks as hooks
    from AI.laya_hooks import LayaUnavailable
    h = _Harness()
    cfg = h._ff_cfg({"instruction": "fill"})
    h._ff_last_action = "correct"   # a CRAG verdict licenses the decision rail
    monkeypatch.setattr(hooks, "option_scores", lambda *a, **k: [])
    reached = []
    def _boom(*a, **k):
        reached.append(1)
        raise LayaUnavailable("engine down")
    monkeypatch.setattr(hooks, "decide_choice", _boom)
    h._ff_llm_call = lambda *a, **k: "Spain"
    got = h._ff_extract("Country", "ev", cfg, None,
                        options=["Ireland", "Spain"], kind="select")
    assert reached, "the decision rail was reached (verdict + evidence)"
    assert got == "Spain"           # the off-engine rails still decided


def test_the_verbatim_backstop_covers_a_select_the_engine_cannot_score(monkeypatch):
    """Rail 0's live case - a bare address the encoder scores below its
    threshold - must still resolve when the engine pass makes NO pick (down,
    killed, or every score None) and the model's own reply is off-list: the
    material holds the option character-for-character, and that is the
    strongest possible evidence."""
    import AI.laya_hooks as hooks
    h = _Harness()
    cfg = h._ff_cfg({"instruction": "fill"})
    email = "benitezrodrigo169@gmail.com"
    monkeypatch.setattr(hooks, "option_scores",
                        lambda *a, **k: [(email, None)])   # engine down
    h._ff_llm_call = lambda *a, **k: "the address is on the CV"
    evidence = ("- [header] contact: " + email + "\n- [summary] Applied AI/ML")
    got = h._ff_extract("Email address*", evidence, cfg, None,
                        options=[email], kind="select")
    assert got == email


def test_the_band_backstop_reads_the_material_number_not_the_pack_header(monkeypatch):
    """The CRAG pack's header carries its own score ('top score 0.82').  The
    band backstop must read the MATERIAL's number - 'about 3 years' is 3, which
    the '2-5 years' interval holds - not the header's 0.82, which the
    'Less than 1 year' interval holds.  Live Dec 21: the header's score won, and
    a banded select resolved to the WRONG interval ('Less than 1 year' written
    for 'about 3 years').  A choice needs the closer mapping, not a verbatim
    match - and the closer mapping is only as good as the number it reads."""
    import AI.laya_hooks as hooks
    h = _Harness()
    cfg = h._ff_cfg({"instruction": "fill"})
    monkeypatch.setattr(hooks, "option_scores", lambda *a, **k: [])  # no pick
    h._ff_llm_call = lambda *a, **k: "the duration is on the intake form"
    evidence = ("[Retrieved knowledge - CRAG verdict: correct (top score 0.82). "
                "Each line is a VERBATIM source segment.]\n"
                "- [History] Duration of symptoms: about 3 years")
    got = h._ff_extract("Duration of symptoms", evidence, cfg, None,
                        options=["Less than 1 year", "1-2 years", "2-5 years",
                                 "More than 5 years"], kind="select")
    assert got == "2-5 years"


def test_band_backstop_requires_a_unit_not_a_structural_digit():
    """Live Dec 28: the corpus block label 'Knowledge1:' put a bare '1' at the
    head of the material; the band backstop read it as a duration and wrote
    '1-2 years' for a form whose real answer line ('about 3 years') the
    retrieval had MISSED - a fabricated pick out of garbage evidence.  Two
    promises: structural digits (block labels, '[Turn 1]', a date of birth)
    never resolve a band, and a block label must not shadow the material's
    real number when the answer line IS there."""
    from . import extract as _ex
    opts = ["Less than 1 year", "1-2 years", "2-5 years", "More than 5 years"]
    garbage = ("Knowledge1:\n"
               "- User query: Name: Jordan ARivera\n"
               "- [History] Date of birth: 1987-04-12\n"
               "- [History] [Turn 1]\n"
               " [sep] Knowledge2:\n"
               "- [History] Date of birth: 1987-04-12")
    assert _ex._ff_option_literal(garbage, opts) == ""
    material = garbage + "\n- [History] Duration of symptoms: about 3 years"
    assert _ex._ff_option_literal(material, opts) == "2-5 years"


def test_a_choice_keeps_the_whole_reply_not_just_the_first_line(monkeypatch):
    """A small model often puts the QUESTION on its first line and the answer
    below; keeping only the first line handed the choice rail a question echo
    and threw the real content away (observed live: the cloud-experience answer
    was lost that way and the senior option was written)."""
    import AI.laya_hooks as hooks
    h = _Harness()
    cfg = h._ff_cfg({"instruction": "fill"})
    opts = ["Solo usé lo básico.",
            "Implementé y desplegué soluciones completas.",
            "No tengo experiencia con la nube."]
    seen = {}
    monkeypatch.setattr(
        hooks, "choose_option",
        lambda q, a, o: seen.update(answer=a) or (0, True),
    )
    h._ff_llm_call = lambda *a, **k: (
        "**¿Qué experiencia tenés usando servicios en la nube?**\n\n"
        "He usado AWS y AWS Transcribe para transcripción.")
    got = h._ff_extract("Cloud experience", "ev", cfg, None, options=opts)
    assert "AWS Transcribe" in seen["answer"]   # the real content survived
    assert got == opts[0]


def test_extract_discards_a_truncated_fragment_of_a_source_word():
    """A truncation is not a value: the model emitted 'iversid' for
    'Riverside' and 'locat' for 'location'.  Both are plain substrings of the
    source token, so a substring grounding test passes them - the value must be
    found at a WORD BOUNDARY or it is dropped."""
    h = _Harness()
    cfg = h._ff_cfg({"instruction": "fill"})
    ev = "Location (city): Riverside, Illinois"
    h._ff_llm_call = lambda *a, **k: "iversid"
    assert h._ff_extract("Location (city)", ev, cfg, None) == ""
    # The whole word passes, in any case.
    h._ff_llm_call = lambda *a, **k: "Riverside"
    assert h._ff_extract("Location (city)", ev, cfg, None) == "Riverside"
    # A derived answer the evidence never contains is NOT a fragment - it is
    # left alone (inference must keep working).
    h._ff_llm_call = lambda *a, **k: "7 years"
    assert h._ff_extract("Years of experience", ev, cfg, None) == "7 years"


def test_placeholder_note_is_never_written_and_falls_to_na():
    """A text box asking for a PHOTO cannot hold one, so a made-up note must
    not be written - observed live: the fill pass wrote '[No photo provided]'
    while its own repair pass called that exact value 'placeholder text instead
    of the real value', so the pass re-answered forever.  The fill path now
    discards it like the repair path does, and the honest verdict (N/A) is what
    the field receives."""
    h = _Harness()
    cfg = h._ff_cfg({"instruction": "fill"})
    from .common import _ff_value_rejection
    ev = "Alex Doe, DevOps Engineer. Photo available on request."
    assert _ff_value_rejection("Photo", "[No photo provided]", ev)
    replies = ["[No photo provided]", "N/A"]
    h._ff_llm_call = lambda *a, **k: replies.pop(0)
    assert h._ff_extract("Photo", ev, cfg, None) == "N/A"



def test_a_bag_of_source_lines_is_not_an_answer():
    """Live: 'Current job title' was answered with the tagline line, the skills
    line and the NAME comma-joined.  Every part is real, the combination is not
    a job title.  A textarea may quote several lines, so prose is exempt."""
    from .common import _ff_value_rejection

    ev = ("[Retrieved knowledge - CRAG verdict: correct]\n"
          "- [Rodrigo David Benitez] Forward Deployed AI Engineer\n"
          "- [Rodrigo David Benitez] Applied AI/ML (GenAI, RAG)\n"
          "- [Rodrigo David Benitez] Enterprise & Regulated Environments\n")
    val = ("Forward Deployed AI Engineer, Applied AI/ML (GenAI, RAG), "
           "Enterprise & Regulated Environments")
    assert "joined together" in _ff_value_rejection("Current job title",
                                                    val, ev)
    assert _ff_value_rejection("Why are you a fit", val, ev,
                               multiline=True) == ""
    # ONE line is an answer, whatever else the pack holds.
    assert _ff_value_rejection("Current job title",
                               "Forward Deployed AI Engineer", ev) == ""


def test_explicit_na_is_confirmed_against_non_empty_evidence():
    """A model that reaches for N/A while it holds evidence is answered with
    N/A on a field that was answerable - and the repair pass never revisits it
    (live: 'How many years of work experience do you have with Data
    Engineering?' written 'N/A' beside ten excerpts).  ONE confirmation; with
    nothing retrieved, N/A stands as the last-resort verdict."""
    h = _Harness()
    cfg = h._ff_cfg({"instruction": "fill"})
    replies = ["N/A", "5"]
    h._ff_llm_call = lambda *a, **k: replies.pop(0)
    ev = "Jan 2018 - Jan 2023: built data pipelines and warehouse models."
    assert h._ff_extract("How many years of experience with Data Engineering?",
                         ev, cfg, None) == "5"
    h2 = _Harness()
    h2._ff_llm_call = lambda *a, **k: "N/A"
    assert h2._ff_extract("Photo", "", cfg, None) == "N/A"


def test_choice_value_bypasses_the_invented_identifier_guard():
    """An option label is the PAGE's own text, not the source's, so the
    invented-identifier guard (which compares against the source documents)
    must not drop it."""
    h = _Harness()
    cfg = h._ff_cfg({"instruction": "fill"})
    opts = ["Yes - see https://example.com/terms", "No"]
    h._ff_llm_call = lambda *a, **k: "Yes - see https://example.com/terms"
    assert h._ff_extract("Terms", "no link here", cfg, None,
                         options=opts) == opts[0]


def test_a_discarded_value_earns_one_grounded_retry_not_an_na():
    """A value the source cannot support must NOT fall straight through to the
    last-resort N/A - the evidence is right there, so the field IS answerable
    and only the answer was refused.  Observed: a required 'share links to 3-5
    applications' textarea answered with invented example.com links was written
    'N/A' while six verbatim excerpts about those very applications sat beside
    it."""
    h = _Harness()
    cfg = h._ff_cfg({"instruction": "fill"})
    replies = ["https://example.com/realtime-transcription-service",
               "Realtime transcription service"]
    prompts = []

    def _llm(prompt, system, c, f):
        prompts.append(prompt)
        return replies.pop(0)

    h._ff_llm_call = _llm
    ev = ("The Realtime transcription service is scaled to 1,000+ "
          "concurrent audio streams.")
    assert h._ff_extract("Share links to apps", ev, cfg, None) == (
        "Realtime transcription service")
    assert len(prompts) == 2 and "REJECTED" in prompts[1]
    # Bounded: a SECOND discard gives up, and is flagged so the caller's N/A
    # note can say the answer was discarded instead of "grounded nothing".
    h2 = _Harness()
    h2._ff_llm_call = lambda p, s, c, f: "https://example.com/nope"
    assert h2._ff_extract("Share links to apps", ev, cfg, None) == ""
    assert h2._ff_last_reject


def test_a_choice_is_decided_by_the_material_not_by_the_models_echo(monkeypatch):
    """Live: 12 resume chunks that never mention the company, and the model
    answered "Sí" to "¿Ha trabajado anteriormente en PedidosYa?".  The answer
    happened to BE one of the options, so the verbatim rail wrote it.  A choice
    is now decided against the field's own material - and when the material
    says nothing, the negative option is the answer."""
    from AI import laya_hooks

    h = _Harness()
    cfg = h._ff_cfg({"instruction": "fill"})
    h._ff_llm_call = lambda *a, **k: "S\u00ed"
    # A CRAG pack carries the verdict that produced it; this one was evaluated
    # as answering the field, so the choice rail may consider an affirmative.
    h._ff_last_action = "correct"

    monkeypatch.setattr(laya_hooks, "decide_choice",
                        lambda q, ev, opts, **k: (1, "negative"))
    assert h._ff_extract("¿Ha trabajado anteriormente en PedidosYa?*",
                         "12 unrelated resume chunks", cfg, None,
                         options=["Sí", "No"]) == "No"

    # Nothing supports any option and none reads as the negative: the model's
    # sentence is NOT a licence to pick one.
    monkeypatch.setattr(laya_hooks, "decide_choice",
                        lambda q, ev, opts, **k: (None, "nothing"))
    assert h._ff_extract("¿Ha trabajado anteriormente en PedidosYa?*",
                         "12 unrelated resume chunks", cfg, None,
                         options=["Sí", "No"]) == ""

    # A grounded pick still lands.
    monkeypatch.setattr(laya_hooks, "decide_choice",
                        lambda q, ev, opts, **k: (0, "source"))
    assert h._ff_extract("¿Ha trabajado anteriormente en PedidosYa?*",
                         "worked at PedidosYa 2021-2022", cfg, None,
                         options=["Sí", "No"]) == "Sí"


def test_an_evaluated_pack_licenses_the_answer_and_a_rejected_one_does_not(
        monkeypatch):
    """Live: "Self-Taught" written into a disability/adjustments box.  The old
    gate demanded a composed "Key Finding" line; CRAG replaces that with the
    evaluator's verdict - material it scored as answering the field is
    written, material it rejected ships nothing at all."""
    from AI import laya_hooks

    h = _Harness()
    cfg = h._ff_cfg({"instruction": "fill"})
    monkeypatch.setattr(laya_hooks, "absence_required", lambda text: False)

    ev = ("[Retrieved knowledge - CRAG verdict: correct (top score 0.90).]\n"
          "- Software Engineering - Self-Taught - learned by shipping.\n")
    h._ff_llm_call = lambda *a, **k: "Self-Taught"
    h._ff_last_action = "correct"
    assert h._ff_extract("Describe your background briefly.", ev, cfg,
                         None) == "Self-Taught"

    # A rejected retrieval ships NO material, so the node never reaches the
    # extractor with it (it is asked upstream - see suite_crag).  What this
    # test pins is the licence: an evaluated pack writes, a caller's own
    # evidence is left untouched.
    h._ff_last_action = "correct"
    h._ff_llm_call = lambda *a, **k: "benitezrodrigo169@gmail.com"
    ev3 = ("[Retrieved knowledge - CRAG verdict: correct (top score 0.86).]\n"
           "Email: benitezrodrigo169@gmail.com\n")
    assert h._ff_extract("Email address*", ev3, cfg, None) == \
        "benitezrodrigo169@gmail.com"

    # A caller's own evidence (no CRAG pack behind it) is left alone.
    h._ff_llm_call = lambda *a, **k: "Self-Taught"
    h._ff_last_action = ""
    assert h._ff_extract("Do you require any adjustment?", "ev", cfg,
                         None) == "Self-Taught"
