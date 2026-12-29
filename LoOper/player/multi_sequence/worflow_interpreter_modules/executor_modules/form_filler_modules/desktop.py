"""Desktop substrate: Windows UI Automation reads the form, the field loop fills it.

The desktop twin of the web DOM scan.  UIA reports every fillable control of a
window with its accessible NAME, its AutomationId (the page's own input id), its
bounding box and the value it already holds - so a desktop field carries the
same ``label`` / ``kind`` / ``current`` the web scan produces, and every write is
a plain click on the control's own box.

Three control families, one write rail each:

* ``text``   - an editable Edit: click, clear, type; ValuePattern reads it back;
* ``choice`` - a list-backed control (ComboBox, or a hidden / read-only
  react-select input): click to OPEN it, diff the UIA tree for the option rows
  that appeared, commit the named option through SelectionItemPattern when its
  row exposes it (else click its box), then read the value the control now
  displays.  Dismissal is KEYLESS - ExpandCollapsePattern.Collapse(), else a
  guarded re-click of the anchor - because a synthetic ESC trips this app's own
  keyboard monitor and aborts the run that sent it (live 2026-12-28); this is
  the desktop twin of the web rail's blur() popup close.  A RADIO group is the
  same rail with its options already on screen;
* ``switch`` - a CheckBox: TogglePattern says whether it is on, the answer says
  whether it should be, one click settles the difference.

Why not vision as the PRIMARY rail: LFM2.5-VL-450M reads a form screenshot's
LABELS correctly but returns the SAME box for every field (probed on a synthetic
form: five fields, one shared box), and LocateAnything costs ~90 s per field
through the mtmd-cli fallback because the gateway answers it with an empty
response.  UIA is exact, instant, needs neither - and it reports a react-select's
option list (probed: four options with boxes) which a pixel model could not
ground.  A budgeted LAST RESORT remains for a list UIA cannot see at all (a
canvas-drawn option list): one grounded screenshot + an OCR pass per field,
hard-capped - see ``_ff_visual_options_fallback``.

ponytail: an app that draws its form on a canvas (no UIA tree) still yields no
fields - the VLM + grounding path would have to come back for that.
"""

import logging
import os
import re
import time

from .common import (
    _ff_option_exact,
    _ff_option_match,
    log_block,
    log_table,
    logger,
)

# UIA property ids / control types / tree scopes / pattern ids (standard
# constants, hardcoded so the node never depends on comtypes' generated module
# at import time).
_CTRL_TYPE_PROP = 30003
_EDIT = 50004
_COMBO = 50003
_RADIO = 50013
_CHECK = 50002
_TEXT = 50020
_LIST_ITEM = 50007
_MENU_ITEM = 50011
_DOCUMENT = 50030
_WINDOW = 50032
_SCOPE_CHILDREN = 2
_SCOPE_DESCENDANTS = 4
_VALUE_PATTERN = 10002
_TOGGLE_PATTERN = 10015
# Pattern ids verified against the comtypes UIAutomationClient typelib
# (UIA_SelectionItemPatternId / UIA_ExpandCollapsePatternId; ExpandCollapseState
# Collapsed=0, Expanded=1).  Hardcoded like the ids above so the node never
# depends on the generated module at import time.
_SELECTION_ITEM_PATTERN = 10010
_EXPAND_COLLAPSE_PATTERN = 10005
_EXPANDED = 1
# Scroll ids, verified against the same typelib (UIA_ScrollPatternId /
# UIA_ScrollItemPatternId).  SetScrollPercent takes 0-100 doubles; a negative
# Current*ScrollPercent means "not reported".
_SCROLL_PATTERN = 10004
_SCROLL_ITEM_PATTERN = 10017

# A top-level window smaller than this is a palette/tooltip, not a form.
_MIN_WINDOW_W = 300
_MIN_WINDOW_H = 200

# A control narrower than this is a widget's HIDDEN input (a react-select /
# typeahead dummy): it takes no free text, it opens a list.
_HIDDEN_INPUT_W = 40

_OPEN_TIMEOUT_S = 2.0     # an option list must appear within this
_OPTION_GAP_PX = 6        # an option row starts at/below the control's top

# The budgeted visual last resort (F) for a list UIA cannot see: a hard ceiling
# for the WHOLE pass (grounding + OCR), the app's API gateway and the same
# LocateAnything model the Handle node grounds with (handle_ops).
_VISUAL_BUDGET_S = 25.0
_VISUAL_GATEWAY_URL = "http://127.0.0.1:8000"
_VISUAL_LOCATE_MODEL = "LocateAnything-3B-Q8_0.gguf"

# The below-the-fold sweep: one viewport of content per step, capped by steps
# AND budget so a runaway page cannot stall the node.
_SWEEP_MAX_STEPS = 12
_SWEEP_SETTLE_S = 0.3      # let the re-render finish before the next scan
_SWEEP_BUDGET_S = 30.0

# A browser announces state changes to screen readers inside the SAME tree
# ('option Pasaporte, selected.' / '... 4 results available.').  Such a line is
# not an option and must never be listed or picked.
_ANNOUNCEMENT_RE = re.compile(
    r"^(option|radio|checkbox|item)\b.*\b(selected|focused|checked|available)\b",
    re.IGNORECASE)


# ---------------------------------------------------------------- row shape
# An option row is ``(name, rect[, control_type[, element]])`` - the type lets
# the diff tell a real ListItem/MenuItem row from a TEXT reflow/announcement,
# and the element lets the write rail commit it through SelectionItemPattern.
# Legacy 2-tuples (name, rect) stay readable so callers and tests keep working.

def _ff_row_name(row):
    return str(row[0] or "")


def _ff_row_rect(row):
    return row[1] or []


def _ff_row_ctype(row):
    return int(row[2]) if len(row) > 2 else _TEXT


def _ff_row_element(row):
    return row[3] if len(row) > 3 else None


def _ff_esc_suppression(seconds=0.5):
    """Context manager: briefly ignore ESC around synthetic input (G).

    Belt-and-braces over the filler's own keystroke-free dismissal: when some
    future rail DOES inject a key, the app's keyboard monitor must not read its
    own injection as a user abort.  A no-op when the monitor is unreachable.
    """
    import contextlib
    get_monitor = None
    try:  # LoOper/ on sys.path: the app and the test suite both run that way
        from player.keyboard_monitor import get_keyboard_monitor as get_monitor
    except ImportError:
        try:
            from LoOper.player.keyboard_monitor import (
                get_keyboard_monitor as get_monitor)
        except ImportError:
            get_monitor = None
    if get_monitor is None:
        return contextlib.nullcontext()
    try:
        return get_monitor().suppress_esc(seconds)
    except Exception:
        return contextlib.nullcontext()


def _ff_uia():
    """A UI Automation client for this thread (platform gate), or None."""
    try:  # LoOper/ on sys.path: the app and the test suite both run that way
        from platform_gate import uia, uia_available
    except ImportError:  # imported as LoOper.*
        from LoOper.platform_gate import uia, uia_available

    if not uia_available():
        logger.error(
            "[FORM] desktop form filling needs UI Automation, which this "
            "platform does not provide - use the vision path instead.")
        return None
    return uia()


