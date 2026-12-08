"""Atom feeds (RFC 4287) for subforums and threads, for external feed readers."""

from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from datetime import datetime

from . import __version__
from .config import settings
from .models import Post, Subforum, Thread, User, utcnow

ATOM_NS = "http://www.w3.org/2005/Atom"
XML_NS = "http://www.w3.org/XML/1998/namespace"
ET.register_namespace("", ATOM_NS)

FEED_THREADS = 30   # newest threads in a subforum feed
FEED_POSTS = 50     # newest replies in a thread feed

# Characters XML 1.0 doesn't allow; remote content could contain them.
_INVALID_XML = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f￾￿]")


def _clean(text: str | None) -> str:
    return _INVALID_XML.sub("", text or "")


def _time(dt: datetime | None) -> str:
    return (dt or utcnow()).strftime("%Y-%m-%dT%H:%M:%SZ")


def _el(parent: ET.Element, tag: str, text: str | None = None, **attrs) -> ET.Element:
    el = ET.SubElement(parent, f"{{{ATOM_NS}}}{tag}", {k: _clean(v) for k, v in attrs.items()})
    if text is not None:
        el.text = _clean(text)
    return el


def _author(entry: ET.Element, user: User) -> None:
    author = _el(entry, "author")
    _el(author, "name", user.name)
    profile = f"/u/{user.username}" if user.local else f"/u/{user.username}@{user.domain}"
    _el(author, "uri", settings.base_url + profile)


def _feed(title: str, subtitle: str | None, page_url: str, feed_url: str, updated: datetime | None) -> ET.Element:
    feed = ET.Element(f"{{{ATOM_NS}}}feed", {f"{{{XML_NS}}}base": settings.base_url + "/"})
    _el(feed, "id", feed_url)
    _el(feed, "title", title)
    if subtitle:
        _el(feed, "subtitle", subtitle)
    _el(feed, "updated", _time(updated))
    _el(feed, "link", rel="alternate", type="text/html", href=page_url)
    _el(feed, "link", rel="self", type="application/atom+xml", href=feed_url)
    _el(feed, "generator", "fedibbs", uri="https://github.com/153/fedibbs", version=__version__)
    return feed


def _with_extras(item: Thread | Post) -> str:
    """Post HTML plus its attachment, for feed readers."""
    from html import escape
    html = item.content_html or ""
    if item.attachment_url:
        url = item.attachment_url
        url = settings.base_url + url if url.startswith("/") else url
        name = escape(item.attachment_name or "attachment")
        if (item.attachment_type or "").startswith("image/"):
            html += f'<p><img src="{escape(url)}" alt="{name}"></p>'
        else:
            html += f'<p><a href="{escape(url)}">{name}</a></p>'
    return html


def _entry(feed: ET.Element, *, id_: str, title: str, url: str, author: User, published: datetime,
           updated: datetime | None, html: str) -> None:
    entry = _el(feed, "entry")
    _el(entry, "id", id_)
    _el(entry, "title", title)
    _el(entry, "link", rel="alternate", type="text/html", href=url)
    _el(entry, "published", _time(published))
    _el(entry, "updated", _time(updated or published))
    _author(entry, author)
    # Content is (already sanitized) HTML, escaped as text: Atom's type="html".
    _el(entry, "content", html or "", type="html")


def _serialize(feed: ET.Element) -> bytes:
    return ET.tostring(feed, encoding="utf-8", xml_declaration=True)


def subforum_feed(sf: Subforum, threads: list[Thread], page_path: str) -> bytes:
    """Newest threads (by creation) in a subforum; each entry is the opening post."""
    base = settings.base_url
    updated = max((t.updated_at or t.created_at for t in threads), default=sf.created_at)
    title = sf.title or sf.name
    feed = _feed(f"{title} · {settings.instance_name}", None, base + page_path, base + page_path + "/feed.atom", updated)
    for t in threads:
        _entry(feed, id_=f"{base}/t/{t.id}", title=t.title, url=f"{base}/t/{t.id}", author=t.author,
               published=t.created_at, updated=t.updated_at, html=_with_extras(t))
    return _serialize(feed)


def thread_feed(thread: Thread, posts: list[Post]) -> bytes:
    """A thread's opening post plus its newest replies, newest first."""
    base = settings.base_url
    page = f"{base}/t/{thread.id}"
    newest = [p.updated_at or p.created_at for p in posts] + [thread.updated_at or thread.created_at]
    sf = thread.subforum
    feed = _feed(f"{thread.title} · {sf.title or sf.name}", f"Replies in “{thread.title}”",
                 page, page + "/feed.atom", max(newest))
    for p in posts:
        _entry(feed, id_=f"{base}/p/{p.id}", title=f"Re: {thread.title} — {p.author.name}",
               url=f"{base}/p/{p.id}", author=p.author, published=p.created_at, updated=p.updated_at,
               html=_with_extras(p))
    _entry(feed, id_=page, title=thread.title, url=page, author=thread.author,
           published=thread.created_at, updated=thread.updated_at, html=_with_extras(thread))
    return _serialize(feed)
