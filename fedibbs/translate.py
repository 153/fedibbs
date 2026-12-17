"""Keeps the translation files in step with the code: `python -m fedibbs translations [--add CODE]`.

Collects every text marked for translation and updates translations/<code>/messages.po with it. New
texts are added empty, so they show in English until somebody translates them; texts that are no longer
used are dropped. Run it after changing what the interface says."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

from babel import Locale
from babel.messages.catalog import Catalog
from babel.messages.extract import extract_from_dir
from babel.messages.pofile import read_po, write_po

from . import i18n

ROOT = Path(__file__).resolve().parent
METHODS = [("**.py", "python"), ("templates/**.html", "jinja2"), ("static/**.js", "javascript")]
OPTIONS = {"templates/**.html": {"extensions": "jinja2.ext.loopcontrols", "encoding": "utf-8", "silent": "false"},
           "**.py": {"encoding": "utf-8"}, "static/**.js": {"encoding": "utf-8"}}
# Where Babel's own rule asks translators for more forms than the interface needs: its French has a
# third one for exact millions.
PLURALS = {"fr": "nplurals=2; plural=(n > 1)"}
KEYWORDS = {"_": None, "N_": None, "ngettext": (1, 2)}


def collect() -> Catalog:
    """Every text in the code that's marked for translation."""
    catalog = Catalog(project="fedibbs", version="1")
    for path, _line, message, _comments, _context in extract_from_dir(
            str(ROOT), METHODS, OPTIONS, keywords=KEYWORDS, strip_comment_tags=True):
        catalog.add(message, None, [(path.replace("\\", "/"), None)])
    for message in catalog:      # a text used twice in a file names it once
        message.locations = sorted(set(message.locations))
    return catalog


def update(add: str | None = None) -> list[tuple[str, int, int]]:
    """Update every language's file (and start one for `add`): (code, texts translated, texts in all)."""
    if add:
        Locale.parse(add, sep="-")       # a mistyped code raises
    template = collect()
    result = []
    for code in [c for c in i18n.languages() if c != i18n.SOURCE] + ([add] if add and add not in i18n.languages() else []):
        path = i18n.DIRECTORY / code / "messages.po"
        locale = code.replace("-", "_")
        if path.exists():
            with open(path, "rb") as f:
                catalog = read_po(f, locale=locale)
        else:
            catalog = Catalog(locale=locale, project="fedibbs", fuzzy=False,
                              revision_date=datetime.now(timezone.utc), last_translator="", language_team="")
            if code in PLURALS:
                catalog.mime_headers = [("Plural-Forms", PLURALS[code])]
        template.creation_date = catalog.creation_date      # so a run that changes nothing writes nothing
        catalog.update(template, no_fuzzy_matching=True)
        catalog.obsolete.clear()
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "wb") as f:
            write_po(f, catalog, width=110, sort_output=False, omit_header=False)
        texts = [m for m in catalog if m.id]
        result.append((code, sum(1 for m in texts if _done(m)), len(texts)))
    return result


def _done(message) -> bool:
    return bool(message.string) and not message.fuzzy and (isinstance(message.string, str) or all(message.string))
