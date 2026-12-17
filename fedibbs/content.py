"""Rendering of local posts (Markdown or BBCode) and sanitizing of remote HTML.

Both formats end up as HTML that goes through the same sanitizer, so neither can
produce anything the other couldn't.
"""

from __future__ import annotations

import html
import re
from html.parser import HTMLParser
from urllib.parse import quote as urlquote

import nh3
from markdown_it import MarkdownIt
from markdown_it.rules_inline import StateInline
from mdit_py_plugins.container import container_plugin
from typing import Callable

from .config import settings

FORMATS = ("markdown", "bbcode")
DEFAULT_FORMAT = "markdown"

ALLOWED_TAGS = {
    "a", "p", "br", "hr", "strong", "b", "em", "i", "u", "s", "del", "code", "pre",
    "blockquote", "ul", "ol", "li", "h1", "h2", "h3", "h4", "h5", "h6", "span",
    "sup", "sub", "table", "thead", "tbody", "tr", "th", "td", "img",
    "details", "summary",
}
ALLOWED_ATTRS = {
    "a": {"href", "title", "class"},
    "img": {"src", "alt", "title", "class"},
    "span": {"class"},
    "code": {"class"},
    "th": {"align"},
    "td": {"align"},
    "details": {"class"},
}

# A username as it appears in a quote header: "alice" or "alice@other.server".
NAME_RE = r"[A-Za-z0-9_.\-]+(?:@[A-Za-z0-9_.\-]+(?::\d+)?)?"


def normalize_format(fmt: str | None) -> str:
    return fmt if fmt in FORMATS else DEFAULT_FORMAT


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


MentionLookup = Callable[[str], "str | None"]


def render(source: str, fmt: str | None = DEFAULT_FORMAT, mention_lookup: MentionLookup | None = None) -> str:
    """Render a local post body in the given format to sanitized HTML.

    `mention_lookup(name)` returns the profile URL (ActivityPub id) for "name" or
    "name@domain", or None; known @mentions become links to it.
    """
    if not source or not source.strip():
        return ""
    if normalize_format(fmt) == "bbcode":
        out = sanitize_html(render_bbcode_unsafe(source))
    else:
        out = render_markdown(source)
    out = autolink(out)
    from .smilies import add_smilies
    out = add_smilies(out)
    return link_mentions(out, mention_lookup) if mention_lookup else out


def _quote_header(name: str) -> str:
    """'alice wrote:' with the name linked to the profile (absolute, so it works once federated)."""
    href = settings.base_url + "/u/" + urlquote(name, safe="@.:-_")
    return f'<span class="quote-author"><a href="{href}">{html.escape(name)}</a> wrote:</span>'


# ---- Markdown -----------------------------------------------------------------------


# CommonMark, as Lemmy, Mbin and most of the fediverse render it (markdown-it), plus:
# tables and ~~strikethrough~~ (GitHub style), a line break wherever the writer pressed Enter,
# Lemmy's "::: spoiler" blocks and "||inline spoilers||". Raw HTML is let through here and
# reduced to the allow-list by the sanitizer afterwards.


def _spoiler_inline(state: StateInline, silent: bool) -> bool:
    """||hidden *text*|| -> <span class="spoiler">hidden <em>text</em></span>"""
    start = state.pos
    if not state.src.startswith("||", start):
        return False
    end = state.src.find("||", start + 2, state.posMax)
    if end <= start + 2:
        return False
    if not silent:
        state.push("spoiler_open", "span", 1).attrSet("class", "spoiler")
        old_max = state.posMax
        state.pos, state.posMax = start + 2, end
        state.md.inline.tokenize(state)
        state.posMax = old_max
        state.push("spoiler_close", "span", -1)
    state.pos = end + 2
    return True


def _render_spoiler_block(self, tokens, idx, options, env) -> str:
    """::: spoiler Optional title / hidden *markdown* / ::: -> <details> with a <summary>."""
    tok = tokens[idx]
    if tok.nesting == 1:
        title = tok.info.strip()[len("spoiler"):].strip() or "Spoiler"
        return f'<details class="spoiler"><summary>{html.escape(title)}</summary>\n'
    return "</details>\n"


_md = (
    MarkdownIt("commonmark", {"breaks": True, "html": True})
    .enable(["table", "strikethrough"])
    .use(container_plugin, "spoiler", render=_render_spoiler_block)
)
_md.inline.add_terminator_char("|")   # so plain text stops where a spoiler might start
_md.inline.ruler.before("emphasis", "fedibbs_spoiler", _spoiler_inline)
# ~~text~~ as <del>, as fedibbs has always sent it (markdown-it's default is <s>).
_md.add_render_rule("s_open", lambda self, tokens, idx, options, env: "<del>")
_md.add_render_rule("s_close", lambda self, tokens, idx, options, env: "</del>")


