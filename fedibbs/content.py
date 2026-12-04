"""Rendering of local Markdown and sanitizing of remote HTML."""

from __future__ import annotations

import html
import re

import markdown as md
import nh3

ALLOWED_TAGS = {
    "a", "p", "br", "hr", "strong", "b", "em", "i", "u", "s", "del", "code", "pre",
    "blockquote", "ul", "ol", "li", "h1", "h2", "h3", "h4", "h5", "h6", "span",
    "sup", "sub", "table", "thead", "tbody", "tr", "th", "td", "img",
}
ALLOWED_ATTRS = {
    "a": {"href", "title"},
    "img": {"src", "alt", "title"},
    "span": {"class"},
    "code": {"class"},
    "th": {"align"},
    "td": {"align"},
}


def sanitize_html(raw: str | None) -> str:
    if not raw:
        return ""
    return nh3.clean(
        raw,
        tags=ALLOWED_TAGS,
        attributes=ALLOWED_ATTRS,
        url_schemes={"http", "https", "mailto"},
        link_rel="nofollow noopener noreferrer",
    )


def render_markdown(source: str) -> str:
    # Raw HTML in the source is allowed through Markdown, then everything is
    # reduced to the safe allow-list by the sanitizer.
    rendered = md.markdown(
        source,
        extensions=["fenced_code", "tables", "sane_lists", "nl2br"],
        output_format="html",
    )
    return sanitize_html(rendered)


_TAG_RE = re.compile(r"<[^>]+>")


def excerpt(html_text: str, length: int = 160) -> str:
    text = html.unescape(_TAG_RE.sub(" ", html_text or ""))
    text = " ".join(text.split())
    return text if len(text) <= length else text[: length - 1] + "…"
