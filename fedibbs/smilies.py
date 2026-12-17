"""Smilies: classic text codes like :) shown as small pictures.

The pictures are this project's own, drawn by `draw_all()` below (run `python -m fedibbs make-smilies`
to regenerate fedibbs/static/smilies/*.png), so they are public domain like the rest of fedibbs.

In posts they are <img class="smilie"> with the code as alt text. Other servers get Mastodon-style
custom emoji instead: the text :name: plus an `Emoji` tag pointing at the picture (see serialize.py).
"""

from __future__ import annotations

import html
import re
from dataclasses import dataclass

from .config import settings
from .i18n import N_


@dataclass(frozen=True)
class Smilie:
    name: str            # also its :name: code and file name
    title: str
    codes: tuple[str, ...]

    @property
    def path(self) -> str:
        return f"/static/smilies/{self.name}.png"

    @property
    def url(self) -> str:
        return settings.base_url + self.path


SMILIES = (
    Smilie("smile", N_("Smile"), (":)", ":-)")),
    Smilie("grin", N_("Grin"), (":D", ":-D")),
    Smilie("laugh", N_("Laughing"), ("XD", ":lol:")),
    Smilie("wink", N_("Wink"), (";)", ";-)")),
    Smilie("tongue", N_("Tongue out"), (":P", ":-P", ":p", ":-p", ":razz:")),
    Smilie("cool", N_("Cool"), ("8-)", "B-)")),
    Smilie("blush", N_("Blushing"), (":oops:",)),
    Smilie("neutral", N_("Neutral"), (":|", ":-|")),
    Smilie("confused", N_("Confused"), (":?", ":-?", ":/", ":-/")),
    Smilie("rolleyes", N_("Rolling eyes"), (":roll:",)),
    Smilie("surprised", N_("Surprised"), (":o", ":-o", ":O", ":-O")),
    Smilie("shock", N_("Shocked"), (":eek:", ":shock:")),
    Smilie("sad", N_("Sad"), (":(", ":-(")),
    Smilie("cry", N_("Crying"), (":'(", ";(")),
    Smilie("mad", N_("Angry"), (":x", ":-x", ">:(")),
    Smilie("heart", N_("Heart"), ("<3",)),
)
BY_NAME = {s.name: s for s in SMILIES}

# Every code, and :name: for each, longest first so ":-)" wins over ":)".
_CODES: dict[str, Smilie] = {}
for _s in SMILIES:
    for _c in (*_s.codes, f":{_s.name}:"):
        _CODES[html.escape(_c, quote=False)] = _s
_CODE_RE = re.compile(
    r"(?<![^\s>(])(" + "|".join(re.escape(c) for c in sorted(_CODES, key=len, reverse=True)) + r")(?=$|[\s<.,!?;:)])")
_SPLIT_TAGS_RE = re.compile(r"(<[^>]+>)")
_SKIP_TAG_RE = re.compile(r"<(/?)(a|code|pre)\b", re.I)


def img(s: Smilie, alt: str | None = None) -> str:
    alt = html.escape(alt if alt is not None else f":{s.name}:")
    return f'<img class="smilie" src="{s.url}" alt="{alt}" title="{html.escape(s.title)}">'


def add_smilies(html_text: str) -> str:
    """Replace smilie codes in rendered HTML (not inside links or code) with pictures."""
    out, skip = [], 0
    for part in _SPLIT_TAGS_RE.split(html_text):
        if part.startswith("<"):
            m = _SKIP_TAG_RE.match(part)
            if m:
                skip = max(0, skip - 1) if m.group(1) else skip + 1
            out.append(part)
        elif skip or not part.strip():
            out.append(part)
        else:
            out.append(_CODE_RE.sub(lambda m: img(_CODES[m.group(1)], html.unescape(m.group(1))), part))
    return "".join(out)


_SMILIE_IMG_RE = re.compile(r'<img class="smilie" src="[^"]*/static/smilies/([a-z]+)\.png"[^>]*>')


def as_custom_emoji(html_text: str) -> tuple[str, list[dict]]:
    """For other servers: each smilie picture becomes :name: text, with a Mastodon-style `Emoji`
    tag for each one used."""
    used: dict[str, Smilie] = {}

    def repl(m):
        s = BY_NAME.get(m.group(1))
        if s is None:
            return m.group(0)
        used[s.name] = s
        return f":{s.name}:"
    text = _SMILIE_IMG_RE.sub(repl, html_text or "")
    return text, [emoji_object(s) for s in used.values()]


def emoji_object(s: Smilie) -> dict:
    return {"id": f"{settings.base_url}/emojis/{s.name}", "type": "Emoji", "name": f":{s.name}:",
            "updated": "2026-12-11T00:00:00Z",
            "icon": {"type": "Image", "mediaType": "image/png", "url": s.url}}


# ---- drawing ------------------------------------------------------------------------------

SIZE = 40          # pixels; shown at 20 CSS pixels, so sharp on high-density screens
_SCALE = 4         # drawn this many times larger, then shrunk, for smooth edges

FACE = (255, 205, 64)
EDGE = (196, 128, 20)
DARK = (74, 46, 20)
WHITE = (255, 255, 255)
TONGUE = (232, 90, 110)
CHEEK = (240, 120, 110, 150)
TEAR = (80, 160, 240)
RED = (220, 50, 60)