# "> @alice" as the first line of a blockquote becomes an "alice wrote:" header.
_MD_QUOTE_RE = re.compile(
    r"<blockquote>\s*<p>@(" + NAME_RE + r")\s*(?:(<br\s*/?>\s*)|(</p>\s*<p>)|(</p>))"
)


def _md_quote_headers(rendered: str) -> str:
    def repl(m):
        head = "<blockquote>" + _quote_header(m.group(1))
        return head if m.group(4) else head + "<p>"
    return _MD_QUOTE_RE.sub(repl, rendered)


def render_markdown(source: str) -> str:
    return sanitize_html(_md_quote_headers(_md.render(source).rstrip("\n")))


# ---- BBCode -------------------------------------------------------------------------

_BB_TAG_RE = re.compile(r"\[(/?)(\*|[A-Za-z]+)(?:=([^\]\n]*))?\]")
_BB_TAGS = {"b", "i", "u", "s", "url", "img", "quote", "code", "spoiler", "list", "*"}
_BB_BLOCK = {"quote", "code", "spoiler", "list", "*"}
# Absolute http(s)/mailto URLs, or a path on this site ("/static/x.png", but not "//other.host").
_SAFE_URL_RE = re.compile(r"^(https?://|mailto:|/(?!/))[^\s\"'<>]+$", re.I)


class _Node:
    __slots__ = ("name", "arg", "raw", "children")

    def __init__(self, name: str | None, arg: str | None = None, raw: str = ""):
        self.name, self.arg, self.raw, self.children = name, arg, raw, []


def _bb_parse(text: str) -> _Node:
    root = _Node(None)
    stack = [root]
    pos = 0
    for m in _BB_TAG_RE.finditer(text):
        if m.start() > pos:
            stack[-1].children.append(text[pos:m.start()])
        pos = m.end()
        closing, name, arg = m.group(1) == "/", m.group(2).lower(), m.group(3)
        top = stack[-1]
        # Inside [code] everything is literal until [/code].
        if top.name == "code" and not (closing and name == "code"):
            top.children.append(m.group(0))
            continue
        if name not in _BB_TAGS:
            top.children.append(m.group(0))
            continue
        if not closing:
            if name == "*":
                if top.name == "*":          # a new item ends the previous one
                    stack.pop()
                    top = stack[-1]
                if top.name != "list":       # [*] only means something in a list
                    top.children.append(m.group(0))
                    continue
            node = _Node(name, arg, m.group(0))
            top.children.append(node)
            stack.append(node)
            continue
        # closing tag: close back to the matching open tag, if there is one
        for i in range(len(stack) - 1, 0, -1):
            if stack[i].name == name:
                del stack[i:]
                break
        else:
            top.children.append(m.group(0))
    if pos < len(text):
        stack[-1].children.append(text[pos:])
    # Tags never closed are shown as typed (except list items, closed by their list).
    for node in stack[1:]:
        if node.name != "*":
            node.name = "unclosed"
    return root


def _bb_text(s: str) -> str:
    return html.escape(s, quote=False).replace("\n", "<br>\n")


def _bb_plain(node) -> str:
    if isinstance(node, str):
        return node
    return "".join(_bb_plain(c) for c in node.children)


def _bb_inner(node: _Node) -> str:
    children = list(node.children)
    # Ignore one newline just inside block tags, so tags on their own lines don't add blank lines.
    if node.name in _BB_BLOCK:
        if children and isinstance(children[0], str):
            children[0] = children[0][1:] if children[0].startswith("\n") else children[0]
        if children and isinstance(children[-1], str):
            children[-1] = children[-1][:-1] if children[-1].endswith("\n") else children[-1]
    out = []
    after_block = False
    for c in children:
        if isinstance(c, str):
            if after_block and c.startswith("\n"):
                c = c[1:]
            if node.name == "list":
                c = c.strip()   # stray text between list items
            out.append(_bb_text(c))
            after_block = False
        else:
            out.append(_bb_node(c))
            after_block = c.name in _BB_BLOCK
    return "".join(out)


