"""Links in post content that point at a thread or reply we hold.

A thread's canonical address is its ActivityPub id on its own server. Content keeps those
addresses as written (so they federate unchanged); when a page is drawn, links to threads
and replies we have a copy of are pointed at that copy instead, with the original address
kept as the link's title. Outgoing objects also tag such links the FEP-e232 way, so other
servers know they point at fediverse objects and can do the same.
"""

from __future__ import annotations

import html
import re

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from .content import html_to_text
from .models import Post, Thread

AS_MEDIA_TYPE = 'application/ld+json; profile="https://www.w3.org/ns/activitystreams"'

# Sanitized HTML (nh3) always quotes attributes with double quotes.
_ANCHOR_RE = re.compile(r'<a\b([^>]*)>(.*?)</a>', re.S | re.I)
_HREF_RE = re.compile(r'\bhref="([^"]*)"', re.I)
_MAX_LINKS = 50


def _key(href: str) -> str:
    return href.split("#", 1)[0]


def _hrefs(html_text: str) -> list[str]:
    if "<a" not in (html_text or ""):
        return []
    out = []
    for attrs, _ in _ANCHOR_RE.findall(html_text):
        m = _HREF_RE.search(attrs)
        if m:
            href = html.unescape(m.group(1))
            if href.startswith(("http://", "https://")):
                out.append(_key(href))
    return list(dict.fromkeys(out))[:_MAX_LINKS]


def known_items(db: Session, hrefs: list[str]) -> dict[str, Thread | Post]:
    """The threads and replies (not deleted or held) these addresses name, by id or `url`."""
    if not hrefs:
        return {}
    found: dict[str, Thread | Post] = {}
    for model in (Thread, Post):
        rows = db.scalars(select(model).where(model.deleted.is_(False),
                                              or_(model.ap_id.in_(hrefs), model.url.in_(hrefs)))).all()
        for item in rows:
            if isinstance(item, Post) and item.thread.deleted:
                continue
            for href in (item.ap_id, item.url):
                if href in hrefs:
                    found.setdefault(href, item)
    return found


def local_path(item: Thread | Post) -> str:
    return f"/t/{item.id}" if isinstance(item, Thread) else f"/p/{item.id}"


def localize(db: Session, html_text: str) -> str:
    """Point links to threads and replies we hold at our copy."""
    found = known_items(db, _hrefs(html_text))
    if not found:
        return html_text

    def swap(m: re.Match) -> str:
        attrs, inner = m.group(1), m.group(2)
        href_m = _HREF_RE.search(attrs)
        if not href_m:
            return m.group(0)
        original = html.unescape(href_m.group(1))
        item = found.get(_key(original))
        if item is None:
            return m.group(0)
        new_attrs = attrs[:href_m.start()] + f'href="{local_path(item)}"' + attrs[href_m.end():]
        if not re.search(r'\btitle="', new_attrs, re.I):
            new_attrs += f' title="{html.escape(original)}"'
        return f"<a{new_attrs}>{inner}</a>"

    return _ANCHOR_RE.sub(swap, html_text)


def object_link_tags(db: Session, html_text: str) -> list[dict]:
    """FEP-e232 tags for links in `html_text` to threads and replies we hold."""
    found = known_items(db, _hrefs(html_text))
    if not found:
        return []
    tags, seen = [], set()
    for attrs, inner in _ANCHOR_RE.findall(html_text):
        href_m = _HREF_RE.search(attrs)
        item = found.get(_key(html.unescape(href_m.group(1)))) if href_m else None
        if item is None or item.ap_id in seen:
            continue
        seen.add(item.ap_id)
        tags.append({"type": "Link", "mediaType": AS_MEDIA_TYPE, "href": item.ap_id,
                     "name": html_to_text(inner) or item.ap_id})
    return tags
