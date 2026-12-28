"""arrow_native.py — "Arrow Native" (BitNet) local-engine configuration.

The provider runs the bitnet.cpp llama.cpp fork (I2_S/TL kernels) against the
bundled BitNet-b1.58-2B-4T GGUF.  Stock llama.cpp cannot decode I2_S/TL quants,
so this provider points :class:`AI.llama_cpp_engine.LlamaCppEngine` at the fork
binary instead of the bundled engine.

No new runtime Python dependencies: inference is a C++ llama-server; the Python
layer only resolves paths, plans the build and hands short prompts to the
engine.
"""

import ast
import logging
import math
import os
import re
import sys
import time
from html import escape

MODEL_SUBDIR = "BitNet-b1.58-2B-4T"
MODEL_FILENAME = "ggml-model-i2_s.gguf"
MODEL_RELPATH = os.path.join(MODEL_SUBDIR, MODEL_FILENAME)

# Quants only the bitnet fork can decode (stock llama.cpp has no I2_S/TL kernels).
BITNET_QUANT_MARKERS = ("i2_s", "tl1", "tl2")

_logger = logging.getLogger("api.llamacpp.arrow_native")


def _server_name() -> str:
    return "llama-server.exe" if os.name == "nt" else "llama-server"


def _ai_dir() -> str:
    # This module lives at LoOper/AI/arrow_native.py.
    return os.path.dirname(os.path.abspath(__file__))


def bin_dir() -> str:
    """The bitnet llama.cpp fork binaries (llama-server.exe + its DLLs)."""
    fr = getattr(sys, "_MEIPASS", None)
    if fr:
        return os.path.join(fr, "bin", "bitnet")
    return os.path.join(_ai_dir(), "bin", "bitnet")


def _source_fork_bin_dir() -> str:
    """Source-mode fallback: the in-repo bitnet fork build output."""
    repo_root = os.path.dirname(os.path.dirname(_ai_dir()))
    return os.path.join(repo_root, "utils", "BitNet", "build", "bin", "Release")


def server_exe() -> str:
    """Path to the bitnet-capable llama-server, preferring the shipped bundle."""
    candidates = [
        os.path.join(bin_dir(), _server_name()),
        os.path.join(_source_fork_bin_dir(), _server_name()),
    ]
    for c in candidates:
        if os.path.exists(c):
            return c
    return candidates[0]


def default_model_path() -> str:
    """Absolute path to the bundled BitNet GGUF (may not exist until provisioned)."""
    from AI.config_loader import get_models_dir
    return os.path.join(get_models_dir(), MODEL_RELPATH)


def is_bitnet_model(model_path: str) -> bool:
    """True when *model_path* uses a bitnet-only quantization."""
    base = os.path.basename(model_path or "").lower()
    return any(m in base for m in BITNET_QUANT_MARKERS)


# ---------------------------------------------------------------------
# Stepped build
# ---------------------------------------------------------------------
# BitNet-b1.58-2B-4T is a BASE model: it follows an instruction for a couple
# hundred tokens and then drifts, repeats or starts explaining.  A long answer
# is therefore built the way a file is written: plan it, then CONTINUE it chunk
# by chunk, each chunk primed with the text produced so far and cut at the
# model's coherence limit.  Every stage has its own fixed role prompt, and only
# small metadata (section titles, plan lines, the last ~1200 chars) crosses
# stages — never a raw previous answer.

STEP_TOKENS = 256     # per-step ceiling (== the engine's native cap)
SECTION_CAP = 4       # continuation chunks per build (measured: the model
                      # degenerates into dot-filler past ~4 chunks)
_TAIL_CHARS = 1200    # document tail sent back to the writer
_TASK_CHARS = 3000    # task text kept per stage prompt (head+tail)
_KEEP_CHARS = 3000    # above this a request is digested, never truncated
_CHUNK_CHARS = 1800   # chars per digest call.  Deliberately small: 3600
                      # halves the calls and 2B accuracy with it (measured
                      # live 2026-11-25 - "Llama++", "General Graph Utility
                      # Framework").  Calls are cheap, a wrong note is not.
_BRIEF_CHARS = 2400   # bounded brief handed to the build
_STEP_TEMP = 0.65     # warm enough that a base model does not loop verbatim
_PLAN_CAP = 5         # sections the planner may propose (few, big chunks)
_MIN_CHUNK = 80       # added text shorter than this is not real progress
_MIN_FIRST = 300      # first round must add at least this much (or it stubbed)
_STUB_TRIES = 2       # resamples before a stub chunk is accepted/abandoned
_EMPTY_TRIES = 2      # empty writer rounds tolerated before the build stops
_BUILD_SECONDS = 120  # hard wall-clock ceiling for one build (never hangs)
_LINES_PER_SECTION = 3  # one model call per line, per section
_CODE_LINES = 5         # body lines per Python function, one call per line

# Special tokens the base model leaks when it crosses into its own template
# (measured live: ``</html><|im_sep|><!DOCTYPE html>``, and ``</s></s>
# <<ENDINPUT>>`` repeated to the token cap once a prompt was pushed past EOS).
_SPECIAL = re.compile(r"<\|[^|<>]{0,40}\|>|<<?/s>|<<?ENDINPUT>>?", re.I)
_TERMINATOR = re.compile(r"</s>|<<?ENDINPUT>>?", re.I)
_SCAFFOLD = re.compile(r"^(task|outline|plan|titles|sections|include|output|"
                       r"request|answer|skeleton|file|continue|write)\b", re.I)


def _strip_specials(text: str) -> str:
    return _SPECIAL.sub("", text or "")



# ---------------------------------------------------------------------
# Artifact kinds
# ---------------------------------------------------------------------
# A base model has no notion of "the file ends here".  Each kind supplies the
# opening text (so the model continues an artifact instead of announcing one),
# the terminator that closes it, and the rule that keeps it raw.
_PROFILES = {
    "html": {
        "seed": ("<!DOCTYPE html>\n<html lang=\"en\">\n<head>\n"
                 "<meta charset=\"utf-8\">\n"
                 "<meta name=\"viewport\" content=\"width=device-width, "
                 "initial-scale=1.0\">\n"),
        "end": "</html>",
        "titles": ["head, styles and animation", "page body and content",
                   "scripts and interaction"],
        "rule": ("Write raw HTML and CSS only. No explanations, no markdown "
                 "fences. Keep every tag balanced and the file must end with "
                 "</html>. Continue after the last line: never repeat "
                 "<html> or <head>, they are already open."),
    },
    "css": {
        "seed": "",
        "end": None,
        "titles": ["base and layout", "components and states",
                   "animation and media queries"],
        "rule": ("Write raw CSS only. No explanations, no markdown fences. "
                 "One rule per selector, every block closed with }."),
    },
    "js": {
        "seed": "",
        "end": None,
        "titles": ["setup and helpers", "main logic", "events and output"],
        "rule": ("Write raw JavaScript only. No explanations, no markdown "
                 "fences. Every function and block closed with }."),
    },
    "python": {
        "seed": "",
        "end": None,
        "titles": ["imports and setup", "core logic", "entry point and output"],
        "rule": ("Write raw Python only. No explanations, no markdown fences. "
                 "Every function and block closed with a dedented line."),
    },
    "json": {
        "seed": "{\n",
        "end": None,
        "titles": ["keys and values"],
        "rule": ("Write raw JSON only. No explanations, no markdown fences. "
                 "Every object and array must be closed."),
    },
    "markdown": {
        "seed": "",
        "end": None,
        "titles": ["introduction", "main content", "closing"],
        "rule": "Write plain markdown only. No preamble, no explanations.",
    },
    "text": {
        "seed": "",
        "end": None,
        "titles": ["introduction", "main content", "closing"],
        "rule": "Write the requested text only. No preamble, no explanations.",
    },
}

_ARTIFACT_WORDS = {
    "html": ("html", "web page", "webpage", "website", "landing page",
             "web app", "index.html"),
    "css": ("css", "stylesheet", "style sheet"),
    "js": ("javascript", " js ", "node script", "browser script"),
    "python": ("python", ".py", "script that", "code", "function",
               "program", "algorithm", "snippet"),
    "json": ("json",),
    "markdown": ("markdown", "readme", ".md file"),
}

# A request worth building in steps OPENS with an authoring verb and names an
# artifact (or is long enough to need a document).  The verb decides, not the
# noun: a form field reads ``Value for 'Website URL':`` - it names a website
# and asks for no file, and treating it as an html build made a form-filling
# node write a web page instead of a value (measured live 2026-11-24).
_LONG_TASK_CHARS = 200
_BUILD_KINDS = ("html", "css", "js", "python")
_AUTHOR_LEAD = re.compile(
    r"^\s*(please\s+)?(write|create|make|build|generate|produce|render|"
    r"scaffold|design|implement|code|draft|compose)\b", re.I)
# A request that asks for PROSE over material, not for one value: it wants a
# product, and a product longer than one call has to be written in pieces.
_PRODUCE_LEAD = re.compile(
    r"^\s*(please\s+)?(write|make|create|build|generate|produce|draft|compose|"
    r"prepare|summar|describe|explain|outline|list|analy[sz]e|compare|"
    r"extract|give|tell|critique|review|assess|evaluate|audit|refactor|"
    r"improve|fix|correct|revise)\b", re.I)
# Reviewing existing text: prose about the material, never the material again.
_REVIEW_LEAD = re.compile(
    r"^\s*(please\s+)?(critique|review|assess|evaluate|analy[sz]e|audit|"
    r"proofread)\b", re.I)
