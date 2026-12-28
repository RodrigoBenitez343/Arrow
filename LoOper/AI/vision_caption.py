"""Caption a screen crop with the bundled LFM2.5-VL, for chain descriptions.

The canvas sentence for a visual condition used to name the FILE it looks for,
and a captured trigger is saved as ``trigger_<epoch_ms>.png`` — so every image
check read "checks that the image trigger_1763....png is on the screen".

The describer (``player/builder/describe.py``) stays model-free: it runs at
chain load and in agent sweeps, so a VLM call there would turn opening a chain
into seconds of subprocess spawning.  Instead the image is captioned ONCE, when
the author attaches it, and the text is stored on the node as
``image_caption``; the describer only reads that property.
"""

import base64
import json
import logging
import os
import re
import shutil
import tempfile

logger = logging.getLogger(__name__)

#: What to ask for.  A noun phrase that fits after "the image ..." in the
#: canvas sentence, so no greeting, no preamble, no trailing period.
PROMPT = (
    "Describe what this screenshot crop shows in one short sentence, for a "
    "step in a recorded workflow. Answer with the phrase only."
)

#: Model + projector, as named in the download manifest (AI/model_downloads.py).
_MODEL_ID = 'lfm_vision'
_MMPROJ_ID = 'lfm_mmproj'

#: Preamble the model likes to add ("This is a screenshot of ...").
_PREAMBLE = re.compile(
    r'^(?:this is|this image shows|this screenshot shows|the image shows|'
    r'the screenshot shows|it is|it shows)\s+'
    r'(?:an? |the )?(?:screenshot|image|photo|crop)?\s*(?:of\s+)?',
    re.IGNORECASE)

#: A leading article reads wrong once the caption is quoted in a sentence
#: ("the image \"a blue Apply button\" is on the screen").
_ARTICLE = re.compile(r'^(?:a|an)\s+', re.IGNORECASE)


def _manifest_path(model_id):
    """The on-disk path a manifest entry expects ('' when it is not listed)."""
    try:
        from .model_downloads import MODELS, _resolve_model_path
    except Exception:  # pragma: no cover - import shape only
        return ''
    for entry in MODELS:
        if entry.get('model_id') == model_id:
            return _resolve_model_path(entry.get('save_path') or '')
    return ''


def _sibling_mmproj(model_path):
    """The projector beside a model file ('' when the folder has none)."""
    folder = os.path.dirname(model_path or '')
    try:
        names = sorted(os.listdir(folder))
    except OSError:
        return ''
    for name in names:
        if name.lower().startswith('mmproj-') and name.lower().endswith('.gguf'):
            return os.path.join(folder, name)
    return ''


def model_paths():
    """(model, projector) for the bundled vision model; ('', '') if absent."""
    model = _manifest_path(_MODEL_ID)
    if not model or not os.path.isfile(model):
        return '', ''
    mmproj = _manifest_path(_MMPROJ_ID)
    if not mmproj or not os.path.isfile(mmproj):
        mmproj = _sibling_mmproj(model)
    return model, mmproj


def clean(text, limit=120):
    """The model's answer as one usable phrase ('' when it says nothing)."""
    text = ' '.join(str(text or '').split())
    text = text.strip(' "\'')
    text = _PREAMBLE.sub('', text).strip()
    text = _ARTICLE.sub('', text).strip()
    text = text.rstrip('.').strip(' "\'')
    if len(text) < 3:
        return ''
    return text[:limit]


def describe(image_path, timeout=120.0):
    """One phrase naming what *image_path* shows ('' when it cannot be read).

    A missing model or a failed run is logged and returns '' — the caller then
    keeps the check's sentence honest instead of inventing a caption.
    """
    path = str(image_path or '').strip()
    if not path or not os.path.isfile(path):
        return ''
    model, mmproj = model_paths()
    if not model:
        logger.warning(
            "Vision caption skipped: LFM2.5-VL is not installed under AI/models "
            "(see AI Settings > downloads). Condition descriptions will fall "
            "back to the image file name.")
        return ''
    try:
        from .llama_cpp_engine import LlamaCppEngine
        engine = LlamaCppEngine({'model_path': model, 'mmproj_path': mmproj})
        result = engine.generate_mtmd(
            PROMPT, path, max_tokens=48, temperature=0.2, timeout=timeout)
    except Exception as exc:
        logger.warning("Vision caption failed for %s: %s", path, exc)
        return ''
    if result.get('error'):
        logger.warning("Vision caption failed for %s: %s",
                       path, result.get('error'))
        return ''
    return clean(result.get('response'))


