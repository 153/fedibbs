"""Link previews: a card under a post showing the title, description and image of its first link.

When a thread or reply is saved (here, or received from another server) with a new or changed
body, an ORM hook picks its first outside link and points the post at a LinkPreview row for that
URL, shared by every post that links it. A background thread then fetches the page, reads its
OpenGraph/Twitter/HTML metadata, and keeps a small re-encoded copy of its image, which this server
serves itself: readers' browsers never contact the linked site.

Fetches go through the same client as federation, which refuses private and loopback addresses
(on every redirect too), and are size-capped: only the start of a page is read.
"""

from __future__ import annotations

import io
import logging
import queue
import re
import threading
import warnings
from datetime import timedelta
from html.parser import HTMLParser
from urllib.parse import urljoin, urlsplit, urlunsplit

import httpx
from sqlalchemy import event, inspect, select
from sqlalchemy.orm import Session

from .config import settings
from .models import LinkPreview, Post, Thread, utcnow

log = logging.getLogger("fedibbs.previews")

MAX_PAGE_BYTES = 512 * 1024          # only the start of a page is read; the metadata is in <head>
MAX_IMAGE_BYTES = 5 * 1024 * 1024
MAX_IMAGE_PIXELS = 40_000_000        # refuse decompression bombs
MIN_IMAGE_SIDE = 80                  # smaller images are icons or tracking pixels: no picture
THUMB_SIZE = (640, 640)              # stored image fits inside this
MAX_QUEUE = 500                      # more waiting than this and new ones wait for the next post that links them
RETRY_FAILED = timedelta(days=1)
REFRESH_OK = timedelta(days=30)
RETRY_PENDING = timedelta(minutes=10)  # lost in a restart or a full queue

HTML_TYPES = ("text/html", "application/xhtml+xml")
IMAGE_FORMATS = {"JPEG", "PNG", "GIF", "WEBP"}

# Sites already shown another way (YouTube links become an embedded player).
_SKIP_HOSTS = re.compile(r"(^|\.)(youtube\.com|youtu\.be|youtube-nocookie\.com)$", re.I)


# ---- choosing the link --------------------------------------------------------------------


class _LinkFinder(HTMLParser):
    """First outside link of rendered post HTML, skipping quotes, mentions and hashtags."""

    def __init__(self, own_host: str):
        super().__init__(convert_charrefs=True)
        self.own_host = own_host
        self.quote_depth = 0
        self.candidate: str | None = None    # href of the <a> we're inside
        self.text = ""
        self.found: str | None = None

    def handle_starttag(self, tag, attrs):
        if self.found:
            return
        if tag == "blockquote":
            self.quote_depth += 1
        elif tag == "a" and not self.quote_depth:
            a = dict(attrs)
            classes = (a.get("class") or "").split()
            if "mention" in classes or "hashtag" in classes or a.get("rel") == "tag":
                return
            self.candidate, self.text = a.get("href"), ""

    def handle_data(self, data):
        if self.candidate is not None:
            self.text += data

    def handle_endtag(self, tag):
        if tag == "blockquote":
            self.quote_depth = max(0, self.quote_depth - 1)
        elif tag == "a" and self.candidate is not None and not self.found:
            href, text = self.candidate, self.text.strip()
            self.candidate = None
            if text.startswith(("@", "#")):
                return
            url = clean_url(href)
            if url and (urlsplit(url).hostname or "").lower() != self.own_host and \
                    not _SKIP_HOSTS.search(urlsplit(url).hostname or ""):
                self.found = url


def clean_url(href: str | None) -> str | None:
    """An http(s) URL without its #fragment, or None."""
    if not href:
        return None
    try:
        parts = urlsplit(href.strip())
    except ValueError:
        return None
    if parts.scheme not in ("http", "https") or not parts.hostname:
        return None
    url = urlunsplit((parts.scheme, parts.netloc, parts.path, parts.query, ""))
    return url if len(url) <= 2048 else None


def first_link(content_html: str | None) -> str | None:
    if not content_html or "<a" not in content_html:
        return None
    finder = _LinkFinder((urlsplit(settings.base_url).hostname or "").lower())
    finder.feed(content_html)
    finder.close()
    return finder.found


def needs_fetch(pv: LinkPreview) -> bool:
    if pv.fetched_at is None:
        return pv.status == "pending"
    age = utcnow() - pv.fetched_at
    if pv.status == "pending":
        return age > RETRY_PENDING
    return age > (REFRESH_OK if pv.status == "ok" else RETRY_FAILED)


