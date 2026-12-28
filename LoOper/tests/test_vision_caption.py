"""Tests for AI/vision_caption.py — the caption behind an image condition.

A captured trigger file is named ``trigger_<epoch_ms>.png``, so the canvas
sentence named a timestamp.  The caption is asked for ONCE (here) and stored on
the node; the describer only reads it (see test_builder_conditional_criteria).

Run:  python -m pytest LoOper/tests/test_vision_caption.py
"""

import os
import subprocess

import pytest

from AI import vision_caption


# --------------------------------------------------------------- the phrase

@pytest.mark.parametrize('raw, expect', [
    (' This is a screenshot of a blue Apply button. ', 'blue Apply button'),
    ('The image shows a white "o" in a blue circle.', 'white "o" in a blue circle'),
    ('A green check mark', 'green check mark'),
    ('It shows the LinkedIn logo', 'LinkedIn logo'),
    ('Apply button', 'Apply button'),
])
def test_clean_keeps_the_phrase_and_drops_the_preamble(raw, expect):
    assert vision_caption.clean(raw) == expect


@pytest.mark.parametrize('raw', ['', '   ', 'Q', '.', '?'])
def test_clean_drops_an_answer_that_names_nothing(raw):
    assert vision_caption.clean(raw) == ''


def test_clean_collapses_newlines_into_one_line():
    assert vision_caption.clean('blue\n\nApply\n button') == 'blue Apply button'


# --------------------------------------------------------------- the run

def test_describe_returns_empty_when_the_model_is_missing(tmp_path, monkeypatch):
    image = tmp_path / 'trigger_1763400000000.png'
    image.write_bytes(b'PNG')
    monkeypatch.setattr(vision_caption, 'model_paths', lambda: ('', ''))
    assert vision_caption.describe(str(image)) == ''


def test_describe_returns_empty_for_a_missing_image(monkeypatch):
    monkeypatch.setattr(vision_caption, 'model_paths',
                        lambda: ('m.gguf', 'mm.gguf'))
    assert vision_caption.describe(str('C:/nope/missing.png')) == ''


def test_describe_returns_the_cleaned_answer(tmp_path, monkeypatch):
    image = tmp_path / 'crop.png'
    image.write_bytes(b'PNG')
    monkeypatch.setattr(vision_caption, 'model_paths',
                        lambda: ('m.gguf', 'mm.gguf'))
    calls = []

    def fake_mtmd(self, prompt, image_path, **kwargs):
        calls.append((prompt, image_path, kwargs))
        return {'response': ' This is a screenshot of a blue Apply button. ',
                'done': True}

    monkeypatch.setattr('AI.llama_cpp_engine.LlamaCppEngine.generate_mtmd',
                        fake_mtmd)
    assert vision_caption.describe(str(image)) == 'blue Apply button'
    assert calls and calls[0][1] == str(image)
    assert 'phrase only' in calls[0][0], 'ask for a phrase, not a paragraph'


def test_describe_returns_empty_when_the_run_fails(tmp_path, monkeypatch):
    image = tmp_path / 'crop.png'
    image.write_bytes(b'PNG')
    monkeypatch.setattr(vision_caption, 'model_paths',
                        lambda: ('m.gguf', 'mm.gguf'))

    def boom(*a, **k):
        raise subprocess.SubprocessError('cli died')

    monkeypatch.setattr('AI.llama_cpp_engine.LlamaCppEngine.generate_mtmd', boom)
    assert vision_caption.describe(str(image)) == ''


def test_model_paths_look_for_an_installed_vision_model():
    model, mmproj = vision_caption.model_paths()
    if not model:
        pytest.skip('LFM2.5-VL is not installed in AI/models on this machine')
    assert os.path.isfile(model)
    assert mmproj and os.path.isfile(mmproj)


# ------------------------------------------------------- the node sweep

class _Node:
    """A conditional node as the sweep sees it (the two properties only)."""

    def __init__(self, image_path='', image_caption=''):
        self.props = {'image_path': image_path, 'image_caption': image_caption}

    def get_property(self, name):
        return self.props.get(name, '')

    def set_property(self, name, value):
        self.props[name] = value


def _calls(monkeypatch, answer='blue Apply button'):
    """Record every vision run (and answer with *answer*)."""
    seen = []

    def fake_describe(path, timeout=120.0):
        seen.append(path)
        return answer

    monkeypatch.setattr(vision_caption, 'describe', fake_describe)
    return seen


def test_caption_node_names_a_capture_once(monkeypatch, tmp_path):
    image = tmp_path / 'trigger_1.png'
    image.write_bytes(b'PNG')
    seen = _calls(monkeypatch)
    node = _Node(str(image))

    assert vision_caption.caption_node(node) is True
    assert node.get_property('image_caption') == 'blue Apply button'
    assert len(seen) == 1
    # The Describe button re-runs the whole sweep: a captioned node is free.
    assert vision_caption.caption_node(node) is False
    assert len(seen) == 1


