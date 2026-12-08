"""Generate the WiX wizard bitmaps for the arrow installer.

Windows Installer dialogs can only show STATIC bitmaps (WixUIDialogBmp
493x312, WixUIBannerBmp 493x58), and the WixUI text styles are baked into the
extension's dialogs, so this is where "dark theme like the app" can be applied:

  banner : dark strip, app icon (LoOper.ico) pinned to the top-right corner
  dialog : the dark node-canvas art on the LEFT panel; the right pane stays
           light because WixUI draws its body text in black - a dark pane
           would make the wizard unreadable.

Run:  python build_pipeline/make_wix_art.py        (needs Pillow)

ponytail: one throwaway-quality generator instead of hand-edited binaries, so
the art can be retuned without Photoshop and the two sizes can never drift.
"""

import os

from PIL import Image, ImageDraw, ImageEnhance, ImageFilter, ImageFont

PIPELINE_DIR = os.path.dirname(os.path.abspath(__file__))
LOOPER_DIR = os.path.join(os.path.dirname(PIPELINE_DIR), "LoOper")

BANNER = (493, 58)
DIALOG = (493, 312)
# WixUI puts every body control at X=135 (Title, Description), so the art must
# stay left of 130 or the black dialog text lands on a dark picture.
PANEL_W = 124

BG = (11, 15, 23)                  # app canvas black
PANE = (244, 245, 247)             # light text pane (WixUI text is black)
ACCENT = (126, 231, 194)           # teal from the node cards
DOT = (30, 38, 52)

ART = os.path.join(LOOPER_DIR, "wizard_canvas.png")
ICON = os.path.join(LOOPER_DIR, "LoOper.ico")


def _font(size, bold=True):
    for name in (("seguisb.ttf", "segoeuib.ttf") if bold else ("segoeui.ttf",)):
        path = os.path.join(os.environ.get("WINDIR", r"C:\Windows"), "Fonts", name)
        if os.path.exists(path):
            return ImageFont.truetype(path, size)
    return ImageFont.load_default()


def _cover(img, size):
    """Scale + center-crop to exactly `size` (no letterboxing)."""
    tw, th = size
    scale = max(tw / img.width, th / img.height)
    img = img.resize((max(1, round(img.width * scale)), max(1, round(img.height * scale))),
                     Image.LANCZOS)
    left = (img.width - tw) // 2
    top = (img.height - th) // 2
    return img.crop((left, top, left + tw, top + th))


def _dots(canvas, step=16, offset=0):
    d = ImageDraw.Draw(canvas)
    for y in range(offset, canvas.height, step):
        for x in range(offset, canvas.width, step):
            d.point((x, y), fill=DOT)


def make_banner():
    img = Image.new("RGB", BANNER, BG)
    _dots(img, step=14, offset=3)
    d = ImageDraw.Draw(img)

    icon_px = 48
    icon = Image.open(ICON).convert("RGBA").resize((icon_px, icon_px), Image.LANCZOS)
    # The .ico paints the arrow on pure black; drop that plate so the icon sits
    # on the banner instead of showing as a dark square.
    px = icon.load()
    for y in range(icon_px):
        for x in range(icon_px):
            r, g, b, a = px[x, y]
            if max(r, g, b) < 20:
                px[x, y] = (r, g, b, 0)
    icon_x, icon_y = BANNER[0] - icon_px - 8, (BANNER[1] - icon_px) // 2
    img.paste(icon, (icon_x, icon_y), icon)

    word = "arrow"          # the product name; LoOper is only the source-tree folder
    font = _font(20)
    tw = d.textlength(word, font=font)
    d.text((icon_x - 12 - tw, (BANNER[1] - 24) // 2), word, font=font, fill=(236, 241, 247))
    # Accent underline under the wordmark only, so the icon stays clean.
    d.rectangle((icon_x - 12 - tw, (BANNER[1] + 22) // 2, icon_x - 12, (BANNER[1] + 22) // 2 + 1),
                fill=ACCENT)
    img.save(os.path.join(LOOPER_DIR, "WixUIBanner.bmp"), "BMP")
    return img


def make_dialog():
    img = Image.new("RGB", DIALOG, PANE)
    art = Image.open(ART).convert("RGB")
    art = _cover(art, (PANEL_W, DIALOG[1]))
    # Sit the art into the dark theme: dim it, keep the node colours readable.
    art = ImageEnhance.Brightness(art).enhance(0.62)
    art = ImageEnhance.Color(art).enhance(0.9)
    art = art.filter(ImageFilter.GaussianBlur(0.4))
    img.paste(art, (0, 0))

    # Fade the art's right edge into the light pane instead of a hard seam.
    fade_w = 22
    mask = Image.new("L", (fade_w, DIALOG[1]))
    md = ImageDraw.Draw(mask)
    for x in range(fade_w):
        md.line((x, 0, x, DIALOG[1]), fill=round(255 * x / (fade_w - 1)))
    img.paste(Image.new("RGB", (fade_w, DIALOG[1]), PANE),
              (PANEL_W - fade_w, 0), mask)

    img.save(os.path.join(LOOPER_DIR, "WixUIDialog.bmp"), "BMP")
    return img


if __name__ == "__main__":
    make_banner()
    make_dialog()
    for name in ("WixUIBanner.bmp", "WixUIDialog.bmp"):
        with Image.open(os.path.join(LOOPER_DIR, name)) as im:
            print(name, im.size, im.mode)