# ---- the ORM hook ----------------------------------------------------------------------------


def _preview_for(session: Session, url: str) -> LinkPreview:
    for obj in session.new:
        if isinstance(obj, LinkPreview) and obj.url == url:
            return obj
    pv = session.scalar(select(LinkPreview).where(LinkPreview.url == url))
    if pv is None:
        pv = LinkPreview(url=url, status="pending")
        session.add(pv)
    return pv


@event.listens_for(Session, "before_flush")
def _before_flush(session: Session, flush_context, instances) -> None:
    if not settings.link_previews:
        return
    with session.no_autoflush:
        _choose_previews(session)


def _choose_previews(session: Session) -> None:
    for obj in list(session.new) + list(session.dirty):
        if not isinstance(obj, (Thread, Post)):
            continue
        state = inspect(obj)
        if not state.pending and not state.attrs.content_html.history.has_changes():
            continue
        url = first_link(obj.content_html)
        if url is None:
            obj.preview = None
            continue
        pv = obj.preview if obj.preview is not None and obj.preview.url == url else _preview_for(session, url)
        obj.preview = pv
        if pv.id is None or needs_fetch(pv):
            session.info.setdefault("previews_to_fetch", []).append(pv)


@event.listens_for(Session, "after_commit")
def _after_commit(session: Session) -> None:
    waiting = session.info.pop("previews_to_fetch", None)
    for pv in waiting or ():
        if pv.id is not None:
            schedule(pv.id)


@event.listens_for(Session, "after_rollback")
def _after_rollback(session: Session) -> None:
    session.info.pop("previews_to_fetch", None)


# ---- the worker -------------------------------------------------------------------------------

SYNC = False   # tests: fetch right away instead of in the background thread

_queue: queue.Queue[int] = queue.Queue(maxsize=MAX_QUEUE)
_queued: set[int] = set()
_lock = threading.Lock()
_thread: threading.Thread | None = None


def schedule(preview_id: int) -> None:
    if SYNC:
        fetch_preview(preview_id)
        return
    global _thread
    with _lock:
        if preview_id in _queued:
            return
        try:
            _queue.put_nowait(preview_id)
        except queue.Full:
            return    # stays pending; the next post that links it queues it again
        _queued.add(preview_id)
        if _thread is None or not _thread.is_alive():
            _thread = threading.Thread(target=_work, daemon=True, name="fedibbs-previews")
            _thread.start()


def _work() -> None:
    while True:
        preview_id = _queue.get()
        try:
            fetch_preview(preview_id)
        except Exception:
            log.exception("link preview %s failed", preview_id)
        finally:
            with _lock:
                _queued.discard(preview_id)


# ---- fetching --------------------------------------------------------------------------------


class PreviewError(Exception):
    pass


def fetch_preview(preview_id: int) -> None:
    from .ap.fetch import hostname_of, is_domain_blocked
    from .db import SessionLocal

    with SessionLocal() as db:
        pv = db.get(LinkPreview, preview_id)
        if pv is None or not settings.link_previews or not needs_fetch(pv):
            return
        pv.fetched_at = utcnow()
        try:
            if is_domain_blocked(db, hostname_of(pv.url)):
                raise PreviewError("domain is blocked")
            final_url, charset, body = download(pv.url, MAX_PAGE_BYTES, HTML_TYPES, truncate=True)
            meta = parse_page(body, charset)
            pv.title = meta.get("title")
            pv.description = meta.get("description")
            pv.site_name = meta.get("site_name")
            pv.image = pv.image_type = None
            image_url = clean_url(urljoin(final_url, meta["image"])) if meta.get("image") else None
            if image_url:
                try:
                    _, _, raw = download(image_url, MAX_IMAGE_BYTES, ("image/",))
                    pv.image, pv.image_type = thumbnail(raw)
                except PreviewError as e:
                    log.info("no image for %s: %s", pv.url, e)
            pv.status = "ok" if pv.title else "failed"
        except PreviewError as e:
            log.info("no preview for %s: %s", pv.url, e)
            pv.status = "failed"
        db.commit()


