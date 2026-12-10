"""Where a thread or reply written here can be seen on the server of the remote forum it went to.

The remote server gives it an address of its own (Lemmy: /post/<n>, /comment/<n>), which it
never sends back. So we ask it, when someone clicks the link: Lemmy answers `resolve_object`
for things it already holds without a login; fedibbs answers /search?q=<url> the same way.
"""

from __future__ import annotations

import time
from urllib.parse import urlencode, urlsplit

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..models import KnownInstance, Post, Subforum, Thread
from .fetch import FetchError, fetch_api_json

FOUND_TTL = 24 * 3600
MISSED_TTL = 300          # it may still be on its way: ask again after a while
_cache: dict[str, tuple[float, str | None]] = {}


def has_remote_copy(item: Thread | Post, sf: Subforum) -> bool:
    return item.local and not sf.local and not item.deleted and not getattr(item, "held", False)


def remote_copy_url(db: Session, item: Thread | Post, sf: Subforum) -> str:
    """The item's own page on the forum's server if it can be found; otherwise the forum's page."""
    fallback = sf.url or sf.ap_id
    if not has_remote_copy(item, sf):
        return fallback
    hit = _cache.get(item.ap_id)
    if hit and time.monotonic() < hit[0]:
        return hit[1] or fallback
    parts = urlsplit(sf.ap_id)
    origin = f"{parts.scheme}://{parts.netloc}"
    found = _ask_lemmy(db, origin, item.ap_id)
    if found is None:
        software = db.scalar(select(KnownInstance.software).where(KnownInstance.domain == sf.domain))
        if software == "fedibbs":
            found = f"{origin}/search?" + urlencode({"q": item.ap_id})
    _cache[item.ap_id] = (time.monotonic() + (FOUND_TTL if found else MISSED_TTL), found)
    return found or fallback


def _ask_lemmy(db: Session, origin: str, ap_id: str) -> str | None:
    try:
        data = fetch_api_json(db, f"{origin}/api/v3/resolve_object", {"q": ap_id})
    except FetchError:
        return None
    if not isinstance(data, dict):
        return None
    for key, path in (("post", "post"), ("comment", "comment")):
        view = data.get(key)
        inner = view.get(key) if isinstance(view, dict) else None
        if isinstance(inner, dict) and isinstance(inner.get("id"), int) and inner.get("ap_id") == ap_id:
            return f"{origin}/{path}/{inner['id']}"
    return None


def clear_cache() -> None:
    _cache.clear()
