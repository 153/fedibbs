"""The colour themes a reader can pick. The colours themselves are in static/style.css, one
`[data-theme=...]` block each; this list is what the pickers offer and what the server accepts."""

from __future__ import annotations

from .i18n import N_

# key, name, short description. "auto" follows the reader's system light/dark setting.
THEMES: list[tuple[str, str, str]] = [
    ("auto", N_("Automatic"), N_("Light or dark, following your device")),
    ("light", N_("Light"), N_("Cool greys and orange-red")),
    ("dark", N_("Dark"), N_("Easy on the eyes at night")),
    ("paper", N_("Paper"), N_("Warm cream with a serif font")),
    ("terminal", N_("Terminal"), N_("Green phosphor, monospace, square corners")),
    ("amber", N_("Amber"), N_("Amber phosphor, monospace, square corners")),
    ("contrast", N_("High contrast"), N_("Black and white, yellow links, underlined")),
]

KEYS = [key for key, _, _ in THEMES]
DARK = {"dark", "terminal", "amber", "contrast"}


def valid(key: str | None) -> str | None:
    """`key` if it names a theme, else None."""
    return key if key in KEYS else None


# ---- accent colours ------------------------------------------------------------------
# A reader can replace their theme's accent (links, buttons, highlights) with any colour.
# It's served as a small stylesheet (/accent/<hex>.css; the CSP allows no inline styles)
# that keeps the colour's hue but darkens or lightens it until links are readable on each
# theme's backgrounds.

# The quick picks in Settings. Each needs a `.chip.c<hex>` rule in style.css (no inline styles).
ACCENT_PRESETS: list[tuple[str, str]] = [
    ("e2653f", N_("Orange-red")), ("2d5fd3", N_("Blue")), ("7b4fd6", N_("Violet")), ("d23f8f", N_("Pink")),
    ("d9731a", N_("Orange")), ("2f9a4a", N_("Green")), ("13908f", N_("Teal")), ("5a6b85", N_("Slate")),
]


def valid_accent(value: str | None) -> str | None:
    """A colour as six lower-case hex digits ("#3D7CFF" -> "3d7cff"), or None."""
    text = (value or "").strip().lstrip("#").lower()
    return text if len(text) == 6 and all(c in "0123456789abcdef" for c in text) else None


def _rgb(hex6: str) -> tuple[float, float, float]:
    return tuple(int(hex6[i:i + 2], 16) / 255 for i in (0, 2, 4))  # type: ignore[return-value]


def _hex(rgb: tuple[float, float, float]) -> str:
    return "#" + "".join(f"{round(max(0.0, min(1.0, c)) * 255):02x}" for c in rgb)


def _luminance(hex6: str) -> float:
    def lin(c: float) -> float:
        return c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4
    r, g, b = (lin(c) for c in _rgb(hex6.lstrip("#")))
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


def contrast(a: str, b: str) -> float:
    la, lb = sorted((_luminance(a), _luminance(b)), reverse=True)
    return (la + 0.05) / (lb + 0.05)


def _readable(hex6: str, backgrounds: list[str], target: float, lighten: bool) -> str:
    """`hex6`, darkened or lightened (same hue) until it has `target` contrast with every background."""
    import colorsys
    h, l, s = colorsys.rgb_to_hls(*_rgb(hex6))
    for _ in range(101):
        colour = _hex(colorsys.hls_to_rgb(h, l, s))
        if all(contrast(colour, bg) >= target for bg in backgrounds):
            return colour
        l = min(1.0, l + 0.01) if lighten else max(0.0, l - 0.01)
    return "#ffffff" if lighten else "#000000"


def _ink(colour: str) -> str:
    """Text colour for buttons filled with `colour`."""
    return "#ffffff" if contrast(colour, "#ffffff") >= contrast(colour, "#000000") else "#000000"


LIGHT_BACKGROUNDS = ["#ffffff", "#f4f5f7", "#fbf7ee", "#f1eadc"]      # light and paper: panels and page
DARK_BACKGROUNDS = ["#1d2027", "#14161b", "#0a100a", "#120c02"]        # dark, terminal, amber
_LIGHT = "[data-theme=light], [data-theme=paper], [data-theme=auto], :root:not([data-theme])"
_DARK = "[data-theme=dark], [data-theme=terminal], [data-theme=amber]"


def site_accent_css(hex6: str) -> str:
    """The site's own accent, for the plain themes (light, dark, automatic): the others keep their
    colours. Also the logo's colour, in every theme."""
    light = _readable(hex6, LIGHT_BACKGROUNDS[:2], 4.5, lighten=False)
    dark = _readable(hex6, DARK_BACKGROUNDS[:2], 4.5, lighten=True)

    def block(selector: str, colour: str, tag: int) -> str:
        return (f"{selector} {{\n  --accent: {colour}; --accent-ink: {_ink(colour)};\n"
                f"  --tag: color-mix(in srgb, {colour} {tag}%, var(--panel));\n}}\n")

    auto = "[data-theme=auto], :root:not([data-theme])"
    return (f"/* the site's accent #{hex6}: see fedibbs/themes.py */\n"
            f":root {{ --brand: #{hex6}; }}\n"
            + block(f"[data-theme=light], {auto}", light, 12)
            + block("[data-theme=dark]", dark, 18)
            + "@media (prefers-color-scheme: dark) {\n" + block(auto, dark, 18) + "}\n")


def accent_css(hex6: str) -> str:
    light = _readable(hex6, LIGHT_BACKGROUNDS, 4.5, lighten=False)
    dark = _readable(hex6, DARK_BACKGROUNDS, 4.5, lighten=True)
    bold = _readable(hex6, ["#000000", "#262626"], 7, lighten=True)  # high contrast: 7:1 on black

    def block(selector: str, colour: str, tag: int) -> str:
        return (f"{selector} {{\n  --accent: {colour}; --accent-ink: {_ink(colour)};\n"
                f"  --tag: color-mix(in srgb, {colour} {tag}%, var(--panel));\n}}\n")

    return (f"/* accent #{hex6}: see fedibbs/themes.py */\n"
            + block(_LIGHT, light, 12)
            + block(_DARK, dark, 18)
            + "@media (prefers-color-scheme: dark) {\n"
            + block("[data-theme=auto], :root:not([data-theme])", dark, 18)
            + "}\n"
            + f"[data-theme=contrast] {{ --accent: {bold}; --accent-ink: {_ink(bold)}; }}\n")
