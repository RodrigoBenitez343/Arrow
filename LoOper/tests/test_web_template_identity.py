"""Template identity: keep the stable parts, drop the volatile ones.

A web sequence must survive content churn without clicking a stranger.  An
inbox row, a list item, a dialog button: every render changes its text (and
LinkedIn rotates Ember ids), but the TAG, ROLE, CLASS SET and ORDINAL among
siblings stay put.  Full identity stays the first rung; this template rung only
runs when the volatile half of the identity moved.

Real case (web_sequences/nothanks.json): `<button class="artdeco-button
artdeco-button--muted artdeco-button--2" data-view-name=
"seeker-next-best-action-card-cta-with-impression">"Not now"</button>` - the
copy and `#ember330` rotate, the kind does not.

Run:  python -m pytest LoOper/tests/test_web_template_identity.py
"""

from player.web.actions import (
    _class_overlap,
    pick_template_candidate,
    score_template_candidate,
)
from player.web.events import Locator


def _loc(**kwargs):
    return Locator(**kwargs)


def _row(idx, text, classes=("mail-row", "unread"), **extra):
    cand = {"gid": f"lt{idx + 1}", "tag": "li", "role": None,
            "classes": list(classes), "attrs": {}, "index": idx,
            "x": 0, "y": idx * 20, "w": 300, "h": 20, "text": text}
    cand.update(extra)
    return cand


# ── the volatile part must not gate ─────────────────────────────────────────

def test_row_keeps_its_place_when_every_text_changes():
    """Inbox case: 5 rows, all copy replaced, the 3rd row still wins."""
    loc = _loc(tag="li", classes=["mail-row", "unread"], index=2,
               text="Invoice from Acme")
    rows = [_row(i, f"Completely different subject {i}") for i in range(5)]
    chosen, score = pick_template_candidate(loc, rows)
    assert chosen is rows[2]
    assert score > 0.9


def test_recorded_text_is_never_required():
    loc = _loc(tag="button",
               classes=["artdeco-button", "artdeco-button--muted"],
               index=0, text="Not now")
    cand = {"gid": "lt1", "tag": "button", "role": None,
            "classes": ["artdeco-button", "artdeco-button--muted"],
            "attrs": {}, "index": 0, "x": 0, "y": 0, "w": 95, "h": 32,
            "text": "Done"}
    assert score_template_candidate(loc, cand) is not None


def test_matching_text_breaks_a_tie():
    loc = _loc(tag="li", classes=["row"], index=None, text="Old subject")
    a = {"gid": "lt1", "tag": "li", "classes": ["row"], "attrs": {}, "index": 0,
         "text": "New subject"}
    b = {"gid": "lt2", "tag": "li", "classes": ["row"], "attrs": {}, "index": 1,
         "text": "Old subject"}
    # index=None, so both pass the gates; the still-matching copy must win.
    assert score_template_candidate(loc, b) > score_template_candidate(loc, a)


# ── the stable part must still identify the element ─────────────────────────

def test_different_ordinal_is_a_different_element():
    loc = _loc(tag="li", classes=["mail-row"], index=2)
    rows = [_row(i, "x", classes=("mail-row",)) for i in range(5)]
    chosen, _score = pick_template_candidate(loc, rows)
    assert chosen is rows[2]


def test_class_loss_below_threshold_is_refused():
    loc = _loc(tag="button", classes=["a", "b", "c", "d"], index=None)
    cand = {"gid": "lt1", "tag": "button", "classes": ["a"], "attrs": {},
            "index": 0}
    assert score_template_candidate(loc, cand) is None


def test_role_mismatch_is_refused():
    loc = _loc(tag="div", role="button", classes=["x"], index=None)
    cand = {"gid": "lt1", "tag": "div", "role": "listitem", "classes": ["x"],
            "attrs": {}, "index": 0}
    assert score_template_candidate(loc, cand) is None


def test_tag_mismatch_is_refused():
    loc = _loc(tag="li", classes=["row"], index=None)
    cand = {"gid": "lt1", "tag": "div", "classes": ["row"], "attrs": {},
            "index": 0}
    assert score_template_candidate(loc, cand) is None


def test_recorded_data_attr_must_still_agree():
    loc = _loc(tag="button", classes=["artdeco-button"], index=None,
               data_attrs={"data-view-name": "next-best-action"})
    good = {"gid": "lt1", "tag": "button", "classes": ["artdeco-button"],
            "attrs": {"data-view-name": "next-best-action"}, "index": 0}
    bad = {"gid": "lt2", "tag": "button", "classes": ["artdeco-button"],
           "attrs": {"data-view-name": "share"}, "index": 0}
    assert score_template_candidate(loc, good) > score_template_candidate(loc, bad)


def test_ambiguous_kinds_are_refused():
    loc = _loc(tag="li", classes=["row"], index=None)
    a = {"gid": "lt1", "tag": "li", "classes": ["row"], "attrs": {}, "index": 0}
    b = {"gid": "lt2", "tag": "li", "classes": ["row"], "attrs": {}, "index": 1}
    chosen, _score = pick_template_candidate(loc, [a, b])
    assert chosen is None, "two identical kinds with no ordinal must not be guessed"


def test_extra_state_classes_are_tolerated():
    # A re-render ADDS state classes ("selected", "hover") - identity survives.
    assert _class_overlap(["row", "read"], ["row", "read", "selected"]) == 1.0