def _bb_node(n: _Node) -> str:
    name, arg = n.name, (n.arg or "").strip().strip('"').strip("'").strip()
    if name == "unclosed":
        return _bb_text(n.raw) + _bb_inner(n)
    if name in ("b", "i", "u", "s"):
        tag = {"b": "strong", "i": "em", "u": "u", "s": "del"}[name]
        return f"<{tag}>{_bb_inner(n)}</{tag}>"
    if name == "url":
        href = arg or _bb_plain(n).strip()
        label = _bb_inner(n) if n.children else html.escape(href)
        if not _SAFE_URL_RE.match(href):
            return label
        return f'<a href="{html.escape(href)}">{label}</a>'
    if name == "img":
        src = _bb_plain(n).strip()
        if not _SAFE_URL_RE.match(src) or src.lower().startswith("mailto:"):
            return _bb_text(n.raw + _bb_plain(n) + "[/img]")
        return f'<img src="{html.escape(src)}" alt="">'
    if name == "code":
        body = _bb_plain(n)
        body = body[1:] if body.startswith("\n") else body
        body = body[:-1] if body.endswith("\n") else body
        return f"<pre><code>{html.escape(body, quote=False)}</code></pre>"
    if name == "quote":
        # phpBB writes [quote="alice" post_id=1 ...]; use the first word as the name.
        who = arg.split('"')[0].split()[0] if arg.split() else ""
        if who and re.fullmatch(NAME_RE, who):
            head = _quote_header(who)
        elif who:
            head = f'<span class="quote-author">{html.escape(who)} wrote:</span>'
        else:
            head = ""
        return f"<blockquote>{head}{_bb_inner(n)}</blockquote>"
    if name == "spoiler":
        title = html.escape(arg or "Spoiler")
        return f'<details class="spoiler"><summary>{title}</summary>{_bb_inner(n)}</details>'
    if name == "list":
        tag = "ol" if arg in ("1", "a", "A", "i", "I") else "ul"
        return f"<{tag}>{_bb_inner(n)}</{tag}>"
    if name == "*":
        return f"<li>{_bb_inner(n)}</li>"
    return _bb_text(n.raw) + _bb_inner(n)


def render_bbcode_unsafe(source: str) -> str:
    """BBCode -> HTML. Not yet sanitized: call render() instead."""
    root = _bb_parse(source.replace("\r\n", "\n"))
    root.name = None
    return _bb_inner(root)


# ---- @mentions ----------------------------------------------------------------------

MENTION_RE = re.compile(
    r"(?<![\w.@/&#-])@([A-Za-z0-9_]+(?:@[A-Za-z0-9](?:[A-Za-z0-9.\-]*[A-Za-z0-9])?(?::\d+)?)?)"
)
_SPLIT_TAGS_RE = re.compile(r"(<[^>]+>)")
_SKIP_TAG_RE = re.compile(r"<(/?)(a|code|pre)\b", re.I)


def link_mentions(html_text: str, lookup: MentionLookup) -> str:
    """Turn @name / @name@domain in text (not inside links or code) into profile links."""
    out, skip = [], 0
    for part in _SPLIT_TAGS_RE.split(html_text):
        if part.startswith("<"):
            m = _SKIP_TAG_RE.match(part)
            if m:
                skip = max(0, skip - 1) if m.group(1) else skip + 1
            out.append(part)
        elif skip or "@" not in part:
            out.append(part)
        else:
            def repl(m):
                href = lookup(m.group(1))
                if not href:
                    return m.group(0)
                return f'<a href="{html.escape(href)}" class="mention">@{m.group(1)}</a>'
            out.append(MENTION_RE.sub(repl, part))
    return "".join(out)


# Bare http(s) addresses in text. Runs on rendered (escaped) HTML, so the match is already
# safe to put in an attribute: quotes and angle brackets end it.
_BARE_URL_RE = re.compile(r"(?<![\w/=\"'])https?://[^\s<>\"']+", re.I)
_TRAILING = ".,;:!?'*_~"


def _trim_url(url: str) -> tuple[str, str]:
    """Split trailing punctuation off a URL found in text: "(see https://x.org/a)." keeps "https://x.org/a"."""
    tail = ""
    while url:
        last = url[-1]
        if last in _TRAILING or (last == ")" and url.count("(") < url.count(")")):
            url, tail = url[:-1], last + tail
        elif url.endswith(("&amp;", "&gt;", "&lt;", "&quot;")):
            cut = url.rindex("&")
            url, tail = url[:cut], url[cut:] + tail
        else:
            break
    return url, tail