def _draw(name: str):
    from PIL import Image, ImageDraw
    k = _SCALE
    im = Image.new("RGBA", (SIZE * k, SIZE * k), (0, 0, 0, 0))
    d = ImageDraw.Draw(im, "RGBA")

    def box(x0, y0, x1, y1):
        return [x0 * k, y0 * k, x1 * k, y1 * k]

    def dot(x, y, r=2.6, fill=DARK):
        d.ellipse(box(x - r, y - r, x + r, y + r), fill=fill)

    def arc(x0, y0, x1, y1, start, end, w=2.6, fill=DARK):
        d.arc(box(x0, y0, x1, y1), start, end, fill=fill, width=int(w * k))

    def line(points, w=2.6, fill=DARK):
        d.line([(x * k, y * k) for x, y in points], fill=fill, width=int(w * k), joint="curve")

    if name == "heart":
        d.ellipse(box(5, 7, 21, 23), fill=RED)
        d.ellipse(box(19, 7, 35, 23), fill=RED)
        d.polygon([(x * k, y * k) for x, y in ((5.6, 18), (34.4, 18), (20, 35))], fill=RED)
        d.ellipse(box(10, 11, 15, 16), fill=(255, 255, 255, 110))
        return im.resize((SIZE, SIZE), Image.LANCZOS)

    face = (236, 96, 60) if name == "mad" else FACE
    d.ellipse(box(2, 2, 38, 38), fill=face, outline=EDGE, width=int(1.6 * k))

    eyes = (14, 16), (26, 16)
    if name in ("smile", "grin", "sad", "tongue", "surprised", "neutral", "confused", "cry", "blush"):
        for x, y in eyes:
            dot(x, y, 2.8)
    if name == "smile":
        arc(11, 15, 29, 30, 20, 160)
    elif name == "grin":
        d.chord(box(10, 17, 30, 33), 0, 180, fill=DARK)
        d.rectangle(box(13, 25, 27, 27.6), fill=WHITE)
    elif name == "laugh":
        arc(9.5, 13, 17.5, 21, 200, 340, 2.4)
        arc(22.5, 13, 30.5, 21, 200, 340, 2.4)
        d.chord(box(10, 19, 30, 34), 0, 180, fill=DARK)
        d.chord(box(14, 27, 26, 36), 180, 360, fill=TONGUE)
    elif name == "wink":
        dot(14, 16, 2.8)
        arc(22, 14, 30, 20, 200, 340, 2.4)
        arc(11, 15, 29, 30, 20, 160)
    elif name == "tongue":
        line([(13, 26), (27, 26)])
        d.chord(box(18, 22, 28, 34), 0, 180, fill=TONGUE)
        line([(23, 27), (23, 31)], 1.2, (190, 60, 80))
    elif name == "cool":
        d.rounded_rectangle(box(7, 12, 18.5, 20), radius=3 * k, fill=DARK)
        d.rounded_rectangle(box(21.5, 12, 33, 20), radius=3 * k, fill=DARK)
        line([(18, 14), (22, 14)], 2)
        d.ellipse(box(9, 13.5, 12, 15.5), fill=(255, 255, 255, 120))
        arc(12, 18, 30, 30, 20, 150)
    elif name == "blush":
        d.ellipse(box(7, 20, 14, 25), fill=CHEEK)
        d.ellipse(box(26, 20, 33, 25), fill=CHEEK)
        arc(15, 22, 25, 29, 20, 160, 2.2)
    elif name == "neutral":
        line([(13, 27), (27, 27)])
    elif name == "confused":
        line([(13, 28.5), (20, 26.5), (27, 25.5)])
    elif name == "rolleyes":
        for x, y in eyes:
            d.ellipse(box(x - 4.5, y - 5, x + 4.5, y + 5), fill=WHITE, outline=DARK, width=int(1.1 * k))
            dot(x + 1, y - 2.4, 2.2)
        line([(14, 28), (26, 28)])
    elif name == "surprised":
        d.ellipse(box(16.5, 23.5, 23.5, 31.5), outline=DARK, width=int(2.4 * k))
    elif name == "shock":
        for x, y in eyes:
            d.ellipse(box(x - 5, y - 5.5, x + 5, y + 5.5), fill=WHITE, outline=DARK, width=int(1.1 * k))
            dot(x, y, 2.4)
        d.ellipse(box(15, 23, 25, 35), fill=DARK)
    elif name == "sad":
        arc(12, 24, 28, 36, 200, 340)
    elif name == "cry":
        arc(12, 25, 28, 37, 200, 340)
        d.polygon([(x * k, y * k) for x, y in ((11.5, 19), (9, 25), (14, 25))], fill=TEAR)
        d.ellipse(box(8.8, 22.5, 14.2, 28), fill=TEAR)
    elif name == "mad":
        line([(9, 11), (17, 15)], 2.4)
        line([(31, 11), (23, 15)], 2.4)
        dot(14, 18, 2.6)
        dot(26, 18, 2.6)
        arc(12, 25, 28, 36, 200, 340)
    return im.resize((SIZE, SIZE), Image.LANCZOS)


def draw_all(folder) -> list[str]:
    """Write every smilie's PNG into `folder`; returns the file names."""
    from pathlib import Path
    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    names = []
    for s in SMILIES:
        _draw(s.name).save(folder / f"{s.name}.png", optimize=True)
        names.append(f"{s.name}.png")
    return names
