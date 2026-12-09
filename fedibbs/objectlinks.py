"""Links in post content that point at a thread or reply we hold.

A thread's canonical address is its ActivityPub id on its own server. Content keeps those
addresses as written (so they federate unchanged); when a page is drawn, links to threads
and replies we have a copy of are pointed at that copy instead, with the original address
kept as the link's title. Outgoing objects also tag such links the FEP-e232 way, so other
servers know they point at fediverse objects and can do the same.

Incoming FEP-e232 tags name the object a link points at even when the content links to some
other address for it (its web page, say). They're kept per thread or reply as `object_links`,
JSON {address in content: object id}, and consulted along with the addresses themselves.
"""

from __future__ import annotations

import html
import json
import re

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from .content import html_to_text
from .models import Post, Thread

AS_MEDIA_TYPE = 'application/ld+json; profile="https://www.w3.org/ns/activitystreams"'
# FEP-e232 says to treat application/activity+json as the same thing.
_AS_MEDIA_TYPES = {"application/ld+json;profile=https://www.w3.org/ns/activitystreams",
                   "application/activity+json"}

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


def _lookup(db: Session, hrefs: list[str]) -> dict[str, Thread | Post]:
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


def known_items(db: Session, hrefs: list[str], aliases: dict[str, str] | None = None) -> dict[str, Thread | Post]:
    """{address: thread or reply we hold}, for addresses naming one directly or, through
    `aliases` (from FEP-e232 tags), naming an object id we hold."""
    aliases = aliases or {}
    wanted = list(dict.fromkeys([*hrefs, *(aliases[h] for h in hrefs if h in aliases)]))
    direct = _lookup(db, wanted)
    found = {}
    for href in hrefs:
        item = direct.get(href) or direct.get(aliases.get(href, ""))
        if item is not None:
            found[href] = item
    return found


def parse_aliases(value: str | None) -> dict[str, str]:
    """An item's stored `object_links`."""
    if not value:
        return {}
    try:
        data = json.loads(value)
    except ValueError:
        return {}
    if not isinstance(data, dict):
        return {}
    return {k: v for k, v in data.items() if isinstance(k, str) and isinstance(v, str)}


def _is_object_link(tag) -> bool:
    if not isinstance(tag, dict) or tag.get("type") != "Link":
        return False
    media_type = tag.get("mediaType")
    if not isinstance(media_type, str):
        return False
    return re.sub(r'[\s"]', "", media_type).lower() in _AS_MEDIA_TYPES


def aliases_from_tags(tags: list, html_text: str) -> str | None:
    """`object_links` for a remote object: each link in its content that an FEP-e232 tag
    names a different object id for, as JSON, or None. A tag goes with a link when its
    `name` is the link's text, or (as in quote posts, "RE: <address>") the address."""
    object_links = []
    for tag in tags or []:
        if not _is_object_link(tag):
            continue
        href, name = tag.get("href"), tag.get("name")
        if isinstance(href, str) and href.startswith(("https://", "http://")) and len(href) <= 2048:
            name = name.strip() if isinstance(name, str) else ""
            object_links.append((href, name, name[3:].strip() if name.upper().startswith("RE:") else name))
    if not object_links or "<a" not in (html_text or ""):
        return None
    aliases: dict[str, str] = {}
    for attrs, inner in _ANCHOR_RE.findall(html_text):
        href_m = _HREF_RE.search(attrs)
        if not href_m:
            continue
        address = html.unescape(href_m.group(1))
        key, text = _key(address), html_to_text(inner).strip()
        for target, name, bare in object_links:
            if key == _key(target):
                break   # the content already links to the object itself
            if name and (name == text or (bare and bare in (text, address, key))):
                if key not in aliases and len(aliases) < _MAX_LINKS:
                    aliases[key] = target
                break
    return json.dumps(aliases) if aliases else None


def local_path(item: Thread | Post) -> str:
    return f"/t/{item.id}" if isinstance(item, Thread) else f"/p/{item.id}"


def localize(db: Session, html_text: str, aliases: dict[str, str] | None = None) -> str:
    """Point links to threads and replies we hold at our copy."""
    found = known_items(db, _hrefs(html_text), aliases)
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


def object_link_tags(db: Session, html_text: str, aliases: dict[str, str] | None = None) -> list[dict]:
    """FEP-e232 tags for links in `html_text` to threads and replies we hold."""
    found = known_items(db, _hrefs(html_text), aliases)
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