def autolink(html_text: str) -> str:
    """Turn bare http(s) addresses in text (not inside links or code) into links."""
    if "://" not in html_text:
        return html_text
    out, skip = [], 0
    for part in _SPLIT_TAGS_RE.split(html_text):
        if part.startswith("<"):
            m = _SKIP_TAG_RE.match(part)
            if m:
                skip = max(0, skip - 1) if m.group(1) else skip + 1
            out.append(part)
        elif skip or "://" not in part:
            out.append(part)
        else:
            def repl(m):
                url, tail = _trim_url(m.group(0))
                if len(url) <= len("https://"):
                    return m.group(0)
                return f'<a href="{url}" rel="nofollow noopener noreferrer">{url}</a>{tail}'
            out.append(_BARE_URL_RE.sub(repl, part))
    return "".join(out)


# A link whose text starts with "@" is a mention: ours look like <a class="mention">@bob</a>,
# Mastodon's like <a class="u-url mention">@<span>bob</span></a>.
_MENTION_LINK_RE = re.compile(r'<a\b[^>]*\bhref="([^"]+)"[^>]*>\s*(?:<span[^>]*>)?@', re.I)
_QUOTE_NAME_RE = re.compile(r'<span class="quote-author">(?:<a\b[^>]*>)?([^<]+?)(?:</a>)?(?: wrote:)?</span>')


def mentioned_urls(html_text: str) -> list[str]:
    """Profile URLs @mentioned in rendered HTML, in order, without duplicates."""
    return list(dict.fromkeys(html.unescape(u) for u in _MENTION_LINK_RE.findall(html_text or "")))


def quoted_names(html_text: str) -> list[str]:
    """Names in "alice wrote:" quote headers."""
    return list(dict.fromkeys(html.unescape(n).strip() for n in _QUOTE_NAME_RE.findall(html_text or "")))


# ---- quoting & excerpts -------------------------------------------------------------


_TAG_RE = re.compile(r"<[^>]+>")
_BREAK_RE = re.compile(r"<br\s*/?>|</(p|li|h[1-6]|pre|blockquote|tr|details|summary)>", re.I)


_SMILIE_ALT_RE = re.compile(r'<img class="smilie"[^>]*?\balt="([^"]*)"[^>]*>')


def html_to_text(html_text: str) -> str:
    """Rough plain text of rendered HTML, keeping line and paragraph breaks."""
    html_text = _SMILIE_ALT_RE.sub(r"\1", html_text or "")
    text = _BREAK_RE.sub(lambda m: "\n\n" if m.group(1) and m.group(1).lower() == "p" else "\n", html_text or "")
    text = html.unescape(_TAG_RE.sub("", text))
    text = re.sub(r"[ \t]+\n", "\n", text)
    return re.sub(r"\n{3,}", "\n\n", text).strip()