def caption_node(node, previous_path=None):
    """Write ``image_caption`` on a conditional node from its own image.

    Called when the author attaches an image (the builder's conditional
    dialog) AND by the Describe button, which re-describes everything and is
    therefore also the sweep that fills in the captions older chains never
    had.  A caption already on the node is kept, so pressing Describe twice
    does not run the model twice: the VLM only runs for a NEW image.

    *previous_path* is the path the node pointed at BEFORE the dialog rewrote
    it (``None``: trust what the node stores).  Returns True when the node
    changed.
    """
    try:
        path = str(node.get_property('image_path') or '').strip()
        caption = str(node.get_property('image_caption') or '').strip()
    except Exception:
        return False
    if not path:
        if not caption:
            return False
        node.set_property('image_caption', '')
        return True
    unchanged = previous_path is None or path == str(previous_path).strip()
    if caption and unchanged:
        return False
    fresh = describe(path)
    if not fresh and unchanged:
        # Nothing better came back: keep what the author already has.
        return False
    node.set_property('image_caption', fresh)
    return True


#: The action kinds whose replay is a PICTURE (a click matches its crop).
_CLICK_KINDS = ('click', 'double_click', 'right_click', 'dblclick')


def _crop_bytes(action, images, folder):
    """The PNG a recorded action replays, or b'' when it kept none.

    The recorder embeds it inline (``screenshot_data``); a save that deduped
    the pictures keeps it in the file's ``images`` map under
    ``screenshot_hash``; the earliest recordings only kept a path.
    """
    shot = action.get('screenshot_data')
    if not (isinstance(shot, str) and shot):
        digest = str(action.get('screenshot_hash') or '').strip()
        shot = images.get(digest) if digest and isinstance(images, dict) else ''
    if isinstance(shot, str) and shot.startswith('data:image'):
        try:
            return base64.b64decode(shot.split(',', 1)[1])
        except Exception:
            return b''
    name = action.get('screenshot')
    if isinstance(name, str) and name.lower().endswith('.png'):
        path = name if os.path.isabs(name) else os.path.join(folder, name)
        try:
            with open(path, 'rb') as handle:
                return handle.read()
        except OSError:
            return b''
    return b''


def caption_recording(path):
    """Caption the NAMELESS clicks of a desktop recording, in place.

    A recorded click replays the crop it kept, and when the element has no
    accessibility name the sentence could only say ``clicks at (1284, 61)`` —
    a coordinate, which tells the Builder nothing about what the step does.
    The crop does, so each nameless click gets the same one-line caption a
    visual condition gets, stored on the action as ``image_caption`` where
    ``player/builder/artifacts.py`` reads it.  A click the UIA/DOM layer can
    already name is left alone: the caption would say less than the name.

    Runs ONCE per picture, from the Describe button (which re-describes
    everything): an action that already carries a caption costs nothing, so a
    second sweep does not run the model again.  Returns how many actions were
    captioned; the file is rewritten only when that is non-zero.
    """
    target = str(path or '').strip()
    if not target or not os.path.isfile(target):
        return 0
    model, _projector = model_paths()
    if not model:
        logger.warning(
            "Recording captions skipped: LFM2.5-VL is not installed under "
            "AI/models (see AI Settings > downloads). Nameless recorded "
            "clicks stay as coordinates.")
        return 0
    try:
        with open(target, 'r', encoding='utf-8-sig') as handle:
            data = json.load(handle)
    except (OSError, ValueError) as exc:
        logger.warning("Recording captions skipped for %s: %s", target, exc)
        return 0
    if not isinstance(data, dict):
        return 0
    actions = [action for action in (data.get('actions') or [])
               if isinstance(action, dict)]
    images = data.get('images') if isinstance(data.get('images'), dict) else {}
    folder = os.path.dirname(os.path.abspath(target))
    work = tempfile.mkdtemp(prefix='looper_caption_')
    crop = os.path.join(work, 'crop.png')
    captioned = 0
    try:
        from player.builder import artifacts
    except ImportError:
        from LoOper.player.builder import artifacts
    try:
        for action in actions:
            kind = str(action.get('type') or '').strip().lower()
            if kind not in _CLICK_KINDS:
                continue
            if str(action.get('image_caption') or '').strip():
                continue
            if artifacts.has_name(action):
                continue
            raw = _crop_bytes(action, images, folder)
            if not raw:
                continue
            try:
                with open(crop, 'wb') as handle:
                    handle.write(raw)
            except OSError:
                continue
            caption = describe(crop)
            if caption:
                action['image_caption'] = caption
                captioned += 1
    finally:
        shutil.rmtree(work, ignore_errors=True)
    if not captioned:
        return 0
    try:
        with open(target, 'w', encoding='utf-8') as handle:
            json.dump(data, handle, indent=4)
    except OSError as exc:
        logger.warning("Recording captions could not be saved to %s: %s",
                       target, exc)
        return 0
    return captioned
