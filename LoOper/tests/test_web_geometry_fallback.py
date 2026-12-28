"""Content-free positional fallback: click the element at the recorded BOX.

Regression for the LinkedIn repair chain (19:30:20): `nothanks.json` clicks
text "Not now" inside a modal whose copy is re-rendered for every form, with
generated Ember ids (``button#ember330``) that rotate on every render.  Every
identity rung failed and the run died.  The new rung ignores identity
completely and picks the same-TAG element occupying the recorded viewport box,
but only when that box match is strong AND unambiguous - a wrong click in an
unattended run is worse than a loud miss.

Run:  python -m pytest LoOper/tests/test_web_geometry_fallback.py
"""

from player.web.actions import (
    _rect_iou,
    pick_geometry_candidate,
    predict_geometry_rect,
)

# The real recording (web_sequences/nothanks.json): a 95x32 button at 690,430
# on a 1360x607 viewport.
RECORDED_VP = {"x": 690, "y": 430, "w": 95, "h": 32, "vw": 1360, "vh": 607}


def test_iou_identical_box_is_one():
    assert _rect_iou((0, 0, 10, 10), (0, 0, 10, 10)) == 1.0


def test_iou_disjoint_is_zero():
    assert _rect_iou((0, 0, 10, 10), (50, 50, 10, 10)) == 0.0


def test_predict_scales_box_into_the_current_viewport():
    rect = predict_geometry_rect(RECORDED_VP, 1360, 739)
    assert rect is not None
    x, y, w, h = rect
    assert round(x, 1) == 690.0
    assert round(y, 1) == round(430 * 739 / 607, 1)
    assert round(w, 1) == 95.0
    assert round(h, 1) == round(32 * 739 / 607, 1)


def test_predict_without_viewport_size_keeps_the_box():
    rect = predict_geometry_rect({"x": 10, "y": 20, "w": 30, "h": 40}, 900, 700)
    assert rect == (10.0, 20.0, 30.0, 40.0)


def test_predict_rejects_boxless_record():
    assert predict_geometry_rect({"x": 10, "y": 20}, 900, 700) is None
    assert predict_geometry_rect(None, 900, 700) is None


def test_unique_candidate_is_chosen_whatever_its_text():
    predicted = predict_geometry_rect(RECORDED_VP, 1360, 607)
    # Same box, DIFFERENT copy: exactly what a re-rendered modal looks like.
    cand = {"gid": "lg1", "tag": "button", "x": 690, "y": 430, "w": 95, "h": 32,
            "text": "Done"}
    chosen, score = pick_geometry_candidate(predicted, [cand])
    assert chosen is cand
    assert score > 0.99


def test_ambiguous_candidates_are_refused():
    # Two half-covering boxes of similar strength: no way to tell which one the
    # record meant, so the action must fail instead of guessing.
    predicted = (0, 0, 200, 100)
    a = {"gid": "lg1", "tag": "button", "x": 0, "y": 0, "w": 130, "h": 100}
    b = {"gid": "lg2", "tag": "button", "x": 70, "y": 0, "w": 130, "h": 100}
    chosen, score = pick_geometry_candidate(predicted, [a, b])
    assert 0.35 <= score < 0.85
    assert chosen is None, "two similar boxes must not be guessed between"


def test_exact_box_wins_even_with_an_overlapping_twin():
    # A box match this exact IS the recorded element (a nested twin cannot beat
    # it), so the dominance margin does not veto it.
    predicted = predict_geometry_rect(RECORDED_VP, 1360, 607)
    a = {"gid": "lg1", "tag": "button", "x": 690, "y": 430, "w": 95, "h": 32}
    b = {"gid": "lg2", "tag": "button", "x": 700, "y": 436, "w": 95, "h": 32}
    chosen, _score = pick_geometry_candidate(predicted, [a, b])
    assert chosen is a


def test_weak_match_is_refused():
    predicted = predict_geometry_rect(RECORDED_VP, 1360, 607)
    far = {"gid": "lg1", "tag": "button", "x": 690, "y": 600, "w": 95, "h": 32}
    chosen, score = pick_geometry_candidate(predicted, [far])
    assert chosen is None
    assert score < 0.35


def test_clear_winner_beats_a_weak_runner_up():
    predicted = predict_geometry_rect(RECORDED_VP, 1360, 607)
    best = {"gid": "lg1", "tag": "button", "x": 690, "y": 430, "w": 95, "h": 32}
    weak = {"gid": "lg2", "tag": "button", "x": 690, "y": 470, "w": 95, "h": 32}
    chosen, _score = pick_geometry_candidate(predicted, [best, weak])
    assert chosen is best