def _ff_types():
    """The generated COM typelib module (for QueryInterface casts).

    Windows only: the AT-SPI adapter exposes the same pattern attributes
    without a typelib, so casts become no-ops there.
    """
    try:  # LoOper/ on sys.path: the app and the test suite both run that way
        from platform_gate import IS_WINDOWS
    except ImportError:  # imported as LoOper.*
        from LoOper.platform_gate import IS_WINDOWS

    if not IS_WINDOWS:
        return None
    from comtypes.gen import UIAutomationClient
    return UIAutomationClient


def _ff_cast(pattern, interface_name):
    """QueryInterface a UIA pattern; the AT-SPI twin is returned as-is."""
    types = _ff_types()
    if types is None:
        return pattern
    return pattern.QueryInterface(getattr(types, interface_name))


def _ff_rect(element):
    """Element box (l, t, r, b) in screen pixels, or None."""
    try:
        r = element.CurrentBoundingRectangle
        return (int(r.left), int(r.top), int(r.right), int(r.bottom))
    except Exception:
        return None


def _ff_prop(element, attr):
    """A UIA ``Current*`` string property, or "" when the provider throws."""
    try:
        return str(getattr(element, attr) or "").strip()
    except Exception:
        return ""


def _ff_area(rect):
    if not rect:
        return 0
    return max(0, rect[2] - rect[0]) * max(0, rect[3] - rect[1])


