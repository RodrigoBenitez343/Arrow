"""Standalone LocateAnything screen sweep — experiment, no app needed.

Hit Scan: one frame of the primary monitor is grabbed through the REAL app
path (``HandleMixin._take_screenshot_b64``), then LocateAnything-3B is asked
once per prompt in the list through the REAL gateway call
(``HandleMixin._call_llamacpp_api`` -> POST /llamacpp/generate, same payload
the Handle node sends).  Every box that comes back is drawn on a
click-through overlay the moment its prompt finishes.

Only the parser is local: the node's ``parse_locate_anything_output``
returns ONE point by design (a click needs one target), while this sweep wants
every box of the reply plus the model's own ``<ref>`` label.

    python overlay_scan.py             # GUI
    python overlay_scan.py --selftest  # parser check: no tk, no model

Needs the app's FastAPI gateway up on http://127.0.0.1:8000.
"""

import ctypes
import io
import logging
import os
import queue
import re
import sys
import threading
import tkinter as tk
from urllib.request import urlopen

from PIL import ImageGrab

HERE = os.path.dirname(os.path.abspath(__file__))
LOOPER = os.path.dirname(HERE)
ROOT = os.path.dirname(LOOPER)
for _p in (ROOT, LOOPER):
    if _p not in sys.path:
        sys.path.insert(0, _p)

PROMPT = "Locate the region that matches the following description: %s."

# Chroma key: this exact colour turns fully transparent on Windows, so the
# overlay shows boxes + badges only, never a dark sheet over the desktop.
KEY = "#0b0b0b"
COLORS = ["#ff3b30", "#34c759", "#0a84ff", "#ffd60a", "#bf5af2",
          "#ff9f0a", "#64d2ff", "#ff2d55"]

# One grounding pass per line.  LocateAnything answers ONE target per prompt,
# so "everything on screen" is swept as a vocabulary, not one query.
DEFAULT_PROMPTS = """a button
a text input field
a checkbox
a radio button
a dropdown or combo box
a menu item
a tab
a link
an icon
a toolbar
a search box
a close button
a scrollbar
a slider
a title bar
a list item
a table row
an image or thumbnail
a heading or label
a toggle switch"""

REF_RE = re.compile(
    r'<ref>(.*?)</ref>\s*<box>\s*<\s*(\d+)\s*>\s*<\s*(\d+)\s*>\s*'
    r'<\s*(\d+)\s*>\s*<\s*(\d+)\s*>\s*</box>',
    re.IGNORECASE | re.DOTALL,
)
BOX_RE = re.compile(
    r'<box>\s*<\s*(\d+)\s*>\s*<\s*(\d+)\s*>\s*<\s*(\d+)\s*>\s*'
    r'<\s*(\d+)\s*>\s*</box>',
    re.IGNORECASE,
)


# --------------------------------------------------------------- parsing

def parse_boxes(text, img_w, img_h):
    """Model text -> [(label, x1, y1, x2, y2)] in image pixels.

    The model emits normalized 0-999 tokens, scaled against the frame it saw.
    ``<box>None</box>`` / garbage / degenerate boxes -> [].
    """
    text = str(text or "")
    w, h = int(img_w), int(img_h)
    out, seen = [], []

    for match in REF_RE.finditer(text):
        label = match.group(1).strip()
        coords = _to_px(match.groups()[1:], w, h)
        if coords and not _dupe(coords, seen):
            seen.append(coords)
            out.append((label,) + coords)

    if not out:
        for match in BOX_RE.finditer(text):
            coords = _to_px(match.groups(), w, h)
            if coords and not _dupe(coords, seen):
                seen.append(coords)
                out.append(("",) + coords)
    return out


def _to_px(nums, w, h):
    try:
        x1, y1, x2, y2 = (int(n) for n in nums[:4])
    except (TypeError, ValueError):
        return None
    px = (int(x1 / 999 * w), int(y1 / 999 * h),
          int(x2 / 999 * w), int(y2 / 999 * h))
    if px[2] <= px[0] or px[3] <= px[1]:
        return None
    return px


def _iou(a, b):
    ix = max(0, min(a[2], b[2]) - max(a[0], b[0]))
    iy = max(0, min(a[3], b[3]) - max(a[1], b[1]))
    inter = ix * iy
    if not inter:
        return 0.0
    area = (a[2] - a[0]) * (a[3] - a[1]) + (b[2] - b[0]) * (b[3] - b[1]) - inter
    return inter / float(area or 1)


def _dupe(coords, seen):
    """One control often answers two vocabulary lines: draw it once."""
    return any(_iou(coords, other) > 0.8 for other in seen)


def primary_size():
    """Primary monitor size in this process's coordinate space."""
    user32 = ctypes.windll.user32
    return int(user32.GetSystemMetrics(0)), int(user32.GetSystemMetrics(1))


# --------------------------------------------------- real app, reused

