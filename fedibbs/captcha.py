"""A self-hosted image captcha for sign-ups (no third-party service, no tracking).

The answer never leaves the server: the visitor's session only holds a random
challenge id. Each challenge can be checked once and expires after a while.
Challenges live in memory, which is fine because fedibbs runs as one process;
a restart simply means reloading the sign-up page.
"""

from __future__ import annotations

import hmac
import io
import math
import random
import secrets
import threading
import time
from collections import OrderedDict

from PIL import Image, ImageDraw, ImageFilter, ImageFont

ALPHABET = "ABCDEFGHJKMNPRSTUVWXYZ2345679"   # no look-alikes: 0/O/Q, 1/I/L, 8/B
LENGTH = 5
TTL_SECONDS = 15 * 60
MAX_PENDING = 5000                         # oldest challenges are dropped beyond this
WIDTH, HEIGHT = 260, 80

_lock = threading.Lock()
_pending: OrderedDict[str, tuple[str, float]] = OrderedDict()   # id -> (answer, expires_at)
_rng = random.SystemRandom()


def _prune(now: float) -> None:
    while _pending:
        cid, (_, expires) = next(iter(_pending.items()))
        if expires > now and len(_pending) <= MAX_PENDING:
            break
        _pending.popitem(last=False)


def new_challenge() -> str:
    """Create a challenge and return its id (for the session and the image URL)."""
    cid = secrets.token_urlsafe(16)
    answer = "".join(_rng.choice(ALPHABET) for _ in range(LENGTH))
    now = time.monotonic()
    with _lock:
        _pending[cid] = (answer, now + TTL_SECONDS)
        _prune(now)
    return cid


def check(cid: str | None, guess: str | None) -> bool:
    """True if `guess` solves challenge `cid`. Each challenge can only be checked once."""
    if not cid:
        return False
    with _lock:
        entry = _pending.pop(cid, None)
    if entry is None or entry[1] < time.monotonic():
        return False
    cleaned = "".join((guess or "").split()).upper()
    return hmac.compare_digest(cleaned.encode(), entry[0].encode())


def image_png(cid: str) -> bytes | None:
    """The challenge drawn as a PNG, or None if it doesn't exist (any more)."""
    with _lock:
        entry = _pending.get(cid)
    if entry is None or entry[1] < time.monotonic():
        return None
    return _draw(entry[0])


def _draw(text: str) -> bytes:
    rng = _rng
    img = Image.new("RGB", (WIDTH, HEIGHT), (rng.randint(225, 245), rng.randint(225, 245), rng.randint(225, 245)))
    draw = ImageDraw.Draw(img)

    # Background speckle.
    for _ in range(WIDTH * HEIGHT // 18):
        c = rng.randint(140, 215)
        draw.point((rng.randrange(WIDTH), rng.randrange(HEIGHT)), fill=(c, c, c))

    # Characters, each rotated, scaled and nudged on its own.
    slot = (WIDTH - 50) / len(text)
    for i, ch in enumerate(text):
        font = ImageFont.load_default(size=rng.randint(40, 50))
        glyph = Image.new("L", (70, 80), 0)
        ImageDraw.Draw(glyph).text((12, 2), ch, font=font, fill=255, stroke_width=1, stroke_fill=255)
        glyph = glyph.rotate(rng.uniform(-25, 25), resample=Image.Resampling.BICUBIC, expand=False)
        color = (rng.randint(10, 80), rng.randint(10, 80), rng.randint(40, 120))
        x = int(4 + i * slot + rng.uniform(-3, 3))
        y = int((HEIGHT - 80) / 2 + rng.uniform(-5, 5))
        img.paste(Image.new("RGB", glyph.size, color), (x, y), glyph)

    # Wavy strike-through lines in the text colors.
    for _ in range(3):
        amp, freq, phase = rng.uniform(4, 12), rng.uniform(0.02, 0.05), rng.uniform(0, math.tau)
        y0 = rng.uniform(HEIGHT * 0.3, HEIGHT * 0.7)
        pts = [(x, y0 + amp * math.sin(freq * x + phase)) for x in range(0, WIDTH, 4)]
        draw.line(pts, fill=(rng.randint(30, 110), rng.randint(30, 110), rng.randint(60, 140)), width=2)

    # A gentle horizontal wave over the whole image.
    out = Image.new("RGB", img.size)
    amp, freq, phase = rng.uniform(2, 4), rng.uniform(0.05, 0.09), rng.uniform(0, math.tau)
    for y in range(HEIGHT):
        shift = int(amp * math.sin(freq * y + phase))
        out.paste(img.crop((0, y, WIDTH, y + 1)), (shift, y))
    out = out.filter(ImageFilter.SMOOTH)

    buf = io.BytesIO()
    out.save(buf, "PNG", optimize=True)
    return buf.getvalue()