# Clause boundaries: a verb does not have to start the FIRST word.  A chain
# node asks "basing yourself on the requirements, create a complete piece of
# code" - the verb leads the second clause, and requiring char 0 routed the
# whole coding task into one 256-token pass (measured live 2026-11-25).
_SEGMENT = re.compile(r"[,;:]\s+|\.\s+|\bthen\b", re.I)


def _leads_with(pattern, text: str, limit: int = 200) -> bool:
    """True when *pattern*'s verb opens any clause early in the request."""
    chunk = (text or "").strip()[:limit]
    return any(pattern.match(part.strip())
               for part in _SEGMENT.split(chunk) if part.strip())


def detect_kind(task: str) -> str:
    """Artifact kind the request asks for (``text`` when nothing matches)."""
    low = " " + (task or "").lower() + " "
    # Reviewing a document asks for prose ABOUT it, never for the document:
    # "critique the code" is a list of corrections, not a Python script.
    if _REVIEW_LEAD.match((task or "").strip()):
        return "text"
    # html wins over css/js when the request mentions the whole page.
    for kind in ("html", "css", "js", "python", "json", "markdown"):
        if any(w in low for w in _ARTIFACT_WORDS[kind]):
            return kind
    return "text"


def needs_build(task: str, max_tokens) -> bool:
    """True when *task* deserves the stepped build instead of one raw pass.

    Autodetection, deliberately conservative: a caller that asks for a short
    answer (``max_tokens`` at or below one step) or sends a one-liner prompt
    gets a single pass — building costs extra calls and adds nothing for
    "say hi".  A build also needs the request to ASK for something built: a
    noun is not a request (a form field mentioning a website is a value to
    fill in, not a page to write).
    """
    try:
        budget = int(max_tokens)
    except (TypeError, ValueError):
        budget = -1
    if budget > 0 and budget <= STEP_TOKENS:
        return False
    task = (task or "").strip()
    if not task or not _leads_with(_AUTHOR_LEAD, task):
        return False
    return detect_kind(task) in _BUILD_KINDS or len(task) >= _LONG_TASK_CHARS


def wants_long_output(context: str, request: str, max_tokens) -> bool:
    """Long material + a request to PRODUCE prose = decompose, not one pass.

    A BitNet writes ~256 tokens per call and its window holds ~8k characters.
    A 29k-character thread plus "make a summary of the contents" therefore
    cannot be one call: the server rejected it (400, empty answer, measured
    live 2026-11-25) and when it does fit the reply is one sentence.  Ingest
    and output are both split: the material is digested piece by piece, then
    the answer is planned and written chunk by chunk.
    """
    try:
        budget = int(max_tokens)
    except (TypeError, ValueError):
        budget = -1
    if 0 < budget <= STEP_TOKENS:
        return False
    # A review is prose ABOUT the material, and the text writer is the wrong
    # tool for it: over the same code, the stepped writer echoed its own
    # scaffolding ("Complete code:", numbered filler) while a pass continued
    # into a real list of corrections (measured live 2026-11-25).
    if _REVIEW_LEAD.match((request or "").strip()):
        return False
    return (len(context or "") >= _CONTEXT_MIN
            and _leads_with(_PRODUCE_LEAD, request))


# ---------------------------------------------------------------------
# Prompts
# ---------------------------------------------------------------------
PLANNER = (
    "You are a planner. You break a request into the sections the finished "
    "file needs. Answer with section titles only, one per line, no numbering.")
PLANNER_TOPICS = (
    "You are a planner. You name the content topics a page presents to its "
    "reader. Answer with topic titles only, one per line, no numbering: what "
    "the reader learns, never how to build the page.")
ARCHITECT = (
    "You are an architect. You say what each section must contain. Answer "
    "with one line per section, numbered.")
WRITER = (
    "You are a writer. You continue ONE file exactly where it stops. Never "
    "explain, never repeat the task, never start a new file, never write "
    "anything outside the file. Write a full block of the file, never a "
    "stub or a placeholder.")
CLOSER = (
    "You are a writer. You finish a file that is still open. Close every tag "
    "and block you opened, then end the file. No explanations.")
CSSWRITER = (
    "You are a CSS writer. Output only CSS rules: no HTML, no explanation, "
    "no markdown fences. Use the page's real class and id names, every rule "
    "closed with }.")
CONTENT = (
    "You are a writer. You write the words of ONE section of a page as plain "
    "sentences. No HTML, no tags, no headings, no explanations, one sentence "
    "per line.")
DIRECTOR = (
    "You are the editor. You say what the next sentences of a page must "
    "contain. Answer with one short instruction per line, no numbering, at "
    "most three lines.")
CODE_DIRECTOR = (
    "You are the editor. You say what each next line of ONE Python function "
    "must do. Answer with one short instruction per line, no numbering, at "
    "most five lines.")
CODE_LINE = (
    "You are a programmer. You write exactly ONE line of Python for the "
    "function shown. No markdown, no numbering, no explanation. Use only "
    "names that already exist.")
REVIEWER = (
    "You are a reviewer. You list the section numbers that are missing, "
    "empty or off-topic. Answer with numbers only, or OK.")
DIGEST = (
    "You are an assistant. You read one part of a long request and write the "
    "instructions and facts it contains that matter for the finished result. "
    "Answer with short notes, one per line, no numbering, no preamble.")
COMBINE = (
    "You are an assistant. You merge notes about one long request into the "
    "shortest set of notes that still carries every instruction and fact. "
    "Answer with short notes, one per line, no numbering.")
# The guided loop.  A base model cannot continue its own answer: asked to
# "continue", it repeats the last paragraph and then emits template tokens
# (measured live 2026-11-25).  So the harness never asks it to continue.  It
# reads what was written, names what is still missing, and writes ONE item per
# call - the model decides nothing about where it is.
NEXT = (
    "You are an editor. You read a request and the answer written so far, then "
    "list what is still missing. One short item per line, no numbering, at most "
    "three lines. Answer only DONE when nothing is missing.")
ITEM = (
    "You are a writer. You write ONLY the part named below, as plain sentences. "
    "No headings, no numbering, no explanation, never repeat text already "
    "written.")

# Cut each stage before the model continues into the next stage's scaffolding.
STAGE_STOPS = ["\nTask:", "\nAnswer:", "\nPlan:", "\nSkeleton:", "\nSections:",
               "\nFile so far:", "\nContinue the file:", "\nRequest:"]
_CODE_STOPS = STAGE_STOPS + ["\nPython so far:", "\nNext line:",
                             "\nInstruction:", "\nFunction:"]
_LOOP_STOPS = STAGE_STOPS + ["\nMissing:", "\nAnswer so far:", "\nPart:"]


def _gen(engine, prompt: str, max_tokens: int = STEP_TOKENS, stop=None,
         temperature: float = _STEP_TEMP) -> str:
    """One short raw completion; empty string on engine error."""
    result = engine.generate(prompt=prompt, max_tokens=max_tokens,
                             temperature=temperature, max_rounds=1,
                             stop=stop, native_build=False)
    if not isinstance(result, dict) or result.get("error"):
        return ""
    return _strip_specials(result.get("response") or "").strip()


def _task_text(task: str) -> str:
    """Task kept inside a stage prompt's budget (head + tail).

    Only a safety net: a request above ``_KEEP_CHARS`` is digested into a
    bounded brief before any stage runs (:func:`_brief`), so this never fires
    on a long document and its middle is never dropped.
    """
    task = (task or "").strip()
    if len(task) <= _TASK_CHARS:
        return task
    head = _TASK_CHARS * 2 // 3
    tail = _TASK_CHARS - head
    return f"{task[:head]}\n...\n{task[-tail:]}"


def _chunks(text: str, size: int) -> list:
    """Split on line boundaries: no piece starts mid-sentence."""
    out, cur, n = [], [], 0
    for line in (text or "").splitlines(True):
        if n + len(line) > size and cur:
            out.append("".join(cur))
            cur, n = [], 0
        cur.append(line)
        n += len(line)
    if "".join(cur).strip():
        out.append("".join(cur))
    return out or [text or ""]


