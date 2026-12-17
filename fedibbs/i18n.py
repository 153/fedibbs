"""The interface in other languages.

Each language is one gettext file, translations/<code>/messages.po, read when first needed (there's
nothing to compile). Text in the code is English and marked with `_()` or `ngettext()`; what has no
translation stays English. `python -m fedibbs translations` updates the files from the code.

Only what a reader is shown is translated: not posts, nor what's kept for others or sent to them
(reasons in the moderation log, reports, anything that federates)."""

from __future__ import annotations

import io
import logging
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import date
from functools import lru_cache
from pathlib import Path

from babel import Locale
from babel.dates import format_date
from babel.messages.mofile import write_mo
from babel.messages.pofile import read_po
from babel.support import NullTranslations, Translations

log = logging.getLogger("fedibbs")

DIRECTORY = Path(__file__).resolve().parent / "translations"
SOURCE = "en"
COOKIE = "lang"


class _Choice:
    """The language of the request being answered. A request keeps one of these throughout, so that
    finding out who's asking (in another thread) can still change it."""

    def __init__(self, code: str):
        self.code = code


_current: ContextVar[_Choice | None] = ContextVar("language", default=None)


@lru_cache
def languages() -> dict[str, str]:
    """The languages there are: code -> its own name, English first."""
    codes = sorted(p.parent.name for p in DIRECTORY.glob("*/messages.po"))
    return {c: _own_name(c) for c in [SOURCE, *codes]}


def _own_name(code: str) -> str:
    if code == "id":        # Babel's "Indonesia" is also the country
        return "Bahasa Indonesia"
    name = Locale.parse(code, sep="-").get_display_name(code.replace("-", "_")) or code
    return name[:1].upper() + name[1:]


def valid(code: str | None) -> str | None:
    """`code` if there's a translation for it, else None."""
    return code if code in languages() else None


def from_header(accept: str | None) -> str | None:
    """The best of our languages for an Accept-Language header: "de-AT, en;q=0.5" -> "de"."""
    wanted = []
    for part in (accept or "").split(","):
        tag, _sep, q = part.partition(";q=")
        try:
            weight = float(q) if q else 1.0
        except ValueError:
            weight = 0.0
        if weight > 0:
            wanted.append((-weight, tag.strip().lower()))
    ours = {c.lower(): c for c in languages()}
    for _weight, tag in sorted(wanted, key=lambda w: w[0]):
        while tag:
            if tag in ours:
                return ours[tag]
            tag = tag.rpartition("-")[0]
    return None


def current() -> str:
    choice = _current.get()
    return choice.code if choice else SOURCE


def choose(code: str | None) -> None:
    """Answer the present request in `code`, if we have it."""
    choice = _current.get()
    if choice is not None and valid(code):
        choice.code = code


@contextmanager
def using(code: str):
    """Text in `code` for a while; `using(SOURCE)` for what's kept or sent to others."""
    token = _current.set(_Choice(code))
    try:
        yield
    finally:
        _current.reset(token)


@lru_cache
def _messages(code: str):
    with open(DIRECTORY / code / "messages.po", "rb") as f:
        return read_po(f, locale=code.replace("-", "_"))


@lru_cache
def _script_texts(code: str) -> dict[str, str]:
    return {m.id: m.string for m in _messages(code)
            if isinstance(m.id, str) and m.id and m.string and not m.fuzzy
            and any(path.endswith(".js") for path, _line in m.locations)}


def script_texts() -> dict[str, str]:
    """What static/site.js says, translated: English -> the reader's language."""
    return {} if current() == SOURCE else _script_texts(current())


@lru_cache
def _catalog(code: str) -> NullTranslations:
    if code == SOURCE:
        return NullTranslations()
    try:
        compiled = io.BytesIO()
        write_mo(compiled, _messages(code))
        compiled.seek(0)
        return Translations(compiled)
    except Exception as e:
        log.error("can't read the %s translation: %s", code, e)
        return NullTranslations()


def _(message: str, **values) -> str:
    """`message` in the reader's language, with its %(name)s filled in."""
    text = _catalog(current()).gettext(message)
    return text % values if values else text


def plural(one: str, many: str, n: int) -> str:
    """The form of a text for `n` things."""
    return _catalog(current()).ngettext(one, many, n)


def ngettext(one: str, many: str, n: int, **values) -> str:
    """The form for `n`, which the text can show as %(num)s."""
    return plural(one, many, n) % {"num": n, **values}


def N_(message: str) -> str:
    """Marks text that's translated later, where it's shown."""
    return message


def format_day(d: date) -> str:
    return format_date(d, "medium", locale=current().replace("-", "_"))


class LanguageMiddleware:
    """Picks the language: the reader's cookie, else their browser's, else the site's. A logged-in
    reader's own setting comes on top, once they're known (see web.deps.current_user)."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        from starlette.requests import HTTPConnection

        from .config import settings
        conn = HTTPConnection(scope)
        code = (valid(conn.cookies.get(COOKIE)) or from_header(conn.headers.get("accept-language"))
                or valid(settings.default_language) or SOURCE)
        token = _current.set(_Choice(code))
        try:
            await self.app(scope, receive, send)
        finally:
            _current.reset(token)