class _ToMarkdown(HTMLParser):
    """Writes the HTML that render_markdown() makes back as Markdown."""
    MARKS = {"strong": "**", "b": "**", "em": "*", "i": "*", "s": "~~", "del": "~~"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.out = [""]      # a stack of buffers: the document, then each open block or link
        self.hrefs, self.lists = [], []
        self.pre = self.code = False

    def _block(self, text: str) -> None:
        text = text.strip("\n")
        if text.strip():
            self.out[-1] = self.out[-1].rstrip("\n") + ("\n\n" if self.out[-1].strip() else "") + text + "\n\n"

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag in self.MARKS:
            self.out[-1] += self.MARKS[tag]
        elif tag == "br":
            self.out[-1] += "\\\n"
        elif tag == "hr":
            self._block("---")
        elif tag == "img":
            self.out[-1] += f"![{a.get('alt') or ''}]({a.get('src') or ''})"
        elif tag == "code" and not self.pre:
            self.code = True
            self.out[-1] += "`"
        elif tag == "a":
            self.hrefs.append(a.get("href") or "")
            self.out.append("")
        elif tag in ("p", "pre", "blockquote", "li", "ul", "ol") or re.fullmatch("h[1-6]", tag):
            self.pre = self.pre or tag == "pre"
            if tag in ("ul", "ol"):
                self.lists.append([tag, 0])
            self.out.append("")

    def handle_endtag(self, tag):
        if tag in self.MARKS:
            self.out[-1] += self.MARKS[tag]
        elif tag == "code" and not self.pre:
            self.code = False
            self.out[-1] += "`"
        elif len(self.out) == 1:
            return
        elif tag == "a":
            text, href = self.out.pop(), self.hrefs.pop()
            self.out[-1] += f"<{href}>" if text == _md_escape(href) else f"[{text}]({href})"
        elif tag == "pre":
            self.pre = False
            self._block("```\n" + self.out.pop().strip("\n") + "\n```")
        elif tag == "blockquote":
            self._block("\n".join("> " + l if l else ">" for l in self.out.pop().strip("\n").split("\n")))
        elif tag == "li":
            text = self.out.pop().strip("\n")
            kind = self.lists[-1] if self.lists else ["ul", 0]
            kind[1] += 1
            bullet = f"{kind[1]}. " if kind[0] == "ol" else "- "
            pad = "\n" + " " * len(bullet)
            self.out[-1] = self.out[-1].rstrip("\n") + "\n" + bullet + text.replace("\n", pad)
        elif tag in ("ul", "ol"):
            self.lists.pop()
            text = self.out.pop()
            if self.lists and self.out[-1].strip() and not self.out[-1].endswith("\n\n"):
                self.out[-1] = self.out[-1].rstrip("\n") + "\n" + text.strip("\n") + "\n"   # nested, no gap
            else:
                self._block(text)
        elif tag == "p":
            text = re.sub(r"(?m)^(#{1,6}(?=\s|$)|[-+](?=\s|$)|>)", r"\\\1", self.out.pop())
            self._block(re.sub(r"(?m)^(\d+)([.)])(?=\s|$)", r"\1\\\2", text))
        elif re.fullmatch("h[1-6]", tag):
            self._block("#" * int(tag[1]) + " " + self.out.pop().strip())

    def handle_data(self, data):
        if self.pre or self.code:
            self.out[-1] += data
        elif data.strip() or "\n" not in data or (self.out[-1] and not self.out[-1].endswith("\n")):
            # (other line breaks are only the ones between blocks)
            if self.out[-1].endswith("\\\n"):
                data = data.lstrip("\n")
            self.out[-1] += _md_escape(data)


def _md_escape(text: str) -> str:
    return re.sub(r"([\\*`\[\]<]|(?<!\w)_|_(?!\w))", r"\\\1", text)


def html_to_markdown(html_text: str | None) -> str:
    """Markdown for rendered HTML whose source wasn't kept. Covers everyday formatting; the
    text of anything else (tables, spoilers) is kept without its formatting."""
    parser = _ToMarkdown()
    parser.feed(html_text or "")
    parser.close()
    return "".join(parser.out).strip()


def quote_for_reply(name: str, body: str, fmt: str) -> str:
    """Text to pre-fill a reply box with, quoting `body` by `name`."""
    body = body.strip()
    if normalize_format(fmt) == "bbcode":
        return f"[quote={name}]\n{body}\n[/quote]\n\n"
    lines = [f"> {line}" if line else ">" for line in body.split("\n")]
    return f"> @{name}\n" + "\n".join(lines) + "\n\n"


def first_line(text: str | None, limit: int = 100, is_html: bool = False) -> str:
    """The first line of a description, at most `limit` characters (cut at a word, with "…"),
    for lists of subforums. `is_html`: `text` is rendered HTML rather than plain text."""
    if is_html:
        text = html_to_text(text or "")
    line = next((l for l in (text or "").splitlines() if l.strip()), "")
    line = " ".join(line.split())
    if len(line) <= limit:
        return line
    cut = line[: limit - 1]
    space = cut.rfind(" ")
    if space >= limit // 2:
        cut = cut[:space]
    return cut.rstrip(" ,;:.-–—") + "…"


def excerpt(html_text: str, length: int = 160) -> str:
    text = html.unescape(_TAG_RE.sub(" ", _SMILIE_ALT_RE.sub(r"\1", html_text or "")))
    text = " ".join(text.split())
    return text if len(text) <= length else text[: length - 1] + "…"


# ---- YouTube embeds -----------------------------------------------------------------

_YOUTUBE_RE = re.compile(
    r"https?://(?:www\.|m\.|music\.)?"
    r"(?:youtube\.com/(?:watch\?(?:[^\s\"'<>]*?&(?:amp;)?)?v=|shorts/|embed/|live/|v/)|youtu\.be/)"
    r"([A-Za-z0-9_-]{11})(?![A-Za-z0-9_-])([^\s\"'<>]*)",
    re.I,
)
_START_RE = re.compile(r"[?&#](?:amp;)?(?:t|start)=(?:(\d+)h)?(?:(\d+)m)?(\d+)?s?(?=$|&|#)")


def youtube_embed_url(html: str | None) -> str | None:
    """Embed URL for the first YouTube video linked in a post (one video per post), or None.

    Uses youtube-nocookie.com, which doesn't set tracking cookies until the video is played.
    """
    m = _YOUTUBE_RE.search(html or "")
    if not m:
        return None
    url = f"https://www.youtube-nocookie.com/embed/{m.group(1)}"
    start = _START_RE.search(m.group(2) or "")
    if start and any(start.groups()):
        h, mins, secs = (int(g or 0) for g in start.groups())
        url += f"?start={h * 3600 + mins * 60 + secs}"
    return url
