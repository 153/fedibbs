"""Custom CSS for a subforum, written by its moderators.

Moderators aren't necessarily admins, so what they write is checked and confined:

- Every selector is made to match only inside the page's content (`SCOPE`), never the site's
  header, footer or other pages. `:root`, `html`, `body` and `main` mean that content area.
  The element around it traps whatever is positioned outside it (see `main.themed` in style.css).
- Nothing can be loaded from anywhere: no url(), @import or @font-face, and no function that isn't
  on the list below. Besides fetching things, url() with attribute selectors could read secrets
  out of the page's forms.

Anything outside the subset is refused with an explanation rather than dropped, so what's saved is
what's used. The text is kept as it was typed and compiled when it's served.
"""

from __future__ import annotations

import re
from functools import lru_cache

from .i18n import _

MAX_LENGTH = 20_000
SCOPE = ".sf-style"

_GROUPING = {"media", "supports", "container"}          # hold rules of their own
_KEYFRAMES = {"keyframes", "-webkit-keyframes"}
_FUNCTIONS = set("""
    rgb rgba hsl hsla hwb lab lch oklab oklch color color-mix light-dark
    var env calc min max clamp round mod rem abs sign attr counter counters minmax repeat fit-content
    linear-gradient radial-gradient conic-gradient repeating-linear-gradient repeating-radial-gradient
    repeating-conic-gradient cubic-bezier steps linear
    matrix matrix3d translate translatex translatey translatez translate3d scale scalex scaley scalez scale3d
    rotate rotatex rotatey rotatez rotate3d skew skewx skewy perspective
    blur brightness contrast drop-shadow grayscale hue-rotate invert opacity saturate sepia
    inset circle ellipse polygon path rect xywh
    not is where has nth-child nth-last-child nth-of-type nth-last-of-type lang dir selector style
""".split())
_PAIRS = {"(": ")", "[": "]", "{": "}"}
_ROOT = re.compile(r"(?::root|:scope|html|body|main|\.sf-style)(?![\w-])", re.I)
_THEME = re.compile(r"""(?::root|html)?\[data-theme=["']?([a-z]+)["']?\](?=\s|$)""", re.I)
_FRAME = re.compile(r"(?:from|to|\d+(?:\.\d+)?%)", re.I)


class CssError(ValueError):
    """What's wrong with the CSS, in words for the moderator."""


def _line(text: str, i: int) -> int:
    return text.count("\n", 0, i) + 1


def _string_end(text: str, i: int) -> int:
    """Index just after the string that starts at `i`."""
    for j in range(i + 1, len(text)):
        if text[j] == text[i]:
            return j + 1
        if text[j] == "\n":
            break
    raise CssError(_("A quoted text isn't closed on line %(line)s.", line=_line(text, i)))


def _strip(text: str) -> tuple[str, str]:
    """The CSS without comments, and the same with quoted texts blanked out (same length)."""
    out, bare, i = [], [], 0
    while i < len(text):
        if text.startswith("/*", i):
            end = text.find("*/", i + 2)
            if end < 0:
                raise CssError(_("A comment isn't closed: it starts on line %(line)s.", line=_line(text, i)))
            gap = " " + "\n" * text.count("\n", i, end)     # keeps line numbers right
            out.append(gap)
            bare.append(gap)
            i = end + 2
        elif text[i] in "\"'":
            end = _string_end(text, i)
            out.append(text[i:end])
            bare.append('"' + " " * (end - i - 2) + '"')
            i = end
        else:
            out.append(text[i])
            bare.append(text[i])
            i += 1
    return "".join(out), "".join(bare)


def _find(bare: str, i: int, stops: str) -> int:
    """The first of `stops` from `i` on that isn't inside brackets, or the end."""
    open_: list[str] = []
    for j in range(i, len(bare)):
        c = bare[j]
        if not open_ and c in stops:
            return j
        if c in _PAIRS:
            open_.append(_PAIRS[c])
        elif c in ")]}":
            if not open_ or open_.pop() != c:
                raise CssError(_("There's a “%(char)s” too many on line %(line)s.", char=c, line=_line(bare, j)))
    if open_:
        raise CssError(_("A “%(char)s” is missing.", char=open_[-1]))
    return len(bare)