def _brief(engine, task: str, step_tokens: int = STEP_TOKENS) -> str:
    """Whole request in, bounded brief out: every piece read, nothing dropped.

    A pasted document or a long spec does not fit the 4096-token window, and
    cutting its middle loses instructions.  It is read in pieces - one small
    call per piece - and the notes are combined until they fit.  Every piece
    reaches the model; only the notes handed to the build are bounded.
    """
    task = (task or "").strip()
    if len(task) <= _KEEP_CHARS:
        return task
    pieces = _chunks(task, _CHUNK_CHARS)
    budget = max(96, step_tokens // 2)
    notes = []
    for index, piece in enumerate(pieces, 1):
        note = _gen(
            engine,
            f"{DIGEST}\n\nPart {index} of {len(pieces)}:\n{piece}\n\nNotes:\n",
            budget, STAGE_STOPS)
        # An empty answer must not lose the piece: keep its head instead.
        notes.append(note or piece[:400])
        _logger.info("arrow_native digest %d/%d (%d chars)",
                     index, len(pieces), len(piece))
    rounds = 0
    while len("\n".join(notes)) > _BRIEF_CHARS and len(notes) > 1 and rounds < 3:
        rounds += 1
        merged = []
        for group in (notes[i:i + 4] for i in range(0, len(notes), 4)):
            joined = "\n".join(group)
            note = _gen(
                engine,
                f"{COMBINE}\n\nNotes:\n{joined}\n\nMerged notes:\n",
                budget, STAGE_STOPS)
            merged.append(note or joined[:400])
        if len("\n".join(merged)) >= len("\n".join(notes)):
            break                        # no progress: keep what we have
        notes = merged
    brief = "\n".join(n for n in notes if n)
    _logger.info("arrow_native brief: %d chars in, %d chars out, %d rounds",
                 len(task), len(brief), rounds)
    return brief


# ---------------------------------------------------------------------
# Document probing (ComoRAG-lite: probe -> retrieve -> verify -> stop)
# ---------------------------------------------------------------------
# ComoRAG (arXiv:2508.10419) runs intent -> probe -> retrieve -> respond ->
# judge on a strong model.  What survives at 2B is its VERIFICATION: a probe
# must use words the source actually contains, a finding must be grounded in
# the text it came from, and a round that adds no new fact ends the sweep.
# Those checks are deterministic, so they live here in Python - a base model
# cannot judge its own gaps, but Python can reject its inventions.
PROBER = (
    "You are a researcher. You read the question and the facts already known, "
    "then ask ONE new question whose answer is still missing. Answer with the "
    "question only, nothing else.")
_BLOCK_CHARS = 1200     # retrievable block ceiling (one or two per question)
_PROBE_ROUNDS = 3       # probe -> retrieve -> answer -> gap, at most this many
_CONTEXT_MIN = 800      # material shorter than this is not worth a sweep
_PROMPT_CHARS = 9000    # ~2500 tokens: prompt + generation must fit 4096
_QUESTION_START = (
    "what", "who", "when", "where", "why", "how", "which", "whose",
    "whom", "is", "are", "was", "were", "does", "do", "did", "can",
    "could", "should", "would", "list", "summar", "describe", "explain",
    "tell me")
_WORD = re.compile(r"[a-z0-9]+")
# Words that carry no evidence either way: a short "yes, he knows Jenkins"
# must not be rejected for the words it shares with the question.
_ANSWER_WORDS = frozenset(
    "yes no not he she it they his her their the and or of to in on for with "
    "is are was were has have had does do did can could known knows about "
    "over more than one two also from at by as that this these those"
    .split())


def _terms(text: str) -> set:
    """Content words: lowercase, >2 chars, minus answer scaffolding."""
    return {w for w in _WORD.findall((text or "").lower())
            if len(w) > 2 and w not in _ANSWER_WORDS}


# ---------------------------------------------------------------------
# Decoding rules borrowed from NCM (utils/ncm)
# ---------------------------------------------------------------------
# NCM is a coarse-to-fine next-CONCEPT model, and its anti-repetition lives in
# the picker, not in the weights: ``utils/generation.py:make_token_picker``
# scales logits by a per-token QUOTA (``allowance * length``), adds a DEFICIT
# bonus to under-used tokens that shrinks with position, and subtracts an
# adjacency penalty ``strength * decay**distance`` over the last `window`
# tokens (released settings: 11.5 / 2.0 / ``10,4,0.5``).  llama-server hands
# no per-step logits, so the quota and the adjacency survive as deterministic
# checks on each written piece; the deficit survives as "the piece must bring
# words the answer does not have yet".
_NOVEL_RATIO = 0.5      # share of a piece's content words that must be new
_ADJACENCY_WORDS = 4    # NCM adjacency window


def _words(text: str) -> list:
    """Content words in order (NCM's adjacency needs the order)."""
    return [w for w in _WORD.findall((text or "").lower())
            if len(w) > 2 and w not in _ANSWER_WORDS]


def _novel(piece: str, text: str) -> float:
    """Share of a piece's content words the answer does not already have.

    NCM's quota (allowance) is a count per token; without logits the same
    intent is a ratio: a piece that mostly re-uses words is over quota.
    """
    words = _terms(piece)
    if not words:
        return 0.0
    return len(words - _terms(text)) / len(words)


def _adjacent(piece: str, text: str) -> bool:
    """True when a piece opens by repeating the answer's own last words.

    NCM subtracts ``strength * decay**distance`` for tokens seen 1..4 steps
    back; a piece whose first content words all sit in the tail is the same
    event one level up (measured live: the same paragraph twice).
    """
    head = _words(piece)[:_ADJACENCY_WORDS]
    if not head:
        return False
    tail = set(_words(text[-(_TAIL_CHARS):])[-60:])
    return all(word in tail for word in head)


def _doc_blocks(text: str) -> list:
    """Document -> retrievable blocks (rules/headings, then size-capped).

    A heading with nothing under it is glued to the block that follows: as a
    stand-alone block it embeds as a perfect match for its own topic and
    carries no evidence (measured: "## Professional Experience" won the
    "years of experience" query and answered with an empty string).
    """
    pieces = []
    for part in re.split(r"\n---+\n", text or ""):
        for chunk in re.split(r"(?=^### )", part, flags=re.M):
            for piece in _chunks(chunk.strip(), _BLOCK_CHARS):
                if piece.strip():
                    pieces.append(piece.strip())
    out, pending = [], ""
    for piece in pieces:
        lines = [ln for ln in piece.splitlines() if ln.strip()]
        if lines and lines[0].startswith("#") and len(lines) == 1:
            pending = f"{pending}\n\n{piece}".strip()
            continue
        out.append(f"{pending}\n{piece}".strip() if pending else piece)
        pending = ""
    if pending:
        out.append(pending)
    return out


class EmbeddingUnavailable(RuntimeError):
    """Retrieval needs the embedding model; the agent will not guess."""


def _embed(texts: list) -> list:
    """Vectors via the shared embedding server (empty list when it cannot run)."""
    from AI import embedding_server
    return embedding_server.embed_texts(list(texts)) or []


def _cosine(a, b) -> float:
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    return dot / (na * nb) if na and nb else 0.0


_BLOCK_VECTORS = {}   # document hash -> per-block vectors (bounded cache)


def _block_vectors(blocks: list) -> list:
    """Per-block vectors, cached per document (embedding is the expensive bit)."""
    key = hash(tuple(blocks))
    cached = _BLOCK_VECTORS.get(key)
    if cached is not None:
        return cached
    vectors = _embed(blocks)
    if len(vectors) != len(blocks):
        raise EmbeddingUnavailable(
            "Arrow Native retrieval needs the embedding model "
            "(llama.cpp.embedding_model_path, e.g. embeddinggemma-300M-Q8_0.gguf): "
            "the embedding server did not return vectors")
    if len(_BLOCK_VECTORS) > 4:
        _BLOCK_VECTORS.clear()
    _BLOCK_VECTORS[key] = vectors
    return vectors


def _rank_blocks(blocks: list, query: str, k: int = 2, seen=(),
                 vectors=None) -> list:
    """Top-k blocks by EMBEDDING similarity to *query*.

    Term overlap answered "languages" with "20 languages" (a transcription
    statistic from a distant project line) because both contain the word.
    Vector similarity ranks by what the block is ABOUT, which is the whole
    reason retrieval exists in this pipeline.
    """
    vectors = vectors or _block_vectors(blocks)
    probe = _embed([query])
    if len(probe) != 1:
        raise EmbeddingUnavailable(
            "Arrow Native retrieval: the query could not be embedded")
    scored = [(_cosine(probe[0], vec), -len(blocks[i]), i, blocks[i])
              for i, vec in enumerate(vectors) if i not in seen]
    scored.sort(reverse=True)
    return [(i, b) for _s, _n, i, b in scored[:k]]


_SENTENCE = re.compile(r"(?<=[.!?])\s+|\n+")


def _named(claim: str) -> set:
    """Capitalised words inside a sentence: names, places, tools.

    "The office is in Amsterdam." has the exact shape of the true claim with
    Lisbon; the NAME is what makes it an invention, and a name the source
    never mentions is refusable without a model of any kind.
    """
    names = set()
    for sentence in _SENTENCE.split(claim or ""):
        words = re.findall(r"[A-Za-z][A-Za-z0-9_.+-]*", sentence)
        for word in words[1:]:
            if word[:1].isupper():
                name = word.strip(".,;:!?()[]'\"").lower()
                if len(name) > 2:
                    names.add(name)
    return names


def _supported(claim: str, evidence) -> bool:
    """Grounding without a judge: numbers, names, then shared content words.

    Laya answered "does the source support this claim" before and is gone from
    this pipeline: the agent has to run on its own.  What survives are the
    checks Python can make, and they refuse exactly what a 2B invents - a
    number or a name the source does not contain, and a sentence that shares
    too little vocabulary with the evidence it claims to come from.
    """
    text = (claim or "").strip()
    if not text:
        return False
    nums = set(re.findall(r"\d+", text))
    names = _named(text)
    for block in ([evidence] if isinstance(evidence, str) else evidence or []):
        block = block or ""
        if nums and not nums <= set(re.findall(r"\d+", block)):
            continue
        covered = _terms(block)
        if names - covered:
            continue
        want = _terms(text)
        if want and len(want & covered) / len(want) < 0.5:
            continue
        return True
    return False


_EXAMPLE = ("Notes: The kettle boils in four minutes.\n"
            "Question: How long does the kettle take?\nAnswer: Four minutes.")


def _ask(engine, evidence: str, question: str) -> str:
    """One short answer from retrieved evidence (worked example, not a rule).

    The example teaches the SHAPE, and a 2B with nothing to say copies it
    verbatim (measured live 2026-11-25: every question answered "The office is
    in Lisbon." - the old exemplar - and one of those answers was even
    grounded, because the document mentioned the same city).  The example is
    therefore about something no document is about, and an answer built only
    from its words is a leak, not an answer.
    """
    raw = _gen(
        engine,
        f"Example:\n{_EXAMPLE}\n\nNotes:\n{evidence}\n\n"
        f"Question: {question}\nAnswer:",
        48, ["\n", "Notes:", "Question:"])
    said = (raw or "").splitlines()[0].strip() if raw else ""
    if len(_terms(said)) >= 2 and _novel(said, _EXAMPLE) == 0.0:
        return ""
    return said


def _first_content(text: str) -> str:
    """First real line of a block (headings are labels, not evidence)."""
    for line in (text or "").splitlines():
        stripped = line.strip()
        if stripped and not stripped.startswith("#"):
            return stripped[:200]
    return ""


def _next_probe(engine, question: str, facts: list, document: str) -> str:
    """A follow-up question, or '' when what came back is not one."""
    known = "\n".join(facts) or "(nothing yet)"
    raw = _gen(engine,
               f"{PROBER}\n\nQuestion: {question}\nKnown:\n{known}\n\n"
               "Next question:\n",
               64, ["\nQuestion:", "\nKnown:", "\nNext question:"])
    probe = (raw or "").splitlines()[0].strip() if raw else ""
    if not probe:
        return ""
    if len(probe) >= 12 and not probe.endswith("?"):
        probe += "?"
    want, asked = _terms(probe), _terms(question)
    if want and len(want & asked) > 0.8 * len(want):
        return ""                      # a rephrasing is not a new probe
    if not (want & _terms(document)):
        return ""                      # words the source does not contain
    return probe


def _probe_sweep(engine, corpus: str, goal: str, *,
                 rounds: int = _PROBE_ROUNDS,
                 evidence_chars: int = 1200) -> list:
    """Probe the material for what *goal* needs; verified facts only.

    Each round: retrieve the two best blocks for the current probe, get one
    short answer, keep it only when grounded in those blocks, then let the
    model ask its own next question.  The sweep ends when a round adds no new
    fact (saturation) or the probe is unusable.  The material can be any size;
    only retrieved blocks reach the 4096-token window.
    """
    corpus = (corpus or "").strip()
    goal = (goal or "").strip()
    if not corpus or not goal:
        return []
    from AI import embedding_server
    embedding_server.hold()          # one embedder for the whole sweep
    try:
        blocks = _doc_blocks(corpus)
        vectors = _block_vectors(blocks)
        facts, seen, probe = [], set(), goal
        for _ in range(max(1, rounds)):
            picked = _rank_blocks(blocks, probe, 2, seen, vectors)
            if not picked:
                break
            seen.update(i for i, _b in picked)
            evidence = "\n\n".join(b for _i, b in picked)[:evidence_chars]
            found = [b for _i, b in picked]
            said = _ask(engine, evidence, probe)
            fact = said if _supported(said, found) else _first_content(evidence)
            if not fact or not (_terms(fact) - _terms(" ".join(facts))):
                break                                    # saturated
            facts.append(fact)
            probe = _next_probe(engine, goal, facts, corpus)
            if not probe:
                break
        if not facts:
            # Nothing the judge accepts: return the best block's own words
            # rather than silence, and say so.
            picked = _rank_blocks(blocks, goal, 1, set(), vectors)
            verbatim = _first_content(picked[0][1]) if picked else ""
            if verbatim:
                _logger.warning("arrow_native sweep: no supported finding; "
                                "returning the source line")
                facts = [verbatim]
    finally:
        embedding_server.unhold()
    return facts


def _compose(engine, question: str, facts: list) -> str:
    """One answer built from verified facts, in the model's own words."""
    if not facts:
        return ""
    if len(facts) == 1:
        return facts[0]
    raw = _gen(
        engine,
        "Example:\nFacts:\nThe office is in Lisbon.\nIt opens at 9.\n"
        "Question: When does the office open?\nAnswer: It opens at 9.\n\n"
        "Facts:\n" + "\n".join(facts) + f"\n\nQuestion: {question}\nAnswer:",
        96, ["\nFacts:", "\nQuestion:", "\nExample:"])
    first = (raw or "").splitlines()[0].strip() if raw else ""
    return first or " ".join(facts)


def _looks_like_question(text: str) -> bool:
    low = (text or "").lstrip().lower()
    return low.endswith("?") or low.startswith(_QUESTION_START)


def _as_text(messages) -> str:
    parts = []
    for m in messages or []:
        content = m.get("content")
        if isinstance(content, list):
            content = " ".join(
                p.get("text", "") for p in content
                if isinstance(p, dict) and p.get("type") == "text")
        text = str(content or "").strip()
        if text:
            parts.append(text)
    return "\n\n".join(parts)


def _split(prompt: str, messages) -> tuple:
    """(reference material, request): the request is the trailing block.

    A caller handing over one blob is split the only way a plain model can be:
    everything before the last block is material, the last block is what is
    being asked.  No trailing question/instruction means there is no separate
    material, so the call is a plain pass.
    """
    body = _as_text(messages) if messages else (prompt or "").strip()
    if not body:
        return "", ""
    blocks = [b for b in re.split(r"\n\s*\n", body) if b.strip()]
    if len(blocks) < 2:
        return "", body.strip()
    last = blocks[-1].strip()
    # A trailing question or ``Value for 'X':`` asks about the material above
    # it; so does a trailing authoring request ("make an html page about this")
    # — otherwise the instruction is swallowed into the material and the call
    # never reaches the builder.
    if (_looks_like_question(last) or last.rstrip().endswith(":")
            or _leads_with(_AUTHOR_LEAD, last)
            or _leads_with(_PRODUCE_LEAD, last)):
        return "\n\n".join(blocks[:-1]), last
    return "", body.strip()


def _route(context: str, request: str, kwargs) -> str:
    """pass | sweep | build, decided from the text alone."""
    if kwargs.get("images"):
        return "pass"
    flag = kwargs.get("native_build")
    if flag is False:
        return "pass"
    if flag is True:
        return "build" if (request or "").strip() else "pass"
    if wants_long_output(context, request, kwargs.get("max_tokens", -1)):
        return "build"
    if (context and len(context) >= _CONTEXT_MIN
            and _looks_like_question(request)):
        return "sweep"
    if needs_build(request, kwargs.get("max_tokens", -1)):
        return "build"
    return "pass"


_PASS_ROUNDS = 3        # continuation rounds for an answer cut in a fence
_LOOP_ROUNDS = 3        # analyse -> list -> write, rounds per plain answer
_LOOP_ITEMS = 3         # items written per analysis
_END_OK = '.!?"\'`)}:'


def _pass_stops(request: str) -> list:
    """Where a one-label completion must stop.

    ``Value for 'Website URL':`` asks for ONE value; without a stop a base
    model renders the value and then keeps writing the document it was handed
    (measured live: the URL followed by ``---`` and the whole resume again).
    """
    return (["\n\n", "\n---", "\n#"]
            if (request or "").rstrip().endswith(":") else [])


def _cut_off(text: str) -> bool:
    """True when generation stopped mid-word (an open fence counts)."""
    body = (text or "").rstrip()
    if not body:
        return False
    if _open_fence(body):
        return True
    return body[-1] not in _END_OK


def _open_fence(text: str) -> bool:
    """True while the answer is still inside an unclosed ``` block."""
    return (text or "").count("```") % 2 == 1


def _ran_out(reply: dict, text: str) -> bool:
    """True when generation stopped at the cap AND the text looks cut.

    llama-server reported ``truncated=False`` on a 256-token answer (measured
    live 2026-11-25), so the completion count is the honest signal; the text's
    own ending keeps a finished sentence from paying for an analysis call.
    """
    if not _cut_off(text):
        return False
    usage = (reply or {}).get("usage") or {}
    used = usage.get("completion_tokens") or 0
    return bool((reply or {}).get("truncated")) or used >= STEP_TOKENS - 2


def _extend(engine, ask: str, text: str) -> str:
    """Continue an answer that was cut INSIDE an open ``` block.

    Native runs ONE round (a base model never emits EOS), so a 256-token cap
    slices an artifact in the middle (measured live: a chain answer ended at
    ``return`` with the fence still open).  Each round re-sends the request
    plus the tail exactly as the engine resumes a truncated generation; a
    round that repeats, or that opens with a template terminator, ends it.
    """
    for _ in range(_PASS_ROUNDS):
        more = _gen(engine, f"{ask}\n{text[-_TAIL_CHARS:]}", STEP_TOKENS,
                    STAGE_STOPS)
        more = (more or "").strip()
        if not more or more in text or _TERMINATOR.search(more):
            break
        text = f"{text.rstrip()}\n{more}"
        if not _open_fence(text):
            break
    return text


def _todo(engine, ask: str, text: str) -> list:
    """What the answer still lacks, one item per line (empty = nothing)."""
    raw = _gen(
        engine,
        f"{NEXT}\n\nRequest: {_task_text(ask)}\nAnswer so far:\n"
        f"{text[-_TAIL_CHARS:]}\n\nMissing:\n",
        96, _LOOP_STOPS)
    items = _clean_lines(raw, _LOOP_ITEMS)
    if len(items) == 1 and items[0].strip().lower().rstrip(".") == "done":
        return []
    return items


def _write_item(engine, ask: str, item: str, text: str,
                temperature: float = _STEP_TEMP) -> str:
    """One item of the list, written on its own."""
    return _gen(
        engine,
        f"{ITEM}\n\nRequest: {_task_text(ask)}\nPart: {item}\n"
        f"Answer so far:\n{text[-600:]}\n\nWrite the part:\n",
        STEP_TOKENS, _LOOP_STOPS, temperature)


def _whole_piece(text: str) -> str:
    """A written item only up to its last finished line.

    An item call can itself hit the cap (measured live 2026-11-25: the last
    item ended at ``changes = add_ Due Dates in``).  A half-written block is
    not content, so an open ``` drops the piece and a cut last line is
    trimmed; the answer must never end mid-sentence again.
    """
    body = (text or "").strip()
    if not body or _open_fence(body):
        return ""
    lines = body.splitlines()
    for index in range(len(lines) - 1, -1, -1):
        if lines[index].rstrip()[-1:] in _END_OK:
            return "\n".join(lines[:index + 1]).strip()
    return ""


def _piece_for(engine, ask: str, item: str, text: str) -> str:
    """One item, refused when it is over the quota or copies the tail.

    NCM's allowance, deficit and adjacency penalties live in the logits; at
    this level the same intent is a check: a piece that mostly re-uses words
    the answer already has, or that opens with the answer's own last words,
    is over quota and gets ONE cooler resample before it is dropped.  Without
    it the loop appended the same "updated code" block three times (measured
    live 2026-11-25).
    """
    for attempt in range(2):
        piece = _whole_piece(_strip_specials(_write_item(
            engine, ask, item, text, _STEP_TEMP - 0.15 * attempt)))
        if not piece:
            return ""
        if _novel(piece, text) >= _NOVEL_RATIO and not _adjacent(piece, text):
            return piece
    return ""


def _guided(engine, ask: str, text: str) -> str:
    """chunk -> analyse -> list -> write each item -> analyse again -> done.

    Plain recursion failed on this model: asked to continue, it repeated its
    last paragraph and then emitted template tokens to the cap (measured live
    2026-11-25).  Here every call is small and fully specified - the harness
    reads what exists, names what is missing, and writes ONE item at a time,
    so the model never decides where it is or what comes next.  The loop ends
    on DONE, on a round that adds nothing, or after ``_LOOP_ROUNDS``.
    """
    for _ in range(_LOOP_ROUNDS):
        todo = _todo(engine, ask, text)
        if not todo:
            break
        added = 0
        for item in todo:
            piece = _piece_for(engine, ask, item, text)
            if not piece or piece in text:
                continue
            text = f"{text.rstrip()}\n{piece}"
            added += 1
        if not added:
            break
    return text


def _fit_pass(engine, prompt: str, context: str, request: str) -> str:
    """A pass prompt cut to the model's window when it does not fit.

    The 4096-token window is a hard limit: llama-server answers 400 and the
    caller sees an EMPTY completion (measured live 2026-11-25 - an LLM node
    came in as material=29120 request=46 and got 0 chars back).  Pass mode had
    no budget at all, so a whole thread shipped straight to a 4k window.  The
    material is not cut: it is digested piece by piece and the request is asked
    against the notes.
    """
    if len(prompt or "") <= _PROMPT_CHARS:
        return prompt
    brief = _brief(engine, context or prompt)
    ask = f"{brief}\n\n{(request or '').strip()}".strip()
    _logger.info("arrow_native pass: prompt %d -> %d chars (digested)",
                 len(prompt), len(ask))
    return ask


def _build_input(engine, context: str, request: str) -> str:
    """What a build reads: the material as a brief, the request LAST.

    The material is digested first (every piece read, notes bounded) so a
    29k-character thread never reaches a stage as 29k characters.  The request
    is appended after the notes: a reduce pass that drops notes must never
    drop the instruction.  A build also used to receive the request alone, so
    a caller that shipped its evidence in the prompt had that evidence
    dropped and the model invented the subject.
    """
    if not (context or "").strip():
        return (request or "").strip()
    return f"{_brief(engine, context)}\n\n{(request or '').strip()}".strip()


class ArrowNativeAgent:
    """The bundled BitNet exposed as ONE general-purpose text model.

    Callers send a prompt or messages and get text back, like any engine.  Per
    call the agent picks one of three shapes and does the orchestration itself:

    ``pass``   one raw completion (short request, chat).
    ``sweep``  the request refers to material in the prompt: probe that
               material, retrieve blocks, verify every finding, compose one
               answer.
    ``build``  the request asks for a long artifact: the stepped build.

    Only the material relevant to the request enters the 4096-token window, so
    the caller never has to know the model is small or the input is long.
    """

    def __init__(self, engine):
        self.engine = engine

    def generate(self, prompt: str, **kwargs) -> dict:
        return self._run(prompt or "", None, **kwargs)

    def chat(self, messages, **kwargs) -> dict:
        return self._run("", messages, **kwargs)

    def chat_stream(self, messages, **kwargs):
        context, request = _split("", messages)
        mode = _route(context, request, kwargs)
        _logger.info("arrow_native agent: mode=%s material=%d request=%d",
                     mode, len(context), len(request))
        if mode == "build":
            yield from self.engine.native_build_stream(
                _build_input(self.engine, context, request),
                kind=detect_kind(request), **kwargs)
            return
        if mode == "sweep":
            text = _compose(self.engine, request,
                            _probe_sweep(self.engine, context, request))
            if text:
                yield text
            return
        ask = self.engine._messages_to_prompt(messages or [])
        yield from self.engine.generate_stream(
            _fit_pass(self.engine, ask, context, request), **kwargs)

    def _run(self, prompt: str, messages, **kwargs) -> dict:
        context, request = _split(prompt, messages)
        mode = _route(context, request, kwargs)
        _logger.info("arrow_native agent: mode=%s material=%d request=%d",
                     mode, len(context), len(request))
        if mode == "sweep":
            text = _compose(self.engine, request,
                            _probe_sweep(self.engine, context, request))
        elif mode == "build":
            text = stepped_generate(self.engine,
                                    _build_input(self.engine, context, request),
                                    kind=detect_kind(request))
        else:
            ask = prompt or self.engine._messages_to_prompt(messages or [])
            ask = _fit_pass(self.engine, ask, context, request)
            stops = _pass_stops(request)
            if stops:
                stop = kwargs.get("stop")
                kwargs["stop"] = ([stop] if isinstance(stop, str)
                                  else list(stop or [])) + stops
            reply = self.engine._generate_raw(ask, **kwargs)
            text = _strip_specials(reply.get("response") or "").strip()
            if stops:                       # the server may ignore `stop`
                text = re.split(r"\n\s*\n|\n---", text)[0].strip()
            elif _ran_out(reply, text):
                # Inside an open ``` block the model is mid-artifact and the
                # engine's own continuation resumes it; prose is finished by
                # the guided loop instead (analyse -> list -> write each item).
                text = (_extend(self.engine, ask, text) if _open_fence(text)
                        else _guided(self.engine, ask, text))
        return {"response": text, "model": self.engine.model_path,
                "usage": {}, "done": True, "truncated": False,
                "mode": mode, "stepped": mode == "build"}


def _valid_title(line: str) -> bool:
    """A usable section title (the planner sometimes answers with JSON)."""
    if not line or len(line) < 2 or len(line) > 80:
        return False
    if _SCAFFOLD.match(line):
        return False
    return not any(ch in line for ch in '{}[]`"<>|')


def _clean_lines(text: str, cap: int = SECTION_CAP) -> list:
    """Model output -> short bullet-free lines, scaffold echo dropped."""
    out = []
    for raw in (text or "").splitlines():
        line = re.sub(r"^[\s\-*\u2022#]+|^\d+[.):]\s*", "", raw).strip()
        if not _valid_title(line):
            continue
        out.append(line)
    return out[:cap]


# The subject of a page request: the instruction words and the artifact noun
# are removed, because they steer the model to plan BUILD STEPS.
_ARTIFACT_NOUN = re.compile(
    r"\b(html file|html page|web page|webpage|website|web app|"
    r"html application|application|page|app|file|site)\b", re.I)
_VERB_LEAD = re.compile(
    r"^\s*(please\s+)?(make|create|build|write|generate|give|produce)\s+"
    r"(me\s+)?(an?\s+|the\s+)?", re.I)


def _subject(task: str) -> str:
    """What the artifact is ABOUT (``make me an html page about X`` -> X)."""
    text = (task or "").strip()
    text = _VERB_LEAD.sub("", text)
    text = _ARTIFACT_NOUN.sub(" ", text, count=1)
    text = re.sub(r"\bthat\s+(explain|explains|show|shows|tell|tells)\b",
                  " ", text, flags=re.I)
    text = re.sub(r"\b(with|using)\s+(animations?|css|styles?)\b", " ",
                  text, flags=re.I)
    text = re.sub(r"^(\s*)((that|about|on|for|explaining|explain)\s+)+", "",
                  text, flags=re.I)
    text = re.sub(r"\s+", " ", text).strip(" .,:;")
    return text or (task or "").strip()


def _fallback_titles(kind: str) -> list:
    return list(_PROFILES.get(kind, _PROFILES["text"])["titles"])


def _plan(engine, task: str, kind: str, steps: int,
          step_tokens: int) -> list:
    """Stage 1 (planner): the sections the file needs, one per line."""
    if kind == "html":
        # Content topics, not build steps: "HTML Structure" is not a section
        # a reader wants; "Sensory overload" is (measured live).
        role, subject = PLANNER_TOPICS, _subject(task)
    else:
        role, subject = PLANNER, _task_text(task)
    titles = _clean_lines(_gen(
        engine,
        f"{role}\n\nSubject: {subject}\n\nAnswer:\n",
        step_tokens, STAGE_STOPS), min(steps, _PLAN_CAP))
    # The planner is a 2B model: one junk title is worse than none.
    if len(titles) < 2:
        titles = _fallback_titles(kind)
    _logger.info("arrow_native plan: kind=%s titles=%s", kind, titles)
    return titles


def _skeleton(engine, task: str, titles: list, step_tokens: int) -> str:
    """Stage 2 (architect): one line per section saying what goes in it."""
    body = "\n".join(f"{i}. {t}" for i, t in enumerate(titles, 1))
    text = _gen(
        engine,
        f"{ARCHITECT}\n\nTask: {_task_text(task)}\nSections:\n{body}\n\n"
        "Answer:\n",
        step_tokens, STAGE_STOPS)
    rows = _clean_lines(text, len(titles))
    _logger.info("arrow_native skeleton rows=%d", len(rows))
    # A 2B architect drops and renumbers rows; a shifted skeleton steers the
    # writer to the wrong part, so an incomplete answer falls back to titles.
    if len(rows) != len(titles):
        return body
    return "\n".join(f"{i}. {r}" for i, r in enumerate(rows, 1))


def _write(engine, task: str, kind: str, skeleton: str, written: str,
           step_tokens: int, instruction: str = WRITER,
           temperature: float = _STEP_TEMP) -> str:
    """Stage 3 (writer): continue the file from where it stops.

    The prompt ends with the file text itself, so the base model CONTINUES the
    artifact instead of answering about it; the plan and the kind's rule keep
    the continuation on-task.  Only a tail is sent back (the context is 4096
    tokens and the file grows).
    """
    prof = _PROFILES[kind]
    tail = (written or "")[-_TAIL_CHARS:]
    prompt = (f"{instruction}\n\nTask: {_task_text(task)}\n"
              f"Plan:\n{skeleton}\n{prof['rule']}\n")
    if tail:
        prompt += f"\nFile so far:\n{tail}\n"
    prompt += "\nContinue the file:\n"
    return _gen(engine, prompt, step_tokens,
                STAGE_STOPS + ["\nContinue the file:"], temperature)


def _review(engine, task: str, listing: str, step_tokens: int) -> str:
    """Stage 4 (reviewer): numbers of sections that are missing/off-task."""
    return _gen(
        engine,
        f"{REVIEWER}\n\nTask: {_task_text(task)}\nSections:\n{listing}\n\n"
        "Answer:\n",
        step_tokens, STAGE_STOPS)


# Styling words: without one of these the request did not ask for CSS.
_STYLE_WORDS = ("css", "style", "styling", "animat", "transition",
                "colour", "color", "theme", "design", "layout", "look",
                "card", "app", "button", "page")


def kind_is_styled(task: str) -> bool:
    """True when the request mentions styling/animation."""
    low = " " + (task or "").lower() + " "
    return any(w in low for w in _STYLE_WORDS)



# ---------------------------------------------------------------------
# Completion checks (deterministic beats a 2B judge)
# ---------------------------------------------------------------------
def _end_marker(kind: str) -> str:
    return _PROFILES.get(kind, {}).get("end") or ""


def _html_open_tags(text: str) -> list:
    """HTML elements left open in *text* (tag-order-blind, count compare)."""
    low = (text or "").lower()
    open_ = []
    for tag in ("html", "head", "body", "style", "script", "div",
                "ul", "ol", "table", "section", "header", "footer"):
        opened = len(re.findall(r"<%s[\s>]" % tag, low))
        closed = low.count("</%s>" % tag)
        if opened > closed:
            open_.append(tag)
    return open_


def _cut_end(text: str, kind: str) -> int:
    """Index just past the file terminator, or -1.

    The model finishes ``</html>`` and then keeps writing (a second copy, the
    prompt echoed back, an unrelated Q&A); the terminator must truncate the
    build, not merely end the loop.
    """
    end = _end_marker(kind)
    if not end:
        return -1
    i = (text or "").lower().find(end.lower())
    return i + len(end) if i >= 0 else -1


def _html_closes(text: str, keep_html: bool = False) -> str:
    """Closing tags for every element *text* left open (innermost first)."""
    opens = [t for t in _html_open_tags(text)
             if keep_html or t != "html"]
    return "".join(f"</{t}>" for t in reversed(opens))


def _finish_piece(merged: str, start: int, cut: int, kind: str) -> str:
    """The text a round appends, with open tags closed before ``</html>``.

    A 2B model closes ``</html>`` while ``<style>`` or a ``<div>`` is still
    open (measured live), which ships an invalid page.  The closing tags are
    inserted by the pipeline before the terminator - deterministic repair, not
    another model request.
    """
    body = merged[start:cut]
    if kind != "html":
        return body
    closes = _html_closes(merged[:cut])
    if not closes:
        return body
    mark = body.lower().rfind("</html>")
    if mark < 0:
        return body
    return body[:mark] + closes + body[mark:]


def _repair_tail(text: str, kind: str) -> str:
    """Text to append so the artifact ends with every element/element closed."""
    if kind != "html":
        return ""
    tail = ""
    if text.count('"') % 2:
        tail += '"'                       # a value cut mid-quote
    if text.rfind("<") > text.rfind(">"):
        tail += ">"                       # a tag cut mid-attribute
    tail += _html_closes(text + tail)
    if "</html>" not in (text + tail).lower():
        tail += "</html>"
    return tail


def _repair(text: str, kind: str) -> str:
    """Final tidy: drop drift, move stray CSS into the head, close tags.

    A ``<style>`` block written after the terminator is relocated before
    ``</head>`` so the saved file is valid; anything else after ``</html>`` is
    the model's drift and is dropped.
    """
    text = (text or "").rstrip()
    if kind != "html":
        return text
    i = text.lower().rfind("</html>")
    stray = ""
    if i >= 0:
        block = re.findall(r"<style[\s\S]*?</style>", text[i:], re.I)
        stray = "\n".join(block)
        text = text[:i]
    lt = text.rfind("<")
    if lt > text.rfind(">"):
        text = text[:lt].rstrip()          # unterminated tag at the cut
    if stray:
        head = text.lower().find("</head>")
        if head >= 0:
            text = text[:head] + stray + "\n" + text[head:]
        else:
            text += "\n" + stray
    return text + _repair_tail(text, kind)


def _balanced(text: str) -> bool:
    """Braces/brackets balanced outside strings (css/js/python/json)."""
    depth = 0
    in_str = ""
    esc = False
    for ch in text or "":
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == in_str:
                in_str = ""
            continue
        if ch in "\"'`":
            in_str = ch
        elif ch in "{[":
            depth += 1
        elif ch in "}]":
            depth -= 1
            if depth < 0:
                return False
    return depth == 0 and not in_str


def _fences_closed(text: str) -> bool:
    n = (text or "").count("```")
    return n >= 2 and n % 2 == 0


def _is_complete(text: str, kind: str) -> bool:
    """Structural completion of the assembled file."""
    if not (text or "").strip():
        return False
    end = _end_marker(kind)
    if end:
        return end.lower() in text.lower()
    if kind in ("css", "js", "python", "json"):
        return _fences_closed(text) or (_balanced(text) and len(text) > 60)
    return True


def _looks_like_restart(chunk: str) -> bool:
    """True when a chunk restarts the document instead of continuing it.

    A base model sometimes answers "continue the file" with a brand-new
    ``<!DOCTYPE html>`` (or a second ``<html><head>``) document; appending it
    would ship two pages.
    """
    low = (chunk or "").lstrip().lower()
    return low.startswith("<!doctype") or low.startswith("<html")


def _drop_repeated_open(written: str, body: str) -> str:
    """Remove a chunk's ``<html>``/``<head>`` re-open when already written.

    Measured live: after the seed the model wrote ``<html>\n<head>`` again,
    producing a doubled head.  Those tags are already open, so the chunk keeps
    only what follows them.
    """
    low_written = (written or "").lower()
    out = body or ""
    for tag in ("<html", "<head"):
        if tag not in low_written:
            continue
        low = out.lstrip().lower()
        if not low.startswith(tag):
            continue
        close = low.find(">")
        if close < 0:
            continue
        out = out.lstrip()[close + 1:].lstrip("\n")
    return out


def _cut_repeated_block(written: str, body: str) -> str:
    """Drop a chunk's second ``<head>``/``<body>`` and everything after it.

    Measured live: a continuation chunk started with ``</head><body>`` again
    and the saved page held the whole document twice.  Once a structural
    element exists in the file, a repeat of it starts a new copy, not a
    continuation - keep only the part before it.
    """
    low_w = (written or "").lower()
    low_b = (body or "").lower()
    cut = len(body)
    for tag in ("<head", "<body"):
        if tag in low_w:
            i = low_b.find(tag)
            if 0 <= i < cut:
                cut = i
    if cut >= len(body):
        return body
    _logger.info("arrow_native: repeated structural block dropped")
    return body[:cut]


def _unwrap_fences(text: str) -> str:
    """Drop a single fence wrapping the whole file (```html ... ```)."""
    t = (text or "").strip()
    if not t.startswith("```"):
        return t
    first_nl = t.find("\n")
    if first_nl < 0:
        return t
    body = t[first_nl + 1:]
    close = body.rfind("```")
    if close >= 0:
        body = body[:close]
    return body.strip()


def _log_build(kind: str, chunks: int, chars: int, complete: bool) -> None:
    line = ("arrow_native build: kind=%s chunks=%d chars=%d complete=%s"
            % (kind, chunks, chars, complete))
    _logger.info(line)
    print(f"[ARROW NATIVE] {line}", flush=True)


# ---------------------------------------------------------------------
# Public build API
# ---------------------------------------------------------------------
def _join(written: str, body: str, kind: str) -> str:
    """Glue a chunk onto the file (html continues inline)."""
    if not written:
        return body
    if kind == "html":
        return written + body
    return written + "\n" + body


# Markdown-fence / label drift the base model emits in the middle of a file
# (measured live: a CSS block containing "``` Output:" twice).
_DRIFT_LINE = re.compile(
    r"^\s*```.*$|^\s*(output|answer|html|css):\s*$", re.I)


def _strip_drift(text: str) -> str:
    """Drop fence and label lines from an artifact chunk."""
    lines = [ln for ln in (text or "").splitlines()
             if not _DRIFT_LINE.match(ln)]
    return "\n".join(lines)


def _degenerate(text: str) -> bool:
    """True when a chunk is mostly punctuation (dot-filler degeneration).

    Measured live: past a few chunks the base model emits runs of ``.`` / ``…``
    or repeats the document instead of writing code; that text must end the
    build, not be appended.
    """
    s = re.sub(r"\s", "", text or "")
    if len(s) < 200:
        return False
    return sum(ch.isalnum() for ch in s) / len(s) < 0.5


def _clean_chunk(body: str, kind: str = "") -> str:
    """Chunk as it may be appended: no leaked specials, prompts or fences."""
    body = _strip_specials(body or "").strip()
    for echo in ("Continue the file:", "File so far:"):
        if body.startswith(echo):
            body = body[len(echo):].lstrip()
    if kind == "html":
        body = _strip_drift(body)
    return body.strip()


def _attempt(engine, task: str, kind: str, skeleton: str, written: str,
             step_tokens: int, first: bool):
    """One writer round with stub rejection and a resample.

    A 2B writer sometimes answers "continue the file" by closing it at once
    (measured live: seed + ``</body></html>``, 149 chars) or by restarting the
    document.  On the FIRST round neither is progress, so it is resampled
    warmer instead of appended - the failure mode is sampling variance, not a
    bad plan.  Later rounds are accepted as they come: a short ``</div>
    </body></html>`` is exactly how a nearly-finished file ends.

    Returns ``(body, merged, cut)`` or ``("", "", -1)`` when no usable chunk
    came back.
    """
    for attempt in range(_STUB_TRIES + 1):
        body = _clean_chunk(_write(
            engine, task, kind, skeleton, written, step_tokens,
            temperature=_STEP_TEMP + 0.05 * attempt), kind)
        if body and written:
            body = _cut_repeated_block(written, body)
            body = _clean_chunk(_drop_repeated_open(written, body), kind)
        if not body:
            continue
        if _looks_like_restart(body) and written:
            _logger.info("arrow_native: chunk restarted the file; resampling")
            continue
        if _degenerate(body):
            _logger.info("arrow_native: degenerate chunk (%d chars); "
                         "resampling", len(body))
            continue
        merged = _join(written, body, kind)
        cut = _cut_end(merged, kind)
        if first and cut >= 0:
            # Closing a file you never filled in is not progress; only the
            # text this round added counts (the seed is not content).
            added = len(merged[len(written):cut].strip())
            if added < _MIN_FIRST:
                _logger.info("arrow_native: stub close (%d chars); "
                             "resampling", added)
                continue
        if first and cut < 0 and len(body) < _MIN_FIRST:
            _logger.info("arrow_native: short opening chunk (%d chars); "
                         "resampling", len(body))
            continue
        return body, merged, cut
    return "", "", -1


# ---------------------------------------------------------------------
# HTML shell (deterministic structure, model-written content)
# ---------------------------------------------------------------------
# A 2B base model cannot hold a 2k-character tag structure: measured, it
# nests a second document inside <style>, emits dot filler, or closes the page
# with <style> still open.  So the PYTHON side owns the document -- doctype,
# head, stylesheet, section wrappers, closing tags -- and the model only writes
# the words of each section plus optional extra CSS.  The result is always a
# complete, valid, styled page of any length.
_BASE_CSS = """\
:root {
  --accent: #2563eb;
  --bg: #0f172a;
  --card-bg: #ffffff;
  --text: #1f2937;
}
* { box-sizing: border-box; }
body {
  margin: 0;
  padding: 2rem 1rem;
  font-family: system-ui, -apple-system, "Segoe UI", Arial, sans-serif;
  line-height: 1.6;
  color: var(--text);
  background: linear-gradient(160deg, #eef2ff, #f8fafc 60%);
  max-width: 860px;
  margin-inline: auto;
}
h1, .page-title {
  color: var(--accent);
  font-size: 2rem;
  margin: 0 0 1.5rem;
  animation: fade-up 0.6s ease both;
}
.card {
  background: var(--card-bg);
  border-radius: 14px;
  padding: 1.25rem 1.5rem;
  margin: 0 0 1.25rem;
  box-shadow: 0 6px 18px rgba(15, 23, 42, 0.08);
  animation: fade-up 0.6s ease both;
  transition: transform 0.25s ease, box-shadow 0.25s ease;
}
.card:hover {
  transform: translateY(-4px);
  box-shadow: 0 12px 26px rgba(15, 23, 42, 0.14);
}
.card-title {
  margin: 0 0 0.5rem;
  color: var(--accent);
  font-size: 1.25rem;
}
.card-text { margin: 0 0 0.6rem; }
@keyframes fade-up {
  from { opacity: 0; transform: translateY(12px); }
  to { opacity: 1; transform: translateY(0); }
}"""


def _page_title(task: str, titles: list) -> str:
    """A human title for the page (the request's subject)."""
    text = re.sub(r"<[^>]+>", " ", _subject(task))
    text = re.sub(r"\s+", " ", text).strip(" .:;")
    if not text:
        text = (titles or ["Page"])[0]
    return text[:70].capitalize()


def _css_rules(engine, task: str, step_tokens: int) -> str:
    """Extra CSS from the model; only kept when it is syntactically sane."""
    css = _gen(
        engine,
        f"{CSSWRITER}\n\nPage: {_task_text(task)}\n"
        "Classes available: body, .page-title, .card, .card-title, "
        ".card-text\n\nCSS:\n",
        step_tokens, STAGE_STOPS + ["\n/*", "\n\nbody"])
    css = _strip_drift(_unwrap_fences(css)).strip()
    if not css or not _balanced(css):
        return ""
    # Measured live: the model answered a CSS request with a whole HTML
    # document, which was then embedded inside <style>.  CSS has no ``<``.
    if "<" in css:
        return ""
    # Drop rules that would hide the page (seen: body{display:none}).
    if re.search(r"display\s*:\s*none", css, re.I):
        return ""
    return css


def _clean_words(text: str) -> str:
    """Model prose -> plain sentences (no tags, no markdown)."""
    text = _strip_drift(text or "")
    text = re.sub(r"<[^>]+>", " ", text)
    text = re.sub(r"^[\s>*\-]+", "", text, flags=re.M)
    return "\n".join(ln.strip() for ln in text.splitlines() if ln.strip())


# Lines a base model echoes back from the prompt instead of continuing it.
_ECHO_LINE = re.compile(
    r"^(page|section|text|task|you are|write|answer|classes available)\b",
    re.I)
_CONTENT_STOPS = ["\nPage:", "\nSection", "\nText:", "\nTask:",
                  "\nYou are"]


def _content_lines(engine, task: str, section: str,
                   step_tokens: int) -> list:
    """Directed line loop for one section (RLM-style, state in Python).

    One editor sub-instance says what each of the next sentences must
    contain; then one small call writes ONE line, primed with the lines
    already written and the editor's instruction for this step.  The
    accumulated list lives here, never in the model, so the 4096-token
    context and the model's short coherence window are irrelevant to how
    long the section gets.
    """
    notes = _section_notes(engine, task, section, step_tokens)
    lines = []
    for index in range(_LINES_PER_SECTION):
        note = notes[index] if index < len(notes) else ""
        line = _next_line(engine, task, section, note, lines,
                          max(64, step_tokens // 3))
        if not line:
            break
        lines.append(line)
    return lines


def _section_notes(engine, task: str, section: str, step_tokens: int,
                   role: str = DIRECTOR, cap: int = _LINES_PER_SECTION) -> list:
    """The editor turn: what the next sentences/lines of this section must do."""
    raw = _gen(
        engine,
        f"{role}\n\nSubject: {_subject(task)}\nSection: {section}\n\n"
        "Instructions:\n",
        step_tokens, STAGE_STOPS)
    notes = []
    for line in _strip_drift(raw).splitlines():
        s = re.sub(r"^\d+[.)]\s*", "", line.strip())
        if s and not _ECHO_LINE.match(s):
            notes.append(s)
    return notes[:cap]


def _next_line(engine, task: str, section: str, note: str, written: list,
               line_tokens: int) -> str:
    """One call, one line: the previous lines plus this step's instruction."""
    body = "\n".join(f"{n}. {ln}" for n, ln in enumerate(written, 1))
    prompt = (f"{CONTENT}\n\nSubject: {_subject(task)}\nSection: {section}\n")
    if note:
        prompt += f"Instruction: {note}\n"
    if body:
        prompt += f"{body}\n"
    prompt += f"\n{len(written) + 1}."
    raw = _gen(engine, prompt, line_tokens, _CONTENT_STOPS)
    for line in _strip_drift(raw).splitlines():
        s = re.sub(r"^\d+[.)]\s*", "", line.strip())
        s = re.sub(r"<[^>]+>", " ", s).strip()
        if s and not _ECHO_LINE.match(s):
            return s
    return ""


# ---------------------------------------------------------------------
# Python line loop (same shape as prose: editor says it, one line written)
# ---------------------------------------------------------------------
# A BitNet cannot answer a REPL protocol: it follows a format for a couple
# hundred tokens and then drifts, so fenced blocks + a persistent namespace +
# an `answer` dict is three contracts too many.  The harness owns every
# contract - docstring, def names, indentation, main guard, syntax gate - and
# the model only fills one body line per call, primed with the body so far.
_CODE_INCOMPLETE = ("expected an indented block", "unexpected EOF",
                    "was never closed")


def _syntax_error(src: str) -> str:
    """'' when *src* parses (or is merely still open), else the parser message."""
    try:
        ast.parse(src)
        return ""
    except SyntaxError as e:
        msg = e.msg or "syntax error"
        return "" if any(s in msg for s in _CODE_INCOMPLETE) else msg


def _body_error(lines: list) -> str:
    """Syntax state of a function body (still-open blocks are not errors)."""
    return _syntax_error("def _probe():\n"
                         + "".join(f"    {ln}\n" for ln in lines))


def _code_line(engine, task: str, func: str, note: str, written: list,
               line_tokens: int) -> str:
    """One call, one line of Python: body so far plus this step's instruction."""
    body = "\n".join(f"    {ln}" for ln in written)
    prompt = f"{CODE_LINE}\n\nTask: {_task_text(task)}\nFunction: {func}\n"
    if note:
        prompt += f"Instruction: {note}\n"
    if body:
        prompt += f"\nPython so far:\n{body}\n"
    prompt += "\nNext line:\n"
    raw = _gen(engine, prompt, line_tokens, _CODE_STOPS)
    for line in _strip_drift(raw).splitlines():
        s = re.sub(r"^\d+[.)]\s*", "", line.rstrip())
        if s.strip() and not _ECHO_LINE.match(s.strip()):
            return s
    return ""


def _code_lines(engine, task: str, func: str, step_tokens: int) -> list:
    """Directed line loop for one function body (RLM-style, state in Python).

    An editor sub-instance says what each next line must do; one small call
    writes ONE line, primed with the body so far.  The body lives here, so the
    4096-token context never bounds how long the function gets.  A line that
    would not parse is resampled once with the parser's message, then dropped.
    """
    notes = _section_notes(engine, task, func, step_tokens,
                           role=CODE_DIRECTOR, cap=_CODE_LINES)
    lines = []
    budget = max(48, step_tokens // 4)
    for index in range(_CODE_LINES):
        note = notes[index] if index < len(notes) else ""
        line = _code_line(engine, task, func, note, lines, budget)
        if not line:
            break
        error = _body_error(lines + [line])
        if error:
            line = _code_line(engine, task, func, f"{note} (fix: {error})",
                              lines, budget)
            if not line or _body_error(lines + [line]):
                break
        lines.append(line)
    return lines


def _card(title: str, body: str) -> str:
    paras = "".join(
        f'<p class="card-text">{escape(line)}</p>\n'
        for line in _clean_words(body).splitlines())
    return (f'<section class="card">\n'
            f'<h2 class="card-title">{escape(title)}</h2>\n'
            f"{paras}</section>\n")


def _iter_html(engine, task: str, titles: list, step_tokens: int,
               deadline: float):
    """The whole page: our shell, the model's words and extra CSS."""
    title = _page_title(task, titles)
    css = _css_rules(engine, task, step_tokens)
    yield ('<!DOCTYPE html>\n<html lang="en">\n<head>\n'
           '<meta charset="utf-8">\n'
           '<meta name="viewport" content="width=device-width, '
           'initial-scale=1.0">\n'
           f"<title>{escape(title)}</title>\n<style>\n{_BASE_CSS}\n")
    if css:
        yield f"/* extra rules */\n{css}\n"
    yield "</style>\n</head>\n<body>\n"
    yield f'<h1 class="page-title">{escape(title)}</h1>\n'

    for index, section in enumerate(titles[:3], 1):
        if time.monotonic() >= deadline:
            break
        lines = _content_lines(engine, task, section, step_tokens)
        if not lines:
            continue
        yield _card(section, "\n".join(lines))

    yield "</body>\n</html>\n"


def _iter_python(engine, task: str, titles: list, step_tokens: int,
                 deadline: float):
    """The whole script: our shell (docstring, defs, calls), the model's lines."""
    doc = _task_text(task).replace('"""', "")
    yield f'"""{doc}"""\n\n'
    made = []
    for title in titles[:3]:
        if time.monotonic() >= deadline:
            break
        # The planner sometimes answers with setup steps ("import json");
        # those became `def import_json()` and a call in the main guard
        # (measured live 2026-11-25).  A setup line is not a function.
        if re.match(r"\s*(import|from|pip|install)\b", title, re.I):
            continue
        stem = re.sub(r"^\s*def\s+", "", title.strip().lower())
        name = re.sub(r"\W+", "_", stem).strip("_") or "step"
        if name[0].isdigit():
            name = "step_" + name
        while name in made:
            name += "_"
        yield f"def {name}():\n"
        made.append(name)
        for line in _code_lines(engine, task, title, step_tokens) or ["pass"]:
            yield f"    {line}\n"
        yield "\n"
    if made:
        yield 'if __name__ == "__main__":\n'
        for name in made:
            yield f"    {name}()\n"


def iter_sections(engine, task: str, *, sections_cap: int = SECTION_CAP,
                  step_tokens: int = STEP_TOKENS, kind: str = ""):
    """Plan, then continue the file chunk by chunk, yielding each piece.

    Stages: planner (titles) -> architect (per-section plan) -> writer
    (chained continuation, seeded with the artifact's opening text) ->
    closer (only if the file is still open) -> reviewer (text/markdown only,
    one extra chunk when it flags missing sections).
    """
    task = (task or "").strip()
    if not task:
        return
    kind = kind or detect_kind(task)
    # Kind comes from the request itself; the stages get the brief, so a long
    # document is read whole in pieces instead of losing its middle to a cut.
    task = _brief(engine, task, step_tokens)
    prof = _PROFILES[kind]

    titles = _plan(engine, task, kind, sections_cap, step_tokens)

    deadline = time.monotonic() + _BUILD_SECONDS
    if kind == "python":
        # The harness owns the script's shape; the model writes one body line
        # per call, so a BitNet never holds or repairs a whole file.
        written = ""
        chunks = 0
        try:
            for piece in _iter_python(engine, task, titles, step_tokens,
                                      deadline):
                written += piece
                chunks += 1
                yield piece
        finally:
            _log_build(kind, chunks, len(written),
                       not _syntax_error(written))
        return
    if kind == "html":
        # Deterministic page shell: the model writes words and extra CSS, the
        # pipeline owns doctype/head/<style>/<section>/closing tags.
        written = ""
        chunks = 0
        try:
            for piece in _iter_html(engine, task, titles, step_tokens,
                                    deadline):
                written += piece
                chunks += 1
                yield piece
        finally:
            _log_build(kind, chunks, len(written),
                       "</html>" in written.lower())
        return

    skeleton = _skeleton(engine, task, titles, step_tokens)

    written = prof["seed"]
    chunks = 0
    empties = 0
    try:
        if written:
            yield written
        while chunks < sections_cap and time.monotonic() < deadline:
            body, merged, cut = _attempt(
                engine, task, kind, skeleton, written, step_tokens,
                first=(chunks == 0))
            if not body:
                empties += 1
                if empties <= _EMPTY_TRIES:
                    continue
                break
            if cut >= 0:
                appended = _finish_piece(merged, len(written), cut, kind)
                if appended.strip():
                    yield appended
                written += appended
                chunks += 1
                break
            appended = merged[len(written):]
            if body in written:
                break                      # verbatim loop: repeat incoming
            written = merged
            chunks += 1
            yield appended
            if _is_complete(written, kind) and kind in (
                    "css", "js", "python", "json"):
                break

        # File still open: ask for the closing lines explicitly (bounded).
        if (_end_marker(kind) and not _is_complete(written, kind)
                and time.monotonic() < deadline):
            for _ in range(2):
                tail = _write(engine, task, kind, skeleton, written,
                              step_tokens, CLOSER)
                if not tail:
                    break
                merged = _join(written, tail, kind)
                cut = _cut_end(merged, kind)
                if cut >= 0:
                    appended = _finish_piece(merged, len(written), cut, kind)
                    if appended.strip():
                        yield appended
                    written += appended
                    chunks += 1
                    break
                if tail.strip() and tail.strip() not in written:
                    appended = merged[len(written):]
                    written = merged
                    chunks += 1
                    yield appended

        # Reviewer: only for prose, where no terminator exists to check.
        if not _end_marker(kind):
            listing = "\n".join(f"{n}. {t}" for n, t in enumerate(titles, 1))
            verdict = _review(engine, task, listing, step_tokens)
            if verdict and "ok" not in verdict.lower():
                body = _write(engine, task, kind, skeleton, written,
                              step_tokens)
                if body and body.strip() not in written:
                    appended = _join(written, body, kind)[len(written):]
                    written = _join(written, body, kind)
                    chunks += 1
                    yield appended

        # Deterministic close: the model is not trusted to finish its own
        # tags, so the pipeline appends whatever is still open.
        for _ in range(1):
            tail = _repair_tail(written, kind)
            if tail:
                written += tail
                chunks += 1
                yield tail
    finally:
        _log_build(kind, chunks, len(written), _is_complete(written, kind))


def stepped_generate(engine, task: str, *, sections_cap: int = SECTION_CAP,
                     step_tokens: int = STEP_TOKENS, kind: str = "") -> str:
    """Whole stepped build as one string.  Empty string = unusable."""
    kind = kind or detect_kind(task)
    parts = list(iter_sections(engine, task, sections_cap=sections_cap,
                               step_tokens=step_tokens, kind=kind))
    if not parts:
        return ""
    # Every yielded piece is exactly the text appended (separators and the
    # artifact seed included), so the join is plain concatenation.
    text = "".join(parts)
    return text.strip() if kind == "html" else _unwrap_fences(
        _repair(text, kind)).strip()


def engine_config(model_path: str = "") -> dict:
    """Config dict for a LlamaCppEngine running the bitnet fork."""
    return {
        "server_exe": server_exe(),
        "llama_cpp_path": bin_dir(),
        "model_path": model_path or default_model_path(),
        "gpu_layers": 0,
        "threads": -1,
        "context_size": 0,
        "batch_size": 2048,
    }