def test_caption_node_keeps_a_caption_while_the_image_is_the_same(monkeypatch):
    seen = _calls(monkeypatch, 'something else')
    node = _Node(r'C:\shots\trigger_1.png', 'blue Apply button')
    assert vision_caption.caption_node(node,
                                       previous_path=r'C:\shots\trigger_1.png') is False
    assert node.get_property('image_caption') == 'blue Apply button'
    assert not seen


def test_caption_node_recaptions_a_replaced_image(monkeypatch):
    _calls(monkeypatch, 'red Close button')
    node = _Node(r'C:\shots\trigger_2.png', 'blue Apply button')
    assert vision_caption.caption_node(node,
                                       previous_path=r'C:\shots\trigger_1.png') is True
    assert node.get_property('image_caption') == 'red Close button'


def test_caption_node_clears_the_caption_when_the_image_is_removed(monkeypatch):
    seen = _calls(monkeypatch)
    node = _Node('', 'blue Apply button')
    assert vision_caption.caption_node(node) is True
    assert node.get_property('image_caption') == ''
    assert not seen, 'no image, no vision run'


def test_caption_node_drops_a_stale_caption_when_a_new_image_goes_uncaptioned(
        monkeypatch):
    """A replaced image must not keep the OLD picture's caption."""
    _calls(monkeypatch, '')
    node = _Node(r'C:\shots\trigger_2.png', 'blue Apply button')
    assert vision_caption.caption_node(node,
                                       previous_path=r'C:\shots\trigger_1.png') is True
    assert node.get_property('image_caption') == ''


def test_caption_node_ignores_a_node_without_the_properties():
    class Other:
        pass

    assert vision_caption.caption_node(Other()) is False


# --------------------------------------------------- the recording sweep

DATA_URI = 'data:image/png;base64,' + 'iVBORw0KGgo='


def _desktop(path, actions):
    import json

    with open(path, 'w', encoding='utf-8') as handle:
        json.dump({'metadata': {'total_actions': len(actions)},
                   'actions': actions}, handle, indent=4)
    return str(path)


def _recording_calls(monkeypatch, answer='red square with a white X'):
    monkeypatch.setattr(vision_caption, 'model_paths',
                        lambda: ('m.gguf', 'mm.gguf'))
    return _calls(monkeypatch, answer)


def test_caption_recording_names_the_clicks_uia_could_not(tmp_path, monkeypatch):
    """A nameless click's crop IS what it clicks; a coordinate says nothing."""
    seen = _recording_calls(monkeypatch)
    path = _desktop(tmp_path / 'clicks.json', [
        {'type': 'click', 'coordinates': {'x': 1284, 'y': 61},
         'screenshot_data': DATA_URI},
    ])

    assert vision_caption.caption_recording(path) == 1
    assert len(seen) == 1
    import json
    stored = json.load(open(path, encoding='utf-8'))['actions'][0]
    assert stored['image_caption'] == 'red square with a white X'
    # The Describe button re-runs the sweep: a captioned click is free.
    assert vision_caption.caption_recording(path) == 0
    assert len(seen) == 1


def test_caption_recording_leaves_a_named_click_alone(tmp_path, monkeypatch):
    """UIA already says more than a caption of the same crop would."""
    seen = _recording_calls(monkeypatch)
    path = _desktop(tmp_path / 'named.json', [
        {'type': 'click', 'coordinates': {'x': 10, 'y': 10},
         'screenshot_data': DATA_URI,
         'element': {'name': 'Address and search bar'}},
    ])

    assert vision_caption.caption_recording(path) == 0
    assert not seen, 'no name needed, no vision run'


def test_caption_recording_needs_an_image_to_caption(tmp_path, monkeypatch):
    seen = _recording_calls(monkeypatch)
    path = _desktop(tmp_path / 'bare.json', [
        {'type': 'click', 'coordinates': {'x': 10, 'y': 10}},
        {'type': 'scroll', 'scroll': {'total_delta': -120}},
    ])

    assert vision_caption.caption_recording(path) == 0
    assert not seen


def test_caption_recording_keeps_a_caption_it_cannot_improve(tmp_path,
                                                            monkeypatch):
    """An empty answer must not erase the phrase already on the action."""
    _recording_calls(monkeypatch, '')
    path = _desktop(tmp_path / 'kept.json', [
        {'type': 'click', 'coordinates': {'x': 10, 'y': 10},
         'screenshot_data': DATA_URI,
         'image_caption': 'blue Apply button'},
    ])

    assert vision_caption.caption_recording(path) == 0
    import json
    stored = json.load(open(path, encoding='utf-8'))['actions'][0]
    assert stored['image_caption'] == 'blue Apply button'


def test_caption_recording_skips_everything_without_the_model(tmp_path,
                                                            monkeypatch):
    monkeypatch.setattr(vision_caption, 'model_paths', lambda: ('', ''))
    seen = _calls(monkeypatch)
    path = _desktop(tmp_path / 'nobuild.json', [
        {'type': 'click', 'coordinates': {'x': 1, 'y': 2},
         'screenshot_data': DATA_URI},
    ])

    assert vision_caption.caption_recording(path) == 0
    assert not seen