def _scoped(selector: str) -> str:
    """The selector, matching only inside the content area."""
    sel = " ".join(selector.split())
    if not sel:
        raise CssError(_("There's an empty selector (a comma too many?)."))
    if "&" in sel:
        raise CssError(_("Nested rules (&) aren't supported."))
    if sel[0] in ">+~|":
        raise CssError(_("“%(selector)s” can't start with “%(char)s”.", selector=sel[:60], char=sel[0]))
    theme = _THEME.match(sel)
    if theme:     # the reader's theme is on <html>
        rest = sel[theme.end():].strip()
        if rest[:1] in tuple(">+~|"):
            raise CssError(_("“%(selector)s” isn't supported.", selector=sel[:60]))
        return f"[data-theme={theme.group(1).lower()}] " + (_scoped(rest) if rest else SCOPE)
    while m := _ROOT.match(sel):
        rest = sel[m.end():]
        if rest[:1] == " " and _ROOT.match(rest[1:]):     # "body main .x" is the same as "main .x"
            sel = rest[1:]
            continue
        return SCOPE + rest
    return f"{SCOPE} {sel}"


def _rules(css: str, bare: str, start: int, end: int, frames: bool = False, depth: int = 0) -> list[str]:
    if depth > 4:
        raise CssError(_("Too many rules inside each other."))
    out, i = [], start
    while True:
        j = _find(bare[:end], i, "{;}")
        head = css[i:j].strip()
        if j >= end:
            if head:
                raise CssError(_("“%(rule)s” isn't followed by a { } block.", rule=head[:60]))
            return out
        if bare[j] == "}":
            raise CssError(_("There's a “}” too many on line %(line)s.", line=_line(css, j)))
        if bare[j] == ";":
            if head.startswith("@"):
                raise CssError(_("%(rule)s isn't allowed here.", rule=head.split()[0]))
            raise CssError(_("There's a stray “;” on line %(line)s.", line=_line(css, j)))
        close = _find(bare[:end], j + 1, "}")
        if close >= end:
            raise CssError(_("The “{” on line %(line)s isn't closed.", line=_line(css, j)))
        if head.startswith("@"):
            name = re.match(r"@([\w-]*)", head).group(1).lower()
            if name in _KEYFRAMES and not frames:
                inner = _rules(css, bare, j + 1, close, frames=True, depth=depth + 1)
            elif name in _GROUPING and not frames:
                inner = _rules(css, bare, j + 1, close, depth=depth + 1)
            else:
                raise CssError(_("@%(name)s isn't allowed here.", name=name))
            out.append(head + " {\n" + "\n".join(inner) + "\n}")
        else:
            if "{" in bare[j + 1:close] or "@" in bare[j + 1:close]:
                raise CssError(_("Rules inside rules aren't supported (line %(line)s).", line=_line(css, j)))
            selectors, k = [], i
            while k <= j:
                comma = _find(bare[:j], k, ",")
                part = css[k:comma].strip()
                if frames:
                    if not _FRAME.fullmatch(part):
                        raise CssError(_("“%(part)s” isn't a keyframe: use from, to or a percentage.", part=part[:60]))
                    selectors.append(part)
                else:
                    selectors.append(_scoped(part))
                k = comma + 1
                if comma >= j:
                    break
            out.append(", ".join(selectors) + " {" + css[j + 1:close].rstrip() + " }")
        i = close + 1


@lru_cache(maxsize=64)
def compile_css(text: str) -> str:
    """The stylesheet to serve. Raises CssError if it has something that isn't allowed."""
    text = re.sub(r"\r\n?|\f", "\n", text or "")
    if len(text) > MAX_LENGTH:
        raise CssError(_("That's too long (max %(max)s characters).", max=MAX_LENGTH))
    if "\\" in text:
        raise CssError(_("Backslashes aren't allowed: type the character itself."))
    if "\0" in text or "<!--" in text or "-->" in text:
        raise CssError(_("Leave out <!-- and -->: only CSS goes here."))
    css, bare = _strip(text)
    for m in re.finditer(r"([\w-]+)\(", bare):
        if m.group(1).lower() not in _FUNCTIONS:
            why = " " + _("Nothing can be loaded from an address.") if m.group(1).lower() == "url" else ""
            raise CssError(_("%(name)s() isn't allowed (line %(line)s).%(why)s", name=m.group(1), line=_line(bare, m.start()), why=why))
    return "\n".join(_rules(css, bare, 0, len(css))) + "\n"