class Backend:
    """Thin wrapper over the app's own Handle pipeline."""

    def __init__(self):
        # Imported lazily: --selftest and a dead repo must not be fatal here.
        try:
            from LoOper.player.multi_sequence.worflow_interpreter_modules \
                .executor_modules import handle_ops
        except Exception as exc:
            raise SystemExit(
                "cannot import the app's Handle pipeline from %s: %s"
                % (LOOPER, exc))
        self.ops = handle_ops
        self.node = handle_ops.HandleMixin()
        self.model = handle_ops.HandleMixin._LOCATE_MODEL
        self.api = handle_ops.HandleMixin._API_URL
        # The experiment drives its own report; the node's per-call telemetry
        # would only bury it.
        logging.getLogger('handle_ops').setLevel(logging.WARNING)

    def gateway_up(self):
        try:
            urlopen(self.api + "/", timeout=3).close()
            return True
        except Exception:
            return False

    def frame(self):
        """(png_b64, w, h) — the node's own primary-monitor capture."""
        b64, w, h, _pil = self.node._take_screenshot_b64()
        return b64, int(w or 0), int(h or 0)

    def ask(self, desc, b64, timeout=180):
        """One grounding pass through the node's gateway call ('' = failed)."""
        return self.node._call_llamacpp_api(
            api_url=self.api,
            model=self.model,
            prompt=PROMPT % desc,
            images=[b64],
            temperature=0.1,
            max_tokens=64,
            log_calls=False,
            timeout=timeout,
        ) or ""


# ---------------------------------------------------------------- overlay

class Overlay:
    """Click-through, always-on-top canvas over the primary monitor."""

    def __init__(self, root, w, h):
        self.win = tk.Toplevel(root)
        self.win.overrideredirect(True)
        self.win.geometry("%dx%d+0+0" % (w, h))
        self.win.attributes("-topmost", True)
        self.win.attributes("-transparentcolor", KEY)
        self.click_through = True
        try:
            self.win.attributes("-disabled", True)
        except Exception:
            self.click_through = False
        self.canvas = tk.Canvas(self.win, bg=KEY, highlightthickness=0)
        self.canvas.pack(fill="both", expand=True)
        self.drawn = []
        self.font = ("Segoe UI", 8, "bold")

    def hide(self):
        self.win.withdraw()

    def destroy(self):
        try:
            self.win.destroy()
        except Exception:
            pass

    def clear(self):
        self.canvas.delete("all")
        self.drawn = []

    def add(self, label, x1, y1, x2, y2, color):
        if _dupe((x1, y1, x2, y2), self.drawn):
            return False
        self.drawn.append((x1, y1, x2, y2))
        c = self.canvas
        c.create_rectangle(x1, y1, x2, y2, outline=color, width=2)
        by = y1 - 16 if y1 - 16 >= 0 else y1 + 2
        tid = c.create_text(x1 + 4, by + 8, text=label, anchor="w",
                            fill="#000000", font=self.font)
        box = c.bbox(tid)
        if box:
            rect = c.create_rectangle(box[0] - 3, box[1] - 1,
                                      box[2] + 3, box[3] + 1,
                                      fill=color, outline="")
            c.tag_lower(rect, tid)
        return True


# ------------------------------------------------------------------- app

