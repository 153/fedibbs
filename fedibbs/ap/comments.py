"""Pulling in comments a remote thread had before we saw it.

A subforum's outbox only lists its threads, and comments made before anyone here
followed the subforum never reach us by delivery. So when someone opens a remote
thread, its comments are fetched in the background:

- from the thread's `replies` collection, if it has one (fedibbs, Mastodon-style); or
- for Lemmy posts (`https://host/post/<n>`), from Lemmy's comment list API, which is
  only used to learn the comments' ActivityPub ids.

Every comment is then fetched from its own server and stored like a delivered one, so
the same origin checks apply. No notifications are sent for these old comments.
"""

from __future__ import annotations

import logging
import re
import threading
from datetime import timedelta

from sqlalchemy.orm import Session

from .. import urls
from ..db import SessionLocal
from ..models import Post, Thread, utcnow
from . import as_list, id_of
from .fetch import FetchError, fetch_api_json, fetch_json, get_user, host_of

log = logging.getLogger("fedibbs.comments")

MAX_COMMENTS = 300          # per thread, per run
MAX_COLLECTION_PAGES = 20
LEMMY_PAGE_SIZE = 50        # the most Lemmy's API returns at once
REFRESH_AFTER = timedelta(hours=12)

_LEMMY_POST = re.compile(r"^(https?://[^/]+)/post/(\d+)$")

_running: set[int] = set()
_lock = threading.Lock()


def needs_backfill(thread: Thread) -> bool:
    if thread.local or thread.deleted:
        return False
    return thread.replies_fetched_at is None or utcnow() - thread.replies_fetched_at > REFRESH_AFTER


def is_running(thread_id: int) -> bool:
    with _lock:
        return thread_id in _running


def start(thread_id: int) -> bool:
    """Backfill a thread's comments in the background, unless that's already happening."""
    with _lock:
        if thread_id in _running:
            return False
        _running.add(thread_id)
    threading.Thread(target=_run, args=(thread_id,), daemon=True, name="fedibbs-comments").start()
    return True


def _run(thread_id: int) -> None:
    try:
        backfill_comments(thread_id)
    except Exception:
        log.exception("comment backfill of thread %s failed", thread_id)
    finally:
        with _lock:
            _running.discard(thread_id)


# ---- finding the comments' ids ---------------------------------------------------------------


def _collection_ids(db: Session, collection, limit: int) -> list[str]:
    """Ids from an ActivityPub (Ordered)Collection, following its pages."""
    ids: list[str] = []
    page = collection
    for _ in range(MAX_COLLECTION_PAGES):
        if isinstance(page, str):
            page = fetch_json(db, page)
        if not isinstance(page, dict):
            break
        items = page.get("orderedItems", page.get("items"))
        for item in as_list(items):
            item_id = id_of(item)
            if item_id and item_id not in ids:
                ids.append(item_id)
        if len(ids) >= limit:
            break
        nxt = page.get("first") if items is None else page.get("next")
        if not nxt:
            break
        page = nxt
    return ids[:limit]


def _lemmy_ids(db: Session, origin: str, post_id: str, limit: int) -> list[str]:
    """Comment ids of a Lemmy post, oldest first (so parents come before their replies)."""
    ids: list[str] = []
    for page in range(1, limit // LEMMY_PAGE_SIZE + 2):
        data = fetch_api_json(db, f"{origin}/api/v3/comment/list", {
            "post_id": post_id, "sort": "Old", "type_": "All", "limit": LEMMY_PAGE_SIZE, "page": page,
        })
        comments = data.get("comments") if isinstance(data, dict) else None
        if not isinstance(comments, list):
            break
        for view in comments:
            c = view.get("comment") if isinstance(view, dict) else None
            if not isinstance(c, dict) or c.get("deleted") or c.get("removed"):
                continue
            if isinstance(c.get("ap_id"), str) and c["ap_id"] not in ids:
                ids.append(c["ap_id"])
        if len(comments) < LEMMY_PAGE_SIZE or len(ids) >= limit:
            break
    return ids[:limit]


def comment_ids(db: Session, thread: Thread, limit: int = MAX_COMMENTS) -> list[str]:
    try:
        obj = fetch_json(db, thread.ap_id)
    except FetchError as e:
        log.info("could not fetch %s: %s", thread.ap_id, e)
        obj = {}
    if obj.get("replies"):
        try:
            ids = _collection_ids(db, obj["replies"], limit)
        except FetchError as e:
            log.info("could not read the replies of %s: %s", thread.ap_id, e)
            ids = []
        if ids:
            return ids
    m = _LEMMY_POST.match(thread.ap_id)
    if m:
        try:
            return _lemmy_ids(db, m.group(1), m.group(2), limit)
        except FetchError as e:
            log.info("could not list comments of %s: %s", thread.ap_id, e)
    return []


# ---- storing them -------------------------------------------------------------------------------


def backfill_comments(thread_id: int, limit: int = MAX_COMMENTS) -> int:
    """Fetch and store a remote thread's existing comments. Returns how many were new."""
    from .inbox import InboxError, _find_content, store_object

    with SessionLocal() as db:
        thread = db.get(Thread, thread_id)
        if thread is None or thread.local or thread.deleted:
            return 0
        thread.replies_fetched_at = utcnow()
        db.commit()
        stored = 0
        for ap_id in comment_ids(db, thread, limit):
            if urls.is_local(ap_id) or _find_content(db, ap_id) is not None:
                continue
            try:
                obj = fetch_json(db, ap_id)
                author = get_user(db, id_of(obj.get("attributedTo")) or "")
                if host_of(obj.get("id")) != host_of(ap_id):
                    continue
                item = store_object(db, obj, author, thread.subforum, notify=False)
                db.commit()
                if isinstance(item, Post):
                    stored += 1
            except (FetchError, InboxError) as e:
                db.rollback()
                log.info("skipped comment %s: %s", ap_id, e)
        if stored:
            log.info("fetched %d earlier comments for %s", stored, thread.ap_id)
        return stored
