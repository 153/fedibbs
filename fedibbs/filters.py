"""Word filters: the blocked and held word lists from the settings, matched against post text."""

from __future__ import annotations

import re
from functools import lru_cache


@lru_cache(maxsize=8)
def _pattern(words: tuple[str, ...]) -> re.Pattern | None:
    """One regex for the whole list: each entry is a whole word or phrase (any whitespace between
    words), case-insensitive; a trailing * matches the start of a word."""
    parts = []
    for w in words:
        prefix = w.endswith("*")
        body = r"\s+".join(re.escape(piece) for piece in w.rstrip("*").split())
        if body:
            parts.append(r"(?<!\w)" + body + (r"\w*" if prefix else r"(?!\w)"))
    return re.compile("|".join(parts), re.IGNORECASE) if parts else None


def first_match(words: list[str], *texts: str | None) -> str | None:
    """The first listed word or phrase found in any of `texts`, as written there; None if none is."""
    pattern = _pattern(tuple(words))
    if pattern is None:
        return None
    for text in texts:
        if text:
            m = pattern.search(text)
            if m:
                return m.group(0)
    return None