class App:
    def __init__(self, root, backend):
        self.root = root
        self.backend = backend
        self.q = queue.Queue()
        self.stop = threading.Event()
        self.busy = False
        self.overlay = None

        root.title("LocateAnything sweep (experiment)")
        root.geometry("560x460+40+40")
        root.attributes("-topmost", True)

        top = tk.Frame(root)
        top.pack(fill="x", padx=8, pady=6)
        self.btn = tk.Button(top, text="Scan screen", width=14, command=self.scan)
        self.btn.pack(side="left")
        self.btn_stop = tk.Button(top, text="Stop", width=8,
                                  command=self.halt, state="disabled")
        self.btn_stop.pack(side="left", padx=6)
        tk.Button(top, text="Clear", width=8,
                  command=self.clear).pack(side="left")
        self.ct_label = tk.Label(top, text="click-through: ?", font=("Consolas", 8))
        self.ct_label.pack(side="right")

        tk.Label(root, text="One prompt per line (each = one grounding pass):",
                 anchor="w").pack(fill="x", padx=8)
        self.text = tk.Text(root, height=20, wrap="none", font=("Consolas", 9))
        self.text.pack(fill="both", expand=True, padx=8)
        self.text.insert("1.0", DEFAULT_PROMPTS)

        self.status = tk.Label(root, text="ready: %s  frame = primary monitor"
                               % backend.model, anchor="w",
                               font=("Consolas", 8), justify="left")
        self.status.pack(fill="x", padx=8, pady=4)

        root.bind("<Escape>", lambda _e: self.close())
        root.protocol("WM_DELETE_WINDOW", self.close)
        self.root.after(60, self.drain)

    # -- controls
    def scan(self):
        if self.busy:
            return
        prompts = [ln.strip() for ln in self.text.get("1.0", "end").splitlines()]
        prompts = [p for p in prompts if p]
        if not prompts:
            self.say("no prompts")
            return
        if not self.backend.gateway_up():
            self.say("gateway not reachable at %s — start the app/API first"
                     % self.backend.api)
            return
        self.busy = True
        self.stop.clear()
        self.btn.config(state="disabled")
        self.btn_stop.config(state="normal")

        # The frame must not contain our own windows: overlay gone, control
        # window hidden for the grab, then both are back.
        if self.overlay is not None:
            self.overlay.hide()
        self.root.withdraw()
        self.root.update_idletasks()
        self.root.after(200, lambda: self._start(prompts))

    def _start(self, prompts):
        b64, w, h = self.backend.frame()
        self.root.deiconify()
        self.root.lift()
        if not b64:
            self.busy = False
            self.btn.config(state="normal")
            self.btn_stop.config(state="disabled")
            self.say("screenshot failed")
            return
        sw, sh = primary_size()
        if self.overlay is not None:
            self.overlay.destroy()
        self.overlay = Overlay(self.root, sw, sh)
        self.ct_label.config(text="click-through: %s"
                             % ("on" if self.overlay.click_through else "OFF"))
        if not self.overlay.click_through:
            self.say("overlay is NOT click-through — press Esc before touching "
                     "the desktop")
            return
        self.say("frame %dx%d, %d prompts, model %s"
                 % (w, h, len(prompts), self.backend.model))
        threading.Thread(target=self._worker,
                         args=(prompts, b64, w, h, sw, sh),
                         daemon=True).start()

    def halt(self):
        self.stop.set()
        self.say("stopping after this prompt…")

    def clear(self):
        if self.overlay is not None:
            self.overlay.clear()
            self.ct_label.config(text="click-through: on")

    def close(self):
        self.stop.set()
        try:
            self.root.destroy()
        except Exception:
            pass

    def say(self, msg):
        self.status.config(text=str(msg)[:320])

    # -- worker: no tk calls off the main thread
    def _worker(self, prompts, b64, w, h, sw, sh):
        for i, desc in enumerate(prompts, 1):
            if self.stop.is_set():
                break
            self.q.put(("status", "%d/%d asking: %s" % (i, len(prompts), desc)))
            raw = self.backend.ask(desc, b64)
            if not raw:
                self.q.put(("err", "%s -> empty reply (gateway/model?)" % desc))
                continue
            self.q.put(("result", desc, raw, parse_boxes(raw, w, h),
                        w, h, sw, sh))
        self.q.put(("done",))

    def drain(self):
        try:
            while True:
                self._apply(self.q.get_nowait())
        except queue.Empty:
            pass
        self.root.after(60, self.drain)

    def _apply(self, item):
        kind = item[0]
        if kind == "done":
            self.busy = False
            self.btn.config(state="normal")
            self.btn_stop.config(state="disabled")
            self.say("done — %d boxes on screen"
                     % (len(self.overlay.drawn) if self.overlay else 0))
        elif kind == "status":
            self.say(item[1])
        elif kind == "err":
            self.say(item[1])
        elif kind == "result":
            _, desc, raw, boxes, w, h, sw, sh = item
            drawn = 0
            if self.overlay is not None:
                sx, sy = sw / float(w), sh / float(h)
                for label, x1, y1, x2, y2 in boxes:
                    color = COLORS[len(self.overlay.drawn) % len(COLORS)]
                    if self.overlay.add(label or desc,
                                        int(x1 * sx), int(y1 * sy),
                                        int(x2 * sx), int(y2 * sy), color):
                        drawn += 1
            self.say("%s -> %d box(es)  [%s]"
                     % (desc, drawn, " ".join(str(raw).split())[:90]))


# ------------------------------------------------------------- self check

def _selftest():
    assert parse_boxes("<ref>button</ref><box><100><200><300><400></box>",
                       1000, 500) == [("button", 100, 100, 300, 200)]
    many = ("<ref>tab</ref><box><0><0><10><10></box>"
            "<ref>link</ref><box><500><500><600><600></box>")
    assert [b[0] for b in parse_boxes(many, 1000, 1000)] == ["tab", "link"]
    assert parse_boxes("<box>None</box>", 100, 100) == []
    assert parse_boxes("garbage", 100, 100) == []
    assert parse_boxes("<box><10><10><10><10></box>", 100, 100) == []
    assert parse_boxes("<box><0><0><999><999></box>", 200, 100) == [
        ("", 0, 0, 200, 100)]
    assert _dupe((0, 0, 100, 100), [(0, 0, 100, 100)]) is True
    print("selftest ok")


def main():
    if "--selftest" in sys.argv:
        _selftest()
        return
    backend = Backend()
    root = tk.Tk()
    App(root, backend)
    root.mainloop()


if __name__ == "__main__":
    main()