def download(url: str, limit: int, types: tuple[str, ...], truncate: bool = False) -> tuple[str, str | None, bytes]:
    """GET `url` through the federation client (private addresses refused, redirects checked).

    Returns (final URL, charset, body). Refuses other content types; a body over `limit` is cut
    off (`truncate`) or refused.
    """
    from .ap.fetch import FetchError, client

    accept = "text/html,application/xhtml+xml;q=0.9" if types == HTML_TYPES else "image/*"
    try:
        with client().stream("GET", url, headers={"Accept": accept}) as resp:
            if resp.status_code >= 400:
                raise PreviewError(f"HTTP {resp.status_code}")
            ctype, _, params = (resp.headers.get("content-type") or "").partition(";")
            ctype = ctype.strip().lower()
            if not any(ctype == t or (t.endswith("/") and ctype.startswith(t)) for t in types):
                raise PreviewError(f"not a page or image ({ctype or 'no type'})")
            m = re.search(r"charset=\"?([\w.:-]+)", params, re.I)
            length = resp.headers.get("content-length")
            if not truncate and length and length.isdigit() and int(length) > limit:
                raise PreviewError("too large")
            data = bytearray()
            for chunk in resp.iter_bytes():
                data += chunk
                if len(data) > limit:
                    if not truncate:
                        raise PreviewError("too large")
                    del data[limit:]
                    break
            return str(resp.url), m.group(1) if m else None, bytes(data)
    except (FetchError, httpx.HTTPError) as e:
        raise PreviewError(str(e)) from None


# ---- reading the page ------------------------------------------------------------------------


class _MetaReader(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.meta: dict[str, str] = {}
        self.title = ""
        self.in_title = False
        self.done = False

    def handle_starttag(self, tag, attrs):
        if self.done:
            return
        if tag == "meta":
            a = dict(attrs)
            key = (a.get("property") or a.get("name") or "").strip().lower()
            content = a.get("content")
            if key and content and key not in self.meta:
                self.meta[key] = content
        elif tag == "title":
            self.in_title = True
        elif tag == "body":
            self.done = True

    def handle_endtag(self, tag):
        if tag == "title":
            self.in_title = False
        elif tag == "head":
            self.done = True

    def handle_data(self, data):
        if self.in_title and not self.done:
            self.title += data


def _decode(body: bytes, charset: str | None) -> str:
    if not charset:
        m = re.search(rb"<meta[^>]+charset=[\"']?([\w.:-]+)", body[:4096], re.I)
        charset = m.group(1).decode("ascii", "ignore") if m else "utf-8"
    try:
        return body.decode(charset, errors="replace")
    except LookupError:
        return body.decode("utf-8", errors="replace")


def _clean(text: str | None, length: int) -> str | None:
    text = " ".join((text or "").split())
    if not text:
        return None
    return text if len(text) <= length else text[: length - 1].rstrip() + "…"


def parse_page(body: bytes, charset: str | None = None) -> dict[str, str | None]:
    reader = _MetaReader()
    try:
        reader.feed(_decode(body, charset))
        reader.close()
    except Exception:   # badly broken markup: keep whatever was read
        pass
    m = reader.meta

    def first(*keys):
        return next((m[k] for k in keys if m.get(k, "").strip()), None)

    return {
        "title": _clean(first("og:title", "twitter:title") or reader.title, 300),
        "description": _clean(first("og:description", "twitter:description", "description"), 500),
        "site_name": _clean(first("og:site_name", "application-name"), 100),
        "image": first("og:image:secure_url", "og:image", "og:image:url", "twitter:image", "twitter:image:src"),
    }


def thumbnail(raw: bytes) -> tuple[bytes, str]:
    """A small re-encoded copy of an image (JPEG, or PNG if it has transparency)."""
    from PIL import Image, ImageOps, UnidentifiedImageError

    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(io.BytesIO(raw)) as im:
                if im.format not in IMAGE_FORMATS:
                    raise PreviewError(f"unsupported image format {im.format}")
                if im.width * im.height > MAX_IMAGE_PIXELS:
                    raise PreviewError("image has too many pixels")
                if min(im.size) < MIN_IMAGE_SIDE:
                    raise PreviewError("image too small")
                im.seek(0)
                im = ImageOps.exif_transpose(im)
                alpha = im.mode in ("RGBA", "LA", "PA") or (im.mode == "P" and "transparency" in im.info)
                im = im.convert("RGBA" if alpha else "RGB")
                im.thumbnail(THUMB_SIZE, Image.Resampling.LANCZOS)
                out = io.BytesIO()
                if alpha:
                    im.save(out, "PNG", optimize=True)
                    return out.getvalue(), "image/png"
                im.save(out, "JPEG", quality=82, optimize=True, progressive=True)
                return out.getvalue(), "image/jpeg"
    except PreviewError:
        raise
    except (UnidentifiedImageError, OSError, SyntaxError, ValueError,
            Image.DecompressionBombError, Image.DecompressionBombWarning):
        raise PreviewError("not a readable image") from None