def _ff_center(rect):
    return ((rect[0] + rect[2]) // 2, (rect[1] + rect[3]) // 2)


def _ff_inside(inner, outer, tolerance=0):
    return (inner[0] >= outer[0] - tolerance
            and inner[1] >= outer[1] - tolerance
            and inner[2] <= outer[2] + tolerance
            and inner[3] <= outer[3] + tolerance)


def _ff_find(scope, uia, *control_types):
    """Descendant elements of the given control types ([] on failure)."""
    try:
        condition = None
        for kind in control_types:
            piece = uia.CreatePropertyCondition(_CTRL_TYPE_PROP, kind)
            condition = piece if condition is None else uia.CreateOrCondition(
                condition, piece)
        found = scope.FindAll(_SCOPE_DESCENDANTS, condition)
    except Exception:
        return []
    return [found.GetElement(i) for i in range(0 if found is None else found.Length)]


def _ff_visible(element, min_w=2, min_h=2):
    """Element box when it is on screen and not degenerate, else None."""
    try:
        if element.CurrentIsOffscreen:
            return None
    except Exception:
        pass
    rect = _ff_rect(element)
    if not rect or rect[2] - rect[0] < min_w or rect[3] - rect[1] < min_h:
        return None
    return rect


def _ff_value(element):
    """An Edit's value via ValuePattern, or None when it has no such pattern."""
    try:
        pattern = _ff_cast(element.GetCurrentPattern(_VALUE_PATTERN),
                           "IUIAutomationValuePattern")
        return str(pattern.CurrentValue or "")
    except Exception:
        return None


def _ff_read_only(element):
    """ValuePattern.IsReadOnly, or False when the control has no value pattern."""
    try:
        pattern = _ff_cast(element.GetCurrentPattern(_VALUE_PATTERN),
                           "IUIAutomationValuePattern")
        return bool(pattern.CurrentIsReadOnly)
    except Exception:
        return False


def _ff_toggle(element):
    """A CheckBox's state: True (on), False (off), None (unreadable)."""
    try:
        pattern = _ff_cast(element.GetCurrentPattern(_TOGGLE_PATTERN),
                           "IUIAutomationTogglePattern")
        return int(pattern.CurrentToggleState) == 1
    except Exception:
        return None


def _ff_parent_rect(uia, element, window_rect):
    """The nearest ancestor box that is a usable click area, else None.

    A hidden widget input is a few px wide and cannot be clicked reliably;
    clicking its PARENT (the painted control around it) is what a user does.
    """
    try:
        walker = uia.ControlViewWalker
    except Exception:
        return None
    node = element
    for _ in range(3):
        try:
            node = walker.GetParentElement(node)
        except Exception:
            return None
        if node is None:
            return None
        rect = _ff_visible(node)
        if not rect:
            continue
        if window_rect and not _ff_inside(rect, window_rect, 8):
            return None
        if (rect[2] - rect[0]) >= 60 and (rect[3] - rect[1]) >= 18:
            return rect
    return None


def _ff_placeholder_like(text):
    """A prompt value ('Seleccione una opción', 'Select...') is not an answer."""
    t = str(text or "").strip().lower().strip(".:*")
    if not t:
        return True
    return (t in ("select", "select...", "choose", "choose...", "-", "--",
                  "n/a", "na")
            or t.startswith(("select an", "select a", "seleccione", "selecciona",
                             "elige", "escoger", "choose", "please select")))


def _ff_visible_texts(uia, scope):
    """Visible TEXT rows of *scope* as ``[(name, rect)]``."""
    rows = []
    for element in _ff_find(scope, uia, _TEXT):
        rect = _ff_visible(element)
        if not rect:
            continue
        name = _ff_prop(element, "CurrentName")
        if name:
            # Full name, never truncated: the evaluation needs the option's
            # whole text (a long option's answer can sit past any fixed cut).
            rows.append((name, rect))
    return rows


def _ff_option_texts(uia, scope):
    """Visible option-ish rows of *scope* as ``[(name, rect, ctype, element)]``.

    A react-select renders its rows as ARIA options; Chromium exposes those as
    TEXT nodes (probed), a native popup as ListItem/MenuItem - all three are
    read, and the caller diffs them against what was there before the click.
    The control type travels with the row (the diff spares ListItem/MenuItem
    rows from the below-the-control geometry rule - a drop-up list opens ABOVE
    the control), and the element lets the write rail Select() the row without
    a pixel click.
    """
    rows = []
    for element in _ff_find(scope, uia, _TEXT, _LIST_ITEM, _MENU_ITEM):
        rect = _ff_visible(element, 8, 8)
        if not rect:
            continue
        name = _ff_prop(element, "CurrentName")
        if name:
            # Full name, never truncated: the evaluation needs the option's
            # whole text (a long option's answer can sit past any fixed cut).
            try:
                ctype = int(element.CurrentControlType)
            except Exception:
                ctype = _TEXT
            rows.append((name, rect, ctype, element))
    return rows


def _ff_new_options(before, after, control_rect, ignore_geometry=False):
    """The option rows that appeared after the control was opened.

    Two filters separate the list from the screen-reader ANNOUNCEMENTS a
    browser emits on the same keystroke ('option Pasaporte focused, 1 of 4.
    4 results available.'):

    * the announcement/placeholder regexes - type-agnostic;
    * geometry - a plain TEXT row counts only at/below the control's top
      (announcements and page reflow sit ABOVE it).  ListItem/MenuItem rows
      are option rows WHATEVER their position, so a list that opens upward
      (a drop-up) is read like any other - the geometry rule spares them (D).

    ``ignore_geometry`` is the attempt-parity probe (E): 'did ANYTHING new
    appear' - asked before a retry click that would toggle an already-open
    list shut.  Accepted rows pass through in their original shape
    (2/3/4-tuples), so legacy callers and tests keep working.
    """
    seen = {_ff_row_name(r) for r in before}
    top = (control_rect or (0, 0, 0, 0))[1] - _OPTION_GAP_PX
    out = []
    for row in after:
        name = _ff_row_name(row)
        if name in seen:
            continue
        if (_ff_placeholder_like(name) or _ANNOUNCEMENT_RE.match(name)
                or "results available" in name.lower()):
            continue
        if (not ignore_geometry and _ff_row_ctype(row) == _TEXT
                and _ff_row_rect(row)[3] <= top):
            continue
        out.append(row)
    return out


def _ff_visual_ground(prompt, image_b64, timeout, img_w, img_h):
    """One LocateAnything grounding pass through the app's API gateway (F).

    Mirrors HandleMixin._call_llamacpp_api's payload (same gateway, same
    LocateAnything model, the Qwen2.5-VL ground_gui template in *prompt*) and
    parses the <ref>/<box> special tokens with the shared parser.  Returns the
    grounded CENTER in the image's pixel space, or None.  Never raises.
    """
    try:
        import requests
        from ..handle_ops import parse_locate_anything_output
        payload = {
            "model": _VISUAL_LOCATE_MODEL,
            "prompt": prompt,
            "system": "",
            "temperature": 0.1,
            "max_tokens": 256,
            "stream": False,
            "use_llamacpp": True,
            "gpu_layers": 0,
            "threads": -1,
            "context_size": 0,
            "kv_type": "",
            "images": [image_b64],
        }
        resp = requests.post(_VISUAL_GATEWAY_URL + "/llamacpp/generate",
                             json=payload, timeout=timeout)
        if resp.status_code != 200:
            logger.debug("[FORM] visual grounding: gateway answered %s",
                         resp.status_code)
            return None
        text = str((resp.json() or {}).get("response") or "")
        if not text.strip():
            return None
        return parse_locate_anything_output(text, img_w, img_h)
    except Exception as exc:
        logger.debug("[FORM] visual grounding failed: %s", exc)
        return None


def _ff_row_text(uia, scope, rect):
    """The value painted INSIDE a control's row, '' when it shows none.

    Only the row band counts (the text's top inside the control's vertical
    extent) and only text starting at the control's left edge: that separates
    the committed VALUE from the field's LABEL, which sits directly above it.
    A react-select paints the value across the whole widget while its hidden
    input stays 3 px wide (probed: 'No especificado' at x=364 for an input at
    x=364..367), which is why a strict inside-the-control test finds nothing.
    """
    for name, box in _ff_visible_texts(uia, scope):
        if _ff_placeholder_like(name) or _ANNOUNCEMENT_RE.match(name):
            continue
        if (box[1] >= rect[1] - 8 and box[3] <= rect[3] + 8
                and rect[0] - 10 <= box[0] <= rect[2] + 10):
            return name
    return ""


def _ff_label_above(texts, rect):
    """The question a bare group of controls belongs to (the text above it)."""
    best = None
    for name, box in texts:
        if box[3] <= rect[1] and box[1] >= rect[1] - 70:
            if box[0] < rect[2] and box[2] > rect[0]:       # same column
                if best is None or box[3] > best[1][3]:
                    best = (name, box)
    return best[0] if best else ""


def _ff_control_fields(uia, scope):
    """Every fillable control of *scope* as the field dicts the node fills."""
    fields = []
    radios = {}
    for control in _ff_find(scope, uia, _EDIT, _COMBO, _CHECK, _RADIO):
        rect = _ff_visible(control)
        if not rect:
            continue
        try:
            ctype = int(control.CurrentControlType)
        except Exception:
            ctype = _EDIT
        name = _ff_prop(control, "CurrentName")
        automation_id = _ff_prop(control, "CurrentAutomationId")
        # A RADIO belongs to its GROUP, not to itself: the model answers the
        # question once, and each option is one of its choices.
        if ctype == _RADIO:
            try:
                parent = uia.ControlViewWalker.GetParentElement(control)
                key = tuple(int(v) for v in parent.GetRuntimeId())
            except Exception:
                key = ("radio", rect[0] // 60, rect[1] // 60)
            group = radios.get(key)
            if group is None:
                radios[key] = group = {"rect": rect, "options": []}
            group["options"].append((name or "option %d" % len(group["options"]),
                                     rect))
            group["rect"] = (min(group["rect"][0], rect[0]),
                             min(group["rect"][1], rect[1]),
                             max(group["rect"][2], rect[2]),
                             max(group["rect"][3], rect[3]))
            continue
        label = name or _ff_prop(control, "CurrentHelpText") or automation_id
        if not label:
            continue
        current = _ff_value(control)
        if ctype == _CHECK:
            kind = "switch"
            state = _ff_toggle(control)
            current = "" if state is None else ("on" if state else "off")
        elif (ctype == _COMBO or (rect[2] - rect[0]) < _HIDDEN_INPUT_W
                or _ff_read_only(control)):
            # A read-only / hidden input cannot take typed text: the widget
            # around it is a LIST, and its value is the text it displays.
            kind = "choice"
            anchor = (_ff_parent_rect(uia, control, _ff_rect(scope)) or rect)
            current = (_ff_row_text(uia, scope, anchor)
                       or _ff_row_text(uia, scope, rect)
                       or (current or ""))
        else:
            kind = "text"
        fields.append({
            "id": automation_id or "uia_%d" % len(fields),
            "label": label,
            "placeholder": _ff_prop(control, "CurrentHelpText"),
            "tag": "input",
            "kind": kind,
            "box": list(rect),
            "x": _ff_center(rect)[0],
            "y": _ff_center(rect)[1],
            "current": current or "",
        })
    if radios:
        texts = _ff_visible_texts(uia, scope)
        for index, group in enumerate(radios.values()):
            label = _ff_label_above(texts, group["rect"])
            if not label:
                logger.warning("[FORM] radio group at %s has no label - skipped",
                               group["rect"])
                continue
            fields.append({
                "id": "radio_%d" % index,
                "label": label,
                "tag": "input",
                "kind": "choice",
                "box": list(group["rect"]),
                "options": [name for name, _rect in group["options"]],
                "option_boxes": {name: list(rect)
                                 for name, rect in group["options"]},
                "current": "",
            })
    # Reading order: top-to-bottom, left-to-right, like the page shows them.
    fields.sort(key=lambda f: (f["box"][1] // 20, f["box"][0]))
    return fields


def _ff_window_fields(uia, window):
    """``(fields, has_document)`` for one top-level window.

    Scoped to the window's largest DOCUMENT when it has one: a browser/Electron
    window exposes its toolbar (the address bar is an Edit control too) next to
    the page, and only the page's controls are form fields.
    """
    documents = _ff_find(window, uia, _DOCUMENT)
    scope = (max(documents, key=lambda d: _ff_area(_ff_rect(d)))
             if documents else window)
    return _ff_control_fields(uia, scope), bool(documents)


def _ff_windows(uia):
    """Visible, own-process-excluded top-level windows as UIA elements."""
    try:
        root = uia.GetRootElement()
        found = root.FindAll(
            _SCOPE_CHILDREN,
            uia.CreatePropertyCondition(_CTRL_TYPE_PROP, _WINDOW),
        )
    except Exception as exc:
        logger.error("[FORM] UIA window scan failed: %s", exc)
        return []
    own_pid = os.getpid()
    windows = []
    for i in range(0 if found is None else found.Length):
        window = found.GetElement(i)
        if not _ff_prop(window, "CurrentName"):
            continue
        rect = _ff_rect(window)
        if (_ff_area(rect) < _MIN_WINDOW_W * _MIN_WINDOW_H
                or (rect[2] - rect[0]) < _MIN_WINDOW_W
                or (rect[3] - rect[1]) < _MIN_WINDOW_H):
            continue
        try:
            if window.CurrentIsOffscreen or int(window.CurrentProcessId) == own_pid:
                continue
        except Exception:
            pass
        windows.append(window)
    return windows


def _ff_pick_fields(candidates):
    """The ``(has_document, fields, window, title)`` candidate holding the form.

    A window exposing a DOCUMENT (browser, Electron, WinUI) beats one that does
    not - a form lives in a document, while an app shell's stray Edit boxes (a
    terminal, a shell column header) are not a form - and inside that pool the
    MOST fillable fields wins.  Ties keep the first candidate, i.e. UIA's
    z-order (topmost).  None when no window holds a field.
    """
    pool = ([c for c in candidates if c[0] and c[1]]
            or [c for c in candidates if c[1]])
    if not pool:
        return None
    return max(pool, key=lambda c: len(c[1]))


def _ff_activate(window):
    """Bring *window* to the front; True when it now owns the foreground.

    A click lands on whatever is TOPMOST, so a write into a window that is not
    in front types into another application.  The platform gate's
    force_foreground handles the Win32 foreground lock (ALT tap) and the EWMH
    activate request on X11.
    """
    try:
        hwnd = int(window.CurrentNativeWindowHandle)
    except Exception:
        return False
    if not hwnd:
        return False
    try:  # LoOper/ on sys.path: the app and the test suite both run that way
        from platform_gate import active_window, force_foreground
    except ImportError:  # imported as LoOper.*
        from LoOper.platform_gate import active_window, force_foreground
    try:
        force_foreground(hwnd)
        time.sleep(0.2)
        info = active_window()
        return bool(info and int(info["handle"]) == hwnd)
    except Exception as exc:
        logger.warning("[FORM] could not activate the target window: %s", exc)
        return False


def _ff_truthy(text):
    """Does the answer mean YES? (a toggle's answer is yes/no, never a value)"""
    t = str(text or "").strip().lower()
    if not t:
        return False
    if t.startswith(("no", "false", "nope", "nunca", "never", "off", "n/a")):
        return False
    return t.startswith(("yes", "true", "si", "sí", "y", "1", "on", "x",
                        "acepto", "accept", "agree", "check"))


def _ff_field_identity(field):
    """Dedup key of a field across sweep viewports: its REAL automation id,
    else label+kind.  The positional 'uia_N' ids are per-scan (a second
    viewport re-numbers them), so they cannot identify a field across scans;
    two genuinely different questions sharing one label collapse - the same
    limitation ``_ff_desktop_control``'s name matching already has."""
    fid = str(field.get("id") or "")
    if fid and not fid.startswith("uia_"):
        return ("id", fid)
    return ("lbl", str(field.get("label") or "").strip().lower(),
            str(field.get("kind") or ""))


def _ff_merge_swept(base, scanned):
    """``base`` first (the form's reading order), then the scanned fields it
    has not seen yet - a control found in two viewports is merged, not
    duplicated."""
    known = {_ff_field_identity(f) for f in base}
    merged = list(base)
    for field in scanned:
        ident = _ff_field_identity(field)
        if ident in known:
            continue
        known.add(ident)
        merged.append(field)
    return merged


class FormFillerDesktopMixin:
    """Desktop substrate: UIA field harvest + the Handle actuator."""

    def _ff_desktop_state(self):
        """This pass's picked window/scope (a UIA element cannot be rebuilt
        from a serialized field, so it is kept instead of re-scanned)."""
        if getattr(self, "_ff_desktop", None) is None:
            self._ff_desktop = {"uia": None, "window": None, "scope": None,
                                "title": ""}
        state = self._ff_desktop
        if state.get("uia") is None:
            state["uia"] = _ff_uia()
        if state.get("window") is None:
            self._ff_desktop_pick(state)
        return state

    def _ff_desktop_pick(self, state):
        """Choose the window that holds the form and remember its scope."""
        uia = state["uia"]
        if uia is None:
            state["fields"] = []
            return []
        candidates = []
        for window in _ff_windows(uia):
            fields, has_document = _ff_window_fields(uia, window)
            candidates.append((has_document, fields, window,
                               _ff_prop(window, "CurrentName")))
        log_table(logger, logging.INFO, "Form Windows",
                  [("Window", "%s  (%d field(s)%s)" % (
                      title[:90], len(fields), ", page" if has_doc else ""))
                   for has_doc, fields, _win, title in candidates]
                  or [("Window", "(none)")])
        picked = _ff_pick_fields(candidates)
        if picked is None:
            state["fields"] = []
            return []
        _has_doc, fields, window, title = picked
        documents = _ff_find(window, uia, _DOCUMENT)
        state["window"] = window
        state["title"] = title
        state["scope"] = (max(documents, key=lambda d: _ff_area(_ff_rect(d)))
                          if documents else window)
        state["fields"] = fields
        return fields

    # ------------------------------------------------- below-the-fold sweep

    @staticmethod
    def _ff_scroll_pattern(element):
        """The element's ScrollPattern, or None (no element / no pattern)."""
        if element is None:
            return None
        try:
            return _ff_cast(element.GetCurrentPattern(_SCROLL_PATTERN),
                            "IUIAutomationScrollPattern")
        except Exception:
            return None

    @staticmethod
    def _ff_on_screen(element):
        try:
            if bool(element.CurrentIsOffscreen):
                return False
        except Exception:
            return True
        return _ff_visible(element) is not None

    def _ff_sweep_below_fold(self, state, fields, stop_flag=None):
        """Merge in the fields the first viewport hides below the fold.

        UIA keeps the WHOLE document tree, but the enumeration only sees the
        viewport (``_ff_visible`` drops off-screen controls), so a form taller
        than its window used to be filled 'all in sight' while every
        below-the-fold field stayed empty.  After the window pick, scroll the
        form's scrollable scope one viewport per step and merge the fresh
        scans (``_ff_merge_swept``), until the position pins at the bottom or
        the step/budget caps hit; the original scroll position is restored
        afterwards (best effort).  No ScrollPattern -> today's viewport-only
        behaviour.
        """
        uia = state.get("uia")
        scope = state.get("scope")
        if uia is None or scope is None or not fields:
            return fields
        scroll = (self._ff_scroll_pattern(scope)
                  or self._ff_scroll_pattern(state.get("window")))
        if scroll is None:
            return fields
        try:
            if not bool(scroll.CurrentVerticallyScrollable):
                return fields
            view = float(scroll.CurrentVerticalViewSize or 0.0)
            if not (0.0 < view < 100.0):
                return fields          # the whole form already fits in view
            # One viewport of CONTENT is this much of the scrollable RANGE
            # (range = content - viewport): view/(100-view) per cent.
            step = max(5.0, view * 100.0 / max(1.0, 100.0 - view))
            v0 = float(scroll.CurrentVerticalScrollPercent)
            h0 = float(scroll.CurrentHorizontalScrollPercent)
            merged = list(fields)
            deadline = time.time() + _SWEEP_BUDGET_S
            for _step in range(_SWEEP_MAX_STEPS):
                if self._ff_halt(stop_flag) or time.time() > deadline:
                    break
                before = float(scroll.CurrentVerticalScrollPercent)
                try:
                    scroll.SetScrollPercent(
                        h0 if h0 >= 0 else -1.0,
                        min(100.0, (before if before >= 0 else 0.0) + step))
                except Exception:
                    break
                time.sleep(_SWEEP_SETTLE_S)
                merged = _ff_merge_swept(merged, _ff_control_fields(uia, scope))
                after = float(scroll.CurrentVerticalScrollPercent)
                if before < 0 or after <= before + 0.5:
                    break               # pinned: the bottom was reached
            if v0 >= 0:                 # restore where the form was found
                try:
                    scroll.SetScrollPercent(h0 if h0 >= 0 else -1.0, v0)
                except Exception:
                    pass
        except Exception as exc:
            logger.debug("[FORM] scroll sweep failed: %s", exc)
        if len(merged) > len(fields):
            log_block(logger, logging.INFO, "Form Filler",
                      "swept %d field(s) in below the first viewport: %d "
                      "total across the form" % (len(merged) - len(fields),
                                                 len(merged)))
        return merged

    def _ff_scroll_into_view(self, control, state):
        """Bring an off-screen control into the viewport before manipulating.

        A swept form is taller than its window: a field below the fold has a
        clipped or off-screen box, and clicking it would hit whatever is
        painted there.  Tiers: ScrollItemPattern.ScrollIntoView() on the
        element itself (Chromium/Win32 expose it for list items and web
        controls), else an estimated SetScrollPercent step on the form's
        scrollable scope.  On failure the caller keeps today's behaviour (the
        recorded box).
        """
        try:
            if not bool(control.CurrentIsOffscreen):
                return True
        except Exception:
            return True          # cannot tell: assume visible (old behaviour)
        try:
            pattern = _ff_cast(
                control.GetCurrentPattern(_SCROLL_ITEM_PATTERN),
                "IUIAutomationScrollItemPattern")
            pattern.ScrollIntoView()
            time.sleep(0.2)
            if self._ff_on_screen(control):
                return True
        except Exception:
            pass
        try:
            scroll = (self._ff_scroll_pattern(state.get("scope"))
                      or self._ff_scroll_pattern(state.get("window")))
            if scroll is None or not bool(scroll.CurrentVerticallyScrollable):
                return False
            crect, srect = _ff_rect(control), _ff_rect(state.get("scope"))
            if not crect or not srect or srect[3] <= srect[1]:
                return False
            view_h = float(srect[3] - srect[1])
            center_y = (crect[1] + crect[3]) // 2
            if center_y > srect[3]:            # below the fold
                over, direction = float(center_y - srect[3]), 1.0
            elif center_y < srect[1]:          # scrolled past above
                over, direction = float(srect[1] - center_y), -1.0
            else:
                return False     # flagged off-screen but its box is in view
            pct = max(1.0, min(100.0, over * 100.0 / view_h))
            cur = float(scroll.CurrentVerticalScrollPercent)
            hcur = float(scroll.CurrentHorizontalScrollPercent)
            target = (cur + direction * pct) if cur >= 0 else direction * pct
            scroll.SetScrollPercent(hcur if hcur >= 0 else -1.0,
                                    max(0.0, min(100.0, target)))
            time.sleep(0.25)
            return self._ff_on_screen(control)
        except Exception:
            return False

    def _ff_desktop_scope(self):
        return self._ff_desktop_state().get("scope")

    def _ff_desktop_control(self, field):
        """The live control element for *field* (None when it went away)."""
        state = self._ff_desktop_state()
        scope = state.get("scope")
        if scope is None:
            return None
        uia = state["uia"]
        automation_id = str(field.get("id") or "")
        has_id = bool(automation_id) and not automation_id.startswith("uia_")
        label = str(field.get("label") or "")
        named = None
        for control in _ff_find(scope, uia, _EDIT, _COMBO, _CHECK):
            if has_id and _ff_prop(control, "CurrentAutomationId") == automation_id:
                return control
            if named is None and label and _ff_prop(control, "CurrentName") == label:
                named = control
        return named

    def _ff_click_anchor(self, field):
        """The box to click in order to hit *field*'s control.

        An off-screen control (a swept form is taller than its window) is
        scrolled into view FIRST, so the returned box is a real clickable
        position - every manipulation path (write, open, peek, close) aims
        through this anchor.
        """
        state = self._ff_desktop_state()
        control = self._ff_desktop_control(field)
        if control is not None:
            self._ff_scroll_into_view(control, state)
            window_rect = _ff_rect(state.get("window")) if state.get("window") \
                else None
            box = (_ff_parent_rect(state["uia"], control, window_rect)
                   or _ff_visible(control))
            if box:
                return list(box)
        return field.get("box") or []

    # ------------------------------------------------------------ enumerate

    def _ff_enumerate_desktop(self, cfg, stop_flag):
        """The fillable controls of the window that holds the form."""
        if self._ff_halt(stop_flag):
            return []
        self._ff_desktop = None          # a new pass reads the screen again
        state = self._ff_desktop_state()
        if state["uia"] is None:
            return []
        fields = state.get("fields")
        if fields is None:
            fields = self._ff_desktop_pick(state)
        if fields and not state.get("_swept"):
            # The first viewport is NOT the whole form: UIA keeps the whole
            # tree but the enumeration only sees the viewport, so a form
            # taller than its window used to be filled 'all in sight' while
            # every below-the-fold field stayed empty.  Sweep down and merge
            # before filling; the manipulation paths scroll each control into
            # view through ``_ff_click_anchor``.
            fields = self._ff_sweep_below_fold(state, fields, stop_flag)
            state["fields"] = fields
            state["_swept"] = True
        if not fields:
            log_block(logger, logging.WARNING, "Form Filler",
                      "no fillable control in any window: UI Automation sees "
                      "no Edit/ComboBox/CheckBox/RadioButton field.  A form "
                      "drawn on a canvas has no UIA tree - fill it with the "
                      "web engine or Handle nodes instead.")
            return []
        log_block(logger, logging.INFO, "Form Filler",
                  "filling %r (%d field(s))" % (
                      str(state.get("title"))[:120], len(fields)))
        # A list-backed control has NO options until it is opened, so the model
        # would answer free text the widget can never commit (the web twin
        # reads them for the same reason).
        for field in fields:
            if self._ff_halt(stop_flag):
                break
            if (str(field.get("kind")) == "choice" and not field.get("options")
                    and not field.get("option_boxes")):
                options = self._ff_desktop_options(field, stop_flag)
                if options:
                    field["options"] = [_ff_row_name(r) for r in options]
                    # B: keep the peek's boxes and the anchor they were taken
                    # against, so the write can still aim at a row its own open
                    # comes up short on.  The open itself can NOT be skipped -
                    # a row is only clickable while the list is ON screen - but
                    # the cache removes stale-rect mis-aims.
                    anchor = self._ff_click_anchor(field)
                    if anchor:
                        field["_peek_cache"] = {
                            "boxes": {_ff_row_name(r): list(_ff_row_rect(r))
                                      for r in options},
                            "anchor": [int(v) for v in anchor[:4]],
                        }
        return fields

    def _ff_open_options(self, field, stop_flag):
        """Open *field*'s list and return the rows that appeared, list OPEN.

        Rows are ``(name, rect, ctype, element)`` - the element lets the write
        rail commit an option through SelectionItemPattern instead of a pixel
        click.  Attempt parity (E): before the retry CLICK, a loose probe asks
        whether rows appeared that the strict filter rejected (a drop-up list,
        an overlay away from the control) - re-clicking an open list would
        toggle it SHUT and the second attempt would then see nothing.
        """
        state = self._ff_desktop_state()
        scope = state.get("scope")
        anchor = self._ff_click_anchor(field)
        if scope is None or not anchor:
            return []
        uia = state["uia"]
        before = _ff_option_texts(uia, scope)
        for _attempt in range(2):
            if self._ff_halt(stop_flag):
                return []
            if _attempt:
                loose = _ff_new_options(
                    before, _ff_option_texts(uia, scope), None,
                    ignore_geometry=True)
                if loose:
                    return loose
            self._ff_desktop_click(anchor, stop_flag)
            deadline = time.time() + _OPEN_TIMEOUT_S
            while time.time() < deadline:
                time.sleep(0.15)
                new = _ff_new_options(before, _ff_option_texts(uia, scope),
                                      anchor)
                if new:
                    return new
                if self._ff_halt(stop_flag):
                    return []
        return []

    def _ff_desktop_options(self, field, stop_flag):
        """``[(name, rect, ctype, element)]`` of a list-backed control.

        Peek: opens the list, reads its rows, then dismisses it KEYLESSLY -
        never with the old synthetic ESC, which the app's keyboard monitor
        reads as a user abort and kills the run (live 2026-12-28).  When UIA
        sees no rows at all, the budgeted visual fallback (F) gets one chance.
        """
        if field.get("option_boxes"):
            return [(name, tuple(box), _LIST_ITEM, None)
                    for name, box in field["option_boxes"].items()]
        options = self._ff_open_options(field, stop_flag)
        visual = False
        if not options:
            options = self._ff_visual_options_fallback(field, stop_flag)
            visual = bool(options)
        if options and not visual:
            self._ff_close_options(field, stop_flag, open_rows=options)
        elif visual:
            # A canvas list has no UIA state to verify a dismissal against and
            # a blind toggle could reopen it; the next field's own click
            # dismisses it (blur closes most list widgets) - leave it be.
            pass
        return options

    def _ff_close_options(self, field, stop_flag, open_rows=None):
        """Dismiss an open option list WITHOUT a keystroke (A).

        The web rail closes a combo popup with blur() and never Escape - an
        Escape keydown is a dialog-dismiss (a LinkedIn <dialog> closed itself
        that way; suite_web).  Desktop's twins, in order:
        1. ExpandCollapsePattern.Collapse() when the control implements it and
           says the list is EXPANDED;
        2. else a re-click of the anchor - the toggle a user performs - but
           ONLY while the option rows are still visible: a list that already
           closed on its own must not be toggled back OPEN.
        """
        if self._ff_halt(stop_flag):
            return
        control = self._ff_desktop_control(field)
        if control is not None:
            try:
                pattern = _ff_cast(
                    control.GetCurrentPattern(_EXPAND_COLLAPSE_PATTERN),
                    "IUIAutomationExpandCollapsePattern")
                if int(pattern.CurrentExpandCollapseState) == _EXPANDED:
                    pattern.Collapse()
                    time.sleep(0.15)
                    return
            except Exception:
                pass
        if not open_rows:
            return
        state = self._ff_desktop_state()
        uia, scope = state.get("uia"), state.get("scope")
        if uia is None or scope is None:
            return
        try:
            now = {_ff_row_name(r) for r in _ff_option_texts(uia, scope)}
        except Exception:
            return
        names = {_ff_row_name(r) for r in open_rows}
        if not (names & now):
            return          # the list already closed on its own - leave it
        anchor = self._ff_click_anchor(field)
        if anchor:
            self._ff_desktop_click(anchor, stop_flag)
            time.sleep(0.15)

    def _ff_visual_options_fallback(self, field, stop_flag):
        """F: the budgeted last resort for a list UIA cannot see.

        A canvas-drawn option list has no UIA rows, so the strict open reads
        nothing and the field would fail blind.  This pass grounds the region
        below the control with LocateAnything-3B (the same model and gateway
        the Handle node uses) to confirm a list is actually painted - one
        anchor click between grounds covers the open/close parity a UIA-blind
        list cannot report - then OCRs the crop into rows.  Hard-capped at
        _VISUAL_BUDGET_S, stop-flag aware, never raises: [] leaves the field
        to the harness exactly as a failed open would.
        """
        label = field.get("label") or ""
        deadline = time.time() + _VISUAL_BUDGET_S
        try:
            import base64
            import io

            import pyautogui
            anchor = self._ff_click_anchor(field)
            if not anchor:
                return []
            screen_w, screen_h = pyautogui.size()
            left = max(0, int(anchor[0]) - 40)
            top = max(0, int(anchor[3]) - 4)
            right = min(int(screen_w), int(anchor[2]) + 40)
            bottom = min(int(screen_h), int(anchor[3]) + 700)
            if right - left < 40 or bottom - top < 40:
                return []
            region = (left, top, right - left, bottom - top)
            prompt = ("Locate the region that matches the following "
                      "description: the open dropdown list of option rows "
                      "below the combobox.")
            shot = pyautogui.screenshot(region=region)
            point = None
            for attempt in range(2):
                if self._ff_halt(stop_flag):
                    return []
                remaining = deadline - time.time()
                if remaining <= 1.0:
                    return []
                buf = io.BytesIO()
                shot.save(buf, format="PNG")
                b64 = base64.b64encode(buf.getvalue()).decode("ascii")
                point = _ff_visual_ground(
                    prompt, b64,
                    timeout=max(2.0, min(15.0, remaining)),
                    img_w=shot.width, img_h=shot.height)
                if point is not None:
                    break       # the list IS painted - read its rows
                if attempt == 0:
                    # Nothing grounded: the list is closed (or a prior click
                    # toggled it shut) - open it once and re-shoot.
                    self._ff_desktop_click(anchor, stop_flag)
                    time.sleep(0.6)
                    shot = pyautogui.screenshot(region=region)
            if point is None:
                logger.debug(
                    "[FORM] visual fallback for '%s': no painted list found",
                    label)
                return []
            # The grounded point only CONFIRMS the list; the row TEXT comes
            # from the OCR pass over the same crop.
            remaining = deadline - time.time()
            if remaining <= 0:
                return []
            try:  # LoOper/ on sys.path: the app and the test suite both run that way
                from player import ocr_engine
            except ImportError:
                from LoOper.player import ocr_engine
            elements = ocr_engine.extract_text_elements(
                shot, min_confidence=0.55)
            rows = []
            seen = set()
            for el in elements or []:
                el = el or {}
                name = str(el.get("text") or "").strip()
                box = (el.get("bbox") or el.get("box") or el.get("rect"))
                if not name or name in seen:
                    continue
                if (_ff_placeholder_like(name) or _ANNOUNCEMENT_RE.match(name)
                        or "results available" in name.lower()):
                    continue
                if not box or len(box) != 4:
                    continue
                try:
                    rect = (left + int(box[0]), top + int(box[1]),
                            left + int(box[2]), top + int(box[3]))
                except (TypeError, ValueError):
                    continue
                if rect[2] <= rect[0] or rect[3] <= rect[1]:
                    continue
                cx, cy = (rect[0] + rect[2]) // 2, (rect[1] + rect[3]) // 2
                if (anchor[0] <= cx <= anchor[2]
                        and anchor[1] <= cy <= anchor[3]):
                    continue    # the control's own painted value, not a row
                seen.add(name)
                rows.append((name, rect, _TEXT, None))
            rows.sort(key=lambda r: (r[1][1], r[1][0]))
            if rows:
                log_block(
                    logger, logging.INFO, "Form Choice (visual fallback)",
                    "UIA saw no option tree for '%s' - the painted list was "
                    "grounded and OCR-read as %d row(s): %s"
                    % (label[:80], len(rows),
                       ", ".join(r[0][:40] for r in rows[:8])))
            return rows
        except Exception as exc:
            logger.debug("[FORM] visual option fallback for '%s' failed: %s",
                         label, exc)
            return []

    def _ff_desktop_click(self, box, stop_flag):
        """Activate the target window, then click the box's centre."""
        if not box:
            return
        state = getattr(self, "_ff_desktop", None) or {}
        window = state.get("window")
        if window is not None:
            _ff_activate(window)
        point = _ff_center(box)
        self._execute_action("click", (int(point[0]), int(point[1])), stop_flag)

    # ---------------------------------------------------------------- write

    def _ff_write_desktop(self, field, value, stop_flag, driver=None,
                          evidence=None):
        """Write *value* through the control's own family rail."""
        kind = str(field.get("kind") or "text").lower()
        if kind == "switch":
            return self._ff_write_switch(field, value, stop_flag)
        if kind == "choice":
            return self._ff_write_choice(field, value, stop_flag,
                                         evidence=evidence)
        return self._ff_write_text(field, value, stop_flag)

    def _ff_write_text(self, field, value, stop_flag):
        """Click the control's own box, clear it, type the value."""
        label = field.get("label") or ""
        box = self._ff_click_anchor(field)
        if not box:
            logger.warning("[FORM] Desktop write: no box for '%s' - skipped",
                           label)
            return False
        cfg = getattr(self, "_ff_pass_cfg", None) or {}
        try:
            self._ff_desktop_click(box, stop_flag)
            ah = getattr(self, "action_handlers", None)
            if not (ah and hasattr(ah, "handle_type_string_action")):
                logger.error("[FORM] Desktop write: no action handler available")
                return False
            import pyautogui
            try:
                # G: the injected hotkey stays inside a suppression window so
                # no stray synthetic key can latch the stop flag.  The typing
                # below is NOT wrapped: it cannot inject an ESC, and a blind
                # window would hide a real user abort during a long type.
                with _ff_esc_suppression(0.5):
                    pyautogui.hotkey("ctrl", "a")  # clear existing content
            except Exception:
                pass
            ah.handle_type_string_action(0, {
                "text": value,
                "force_typing": True,
                "batch_size": cfg.get("typing_batch_size") or 20,
                "batch_delay": cfg.get("typing_batch_delay") or 0.02,
                "char_by_char": False,
                "keystroke_delay": 0.001,
            }, stop_flag)
            return True
        except Exception as exc:
            logger.error("[FORM] Desktop write failed for '%s': %s", label, exc)
            return False

    def _ff_write_choice(self, field, value, stop_flag, evidence=None):
        """Commit the option the answer names (opening the list when needed).

        The pick is resolved against the control's REAL options by
        ``_ff_resolve_choice_pick`` - the desktop twin of the web combo rail -
        so the SOURCE (the field's evidence) chooses the option, not a loose
        mechanical match on the extractor's answer.
        """
        label = field.get("label") or ""
        boxes = field.get("option_boxes") or {}
        if boxes:
            # A radio group: every option is already on screen.
            names = list(boxes)
            pick = self._ff_resolve_choice_pick(label, value, names, evidence)
            if not pick:
                self._ff_log_unmatched(label, value, names)
                return False
            self._ff_desktop_click(boxes[pick], stop_flag)
            return True
        anchor = self._ff_click_anchor(field)
        opened = self._ff_open_options(field, stop_flag)
        visual = False
        if not opened:
            # B: the peek-time boxes, geometry-guarded.  The list must be ON
            # screen for its rows to be clickable, so open it before aiming.
            opened = self._ff_cached_rows(field)
            if opened and anchor:
                self._ff_desktop_click(anchor, stop_flag)
                time.sleep(0.4)
        if not opened:
            # F: last resort for a list UIA cannot see at all.
            opened = self._ff_visual_options_fallback(field, stop_flag)
            visual = bool(opened)
        if not opened:
            logger.warning("[FORM] Desktop choice '%s': the control opened no "
                           "option list - nothing to pick", label)
            return False
        names = [_ff_row_name(r) for r in opened]
        pick = self._ff_resolve_choice_pick(label, value, names, evidence)
        if not pick:
            self._ff_log_unmatched(label, value, names)
            if not visual:
                self._ff_close_options(field, stop_flag, open_rows=opened)
            return False
        target = next((r for r in opened if _ff_row_name(r) == pick), None)
        # C: commit through SelectionItemPattern when the row exposes it - no
        # pixel, no stale rect; the loop's read-back verifies the commit.
        if (target is not None
                and self._ff_select_option_element(target, stop_flag)):
            if not visual:
                self._ff_close_options(field, stop_flag, open_rows=opened)
            return True
        # Pixel rail: the fresh row's box, else the peek-time box when the
        # control's geometry still holds (B).
        rect = _ff_row_rect(target) if target is not None else None
        if not rect or _ff_area(rect) < 16:
            rect = self._ff_cached_box(field, pick)
        if not rect:
            logger.warning("[FORM] Desktop choice '%s': option '%s' has no "
                           "usable box to click", label, pick)
            return False
        self._ff_desktop_click(rect, stop_flag)
        time.sleep(0.3)
        if not visual:
            # Dismiss only what is STILL open, keylessly (A) - the old
            # synthetic ESC aborted the run itself via the keyboard monitor.
            self._ff_close_options(field, stop_flag, open_rows=opened)
        return True

    def _ff_resolve_choice_pick(self, label, value, names, evidence):
        """Pin the answer onto one of the control's REAL options ('' if none).

        The desktop twin of the web combo rail (``_ff_resolve_combo_option``).
        Rails, in order: the answer IS an option verbatim; the SOURCE picks -
        Laya scores the field's evidence slice against the option list, so
        'about 3 years' lands on '2-5 years' instead of the extractor's loose
        paraphrase; the mechanical / answer-based fallbacks; '' when nothing
        resolves, and the caller leaves the field rather than commit a
        fabricated pick.  The old rail clicked whatever ``_ff_option_match``
        contained, so a garbage answer landed silently (live: a dropdown
        committed '1-2 years' off a degraded corpus).
        """
        names = [str(n) for n in (names or []) if str(n).strip()]
        if not names:
            return ""
        if _ff_option_exact(value, names):
            return _ff_option_match(value, names)
        try:
            from AI.laya_hooks import choose_option_by_source
            # A learned answer arrives with NO evidence (the fast-path skips the
            # probe), so - exactly as on the web rail - the VALUE is its own
            # source of truth for its own field.
            _slice = self._ff_source_slice(evidence, value) or str(value or "")
            _idx, _answered = choose_option_by_source(label, _slice, names)
            if _idx is not None and 0 <= _idx < len(names):
                log_block(
                    logger, logging.INFO, "Form Choice: %s" % label,
                    "the source %r picks the option %r"
                    % (_slice[:80], str(names[_idx])),
                )
                return str(names[_idx])
        except Exception as exc:
            logger.debug("[FORM] Desktop source pick failed: %s", exc)
        return (_ff_option_match(value, names)
                or self._ff_pick_option_semantically(label, value, names))

    @staticmethod
    def _ff_log_unmatched(label, value, names):
        log_block(logger, logging.WARNING, "Form Choice: %s" % label,
                  "the answer %r matches none of the %d option(s): %s"
                  % (str(value)[:60], len(names), ", ".join(names)))

    def _ff_pick_option_semantically(self, label, value, names):
        """Laya's semantic pick over the option list (the web rail's rung 2)."""
        try:
            from AI.laya_hooks import choose_option
            index, _answered = choose_option(label, value, list(names))
        except Exception:
            return ""
        if index is not None and 0 <= index < len(names):
            return names[index]
        return ""

    def _ff_select_option_element(self, row, stop_flag):
        """C: commit an option row through SelectionItemPattern - no pixel.

        Chromium exposes listbox rows with the pattern; Select() commits the
        option even when its rect is stale or the list virtualises.  False
        when the row carries no element or no pattern (canvas rows, quirky
        providers): the caller falls back to the pixel click.
        """
        element = _ff_row_element(row)
        if element is None or self._ff_halt(stop_flag):
            return False
        try:
            pattern = _ff_cast(
                element.GetCurrentPattern(_SELECTION_ITEM_PATTERN),
                "IUIAutomationSelectionItemPattern")
            pattern.Select()
            time.sleep(0.25)
            return True
        except Exception:
            return False

    # ------------------------------------------------------------ peek cache

    def _ff_cached_boxes(self, field):
        """B: the peek-time option boxes, when the control still sits put.

        The peek (enumeration) and the write used to be two independent opens
        with the peek's rects thrown away; the cache keeps them, and the
        anchor-equality guard rejects boxes taken from a page that has since
        moved.  A cached row is only aimed at AFTER the list is re-opened over
        the same spot - the boxes say WHERE, not THAT, the row is visible.
        """
        cache = field.get("_peek_cache") or {}
        anchor = self._ff_click_anchor(field) or []
        old = cache.get("anchor") or []
        if len(anchor) < 4 or len(old) < 4:
            return None
        if max(abs(int(a) - int(b)) for a, b in
               zip(anchor[:4], old[:4])) > 12:
            return None          # the control moved: cached boxes are stale
        return cache.get("boxes") or None

    def _ff_cached_box(self, field, name):
        boxes = self._ff_cached_boxes(field) or {}
        return boxes.get(name)

    def _ff_cached_rows(self, field):
        """The cached boxes as option rows (no elements - pixel rail only)."""
        boxes = self._ff_cached_boxes(field)
        if not boxes:
            return []
        rows = [(name, tuple(rect), _TEXT, None)
                for name, rect in boxes.items() if rect]
        rows.sort(key=lambda r: (r[1][1], r[1][0]))
        return rows

    def _ff_write_switch(self, field, value, stop_flag):
        """Settle a CheckBox: click only when it disagrees with the answer."""
        label = field.get("label") or ""
        box = field.get("box") or []
        if not box:
            return False
        control = self._ff_desktop_control(field)
        state = _ff_toggle(control) if control is not None else None
        want = _ff_truthy(value)
        if state is not None and state == want:
            log_block(logger, logging.INFO, "Form Switch: %s" % label,
                      "already %s - left unchanged"
                      % ("on" if state else "off"))
            return True
        if state is None and not want:
            # State unknown and the answer is NO: a click could TICK it, which
            # is the one mistake a toggle must never make.
            return True
        self._ff_desktop_click(box, stop_flag)
        return True

    # ----------------------------------------------------------------- read

    def _ff_read_desktop(self, field, stop_flag, driver=None):
        """The value the control HOLDS now, or None when it cannot be read.

        ``None`` (not ``""``) is what keeps an unreadable widget from being
        reported as an empty write: the verify rail skips it instead of
        re-asking a field that did land.
        """
        kind = str(field.get("kind") or "text").lower()
        if kind == "choice" and field.get("option_boxes"):
            return None      # a radio group has no single readable value
        control = self._ff_desktop_control(field)
        if control is None:
            return None
        if kind == "switch":
            state = _ff_toggle(control)
            return None if state is None else ("on" if state else "off")
        value = _ff_value(control)
        if value is not None and value.strip():
            return value
        state = self._ff_desktop_state()
        box = _ff_visible(control) or (field.get("box") or None)
        scope = state.get("scope")
        if not box or scope is None:
            return value
        # A hidden dummy input is 3 px wide: the value a react-select COMMITTED
        # is painted across the whole control, so the search area is the click
        # anchor (the parent container), not the input itself.
        shown = (_ff_row_text(state["uia"], scope,
                              self._ff_click_anchor(field) or box)
                 or _ff_row_text(state["uia"], scope, box))
        return shown or (value or "")

    def _ff_state_desktop(self, field, stop_flag, driver=None):
        """``{found, value, valid, message}`` for the repair pass.

        Desktop has no native constraint API to ask, so ``valid`` is always
        True: the repair pass still corrects CONTENT (placeholder text, an
        invented identifier, an over-long answer) off the read-back.
        """
        value = self._ff_read_desktop(field, stop_flag)
        if value is None:
            return None
        return {"found": True, "value": value, "valid": True, "message": ""}
