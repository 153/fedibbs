"""The site's icon, an open ring in the site's accent colour: the favicon (SVG, and PNGs for
browsers and phones that want them) and the logo beside the site's name."""

from functools import lru_cache
from io import BytesIO

DEFAULT_ACCENT = "e2653f"
PNG_SIZES = (32, 180)


def favicon_svg(hex6: str) -> str:
    return ('<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32"><circle cx="16" cy="16" r="12.5" '
            f'fill="none" stroke="#{hex6}" stroke-width="5"/></svg>')


@lru_cache(maxsize=16)
def favicon_png(hex6: str, size: int) -> bytes:
    """The same ring as the SVG, drawn large and scaled down so its edges are smooth."""
    from PIL import Image, ImageDraw
    big = size * 8
    scale = big / 32
    img = Image.new("RGBA", (big, big), (0, 0, 0, 0))
    outer, width = (12.5 + 2.5) * scale, 5 * scale
    c = big / 2
    ImageDraw.Draw(img).ellipse((c - outer, c - outer, c + outer, c + outer), outline="#" + hex6,
                                width=round(width))
    out = BytesIO()
    img.resize((size, size), Image.LANCZOS).save(out, "PNG", optimize=True)
    return out.getvalue()
