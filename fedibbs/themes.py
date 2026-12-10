"""The colour themes a reader can pick. The colours themselves are in static/style.css, one
`[data-theme=...]` block each; this list is what the pickers offer and what the server accepts."""

from __future__ import annotations

# key, name, short description. "auto" follows the reader's system light/dark setting.
THEMES: list[tuple[str, str, str]] = [
    ("auto", "Automatic", "Light or dark, following your device"),
    ("light", "Light", "Cool greys and blue"),
    ("dark", "Dark", "Easy on the eyes at night"),
    ("paper", "Paper", "Warm cream with a serif font"),
    ("terminal", "Terminal", "Green phosphor, monospace, square corners"),
    ("amber", "Amber", "Amber phosphor, monospace, square corners"),
    ("contrast", "High contrast", "Black and white, yellow links, underlined"),
]

KEYS = [key for key, _, _ in THEMES]
DARK = {"dark", "terminal", "amber", "contrast"}


def valid(key: str | None) -> str | None:
    """`key` if it names a theme, else None."""
    return key if key in KEYS else None
