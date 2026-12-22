"""Processing of incoming (already signature-verified) activities.

Trust model (FEP-1b12):
- Activities a remote user sends directly are trusted only for objects they author.
- A remote Group we follow is authoritative for content inside it, so activities it
  Announces (deletes, locks, pins, bans by its moderators) are applied. Content it
  relays from a third host is re-fetched from that host before being stored.
- Activities sent to one of *our* Groups are permission-checked and then Announced
  to the Group's followers.
"""

from __future__ import annotations

import logging
import re
import threading
from datetime import datetime, timedelta, timezone

from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from .. import services, urls
from ..content import excerpt, sanitize_html
from ..objectlinks import aliases_from_tags
from ..db import SessionLocal
from ..models import (
    Attachment,
    Like,
    Message,
    Poll,
    PollOption,
    Post,
    Report,
    SeenActivity,
    Subforum,
    SubforumBan,
    SubforumModerator,
    Subscription,
    Thread,
    User,
    utcnow,
)
from . import PUBLIC_ALIASES, as_list, id_of, outbound
from .fetch import FetchError, fetch_json, find_actor, get_actor, get_user, host_of, upsert_actor, webfinger

log = logging.getLogger("fedibbs.inbox")

THREAD_TYPES = {"Page", "Article", "Question", "Video", "Event"}
CONTENT_TYPES = THREAD_TYPES | {"Note"}
MAX_REPLY_DEPTH = 8


class InboxError(Exception):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


# ---- helpers -----------------------------------------------------------------------


def _parse_time(value, allow_future: bool = False) -> datetime | None:
    """An ActivityStreams time as naive UTC. Times in the future are clamped to now unless allowed."""
    if not isinstance(value, str):
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is not None:
        dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
    return dt if allow_future else min(dt, utcnow())


def _find_content(db: Session, ap_id: str | None) -> Thread | Post | None:
    if not ap_id:
        return None
    return db.scalar(select(Thread).where(Thread.ap_id == ap_id)) or db.scalar(
        select(Post).where(Post.ap_id == ap_id)
    )


def _subforum_of(item: Thread | Post) -> Subforum:
    return item.subforum if isinstance(item, Thread) else item.thread.subforum


def _has_local_subscribers(db: Session, sf: Subforum) -> bool:
    return db.scalar(
        select(Subscription.id).join(User, User.id == Subscription.user_id)
        .where(Subscription.subforum_id == sf.id, User.local.is_(True)).limit(1)
    ) is not None


def _moderated_here(db: Session, sf: Subforum) -> bool:
    """Whether someone on this server moderates it."""
    return db.scalar(select(SubforumModerator.id).join(User, User.id == SubforumModerator.user_id)
                     .where(SubforumModerator.subforum_id == sf.id, User.local.is_(True)).limit(1)) is not None


def _set_moderator(db: Session, group: Subforum, user: User, on: bool) -> None:
    """What a remote subforum's own server says about who moderates it."""
    row = db.scalar(select(SubforumModerator).where(SubforumModerator.subforum_id == group.id,
                                                    SubforumModerator.user_id == user.id))
    if on and row is None:
        db.add(SubforumModerator(subforum_id=group.id, user_id=user.id))
    elif not on and row is not None:
        db.delete(row)


MAX_MODERATORS = 100


def sync_moderators(db: Session, sf: Subforum) -> None:
    """Read who moderates a remote subforum from its server. Only people we already know are kept:
    what matters is whether any of them is one of ours."""
    from .comments import _collection_ids
    if sf.local:
        return
    group = fetch_json(db, sf.ap_id)
    address = next((a for a in (id_of(group.get("moderators")), id_of(group.get("attributedTo")))
                    if a and a != sf.ap_id and host_of(a) == host_of(sf.ap_id)), None)
    if group.get("id") != sf.ap_id or address is None:
        return
    listed = fetch_json(db, address)
    if listed.get("type") not in ("OrderedCollection", "Collection"):
        return
    users = [u for u in (find_actor(db, i) for i in _collection_ids(db, listed, MAX_MODERATORS)) if isinstance(u, User)]
    for row in db.scalars(select(SubforumModerator).where(SubforumModerator.subforum_id == sf.id)).all():
        if row.user_id not in {u.id for u in users}:
            db.delete(row)
    for u in users:
        _set_moderator(db, sf, u, True)


def _mark_seen(db: Session, ap_id: str | None) -> bool:
    """Record an activity id. Returns False if it was already processed."""
    if not ap_id:
        return True
    if db.scalar(select(SeenActivity.id).where(SeenActivity.ap_id == ap_id)) is not None:
        return False
    db.add(SeenActivity(ap_id=ap_id))
    try:
        db.flush()
    except IntegrityError:
        db.rollback()
        return False
    return True


def _object_html(obj: dict) -> str:
    content = obj.get("content")
    if not content and isinstance(obj.get("contentMap"), dict) and obj["contentMap"]:
        content = next(iter(obj["contentMap"].values()))
    html = sanitize_html(content or "")
    # Link posts (Lemmy) carry the link as attachment/url.
    links = []
    for att in as_list(obj.get("attachment")):
        if isinstance(att, dict) and att.get("type") in ("Link", "Document", "Image"):
            href = att.get("href") or att.get("url")
            if isinstance(href, str):
                links.append(href)
    if links:
        html = "".join(
            f'<p><a href="{sanitize_html(h)}" rel="nofollow noopener noreferrer">{sanitize_html(h)}</a></p>'
            for h in links
        ) + html
        html = sanitize_html(html)
    return html


def _markdown_source(obj: dict) -> str | None:
    src = obj.get("source")
    if isinstance(src, dict) and src.get("mediaType") == "text/markdown" and isinstance(src.get("content"), str):
        return src["content"]
    return None


def _target_group(db: Session, obj: dict, allow_fetch: bool) -> Subforum | None:
    candidates = [id_of(x) for x in as_list(obj.get("audience"))]
    candidates += [id_of(x) for x in as_list(obj.get("to")) + as_list(obj.get("cc"))]
    candidates = [c for c in candidates if c]
    for c in candidates:
        sf = db.scalar(select(Subforum).where(Subforum.ap_id == c))
        if sf is not None:
            return sf
    if allow_fetch:
        for c in [id_of(x) for x in as_list(obj.get("audience"))]:
            if not c:
                continue
            try:
                actor = get_actor(db, c)
            except FetchError:
                continue
            if isinstance(actor, Subforum):
                return actor
    return None


# ---- storing remote content -------------------------------------------------------------


def _resolve_parent(db: Session, url: str, depth: int, allow_fetch: bool,
                    notify: bool = True) -> Thread | Post | None:
    found = _find_content(db, url)
    if found is not None or not allow_fetch or depth >= MAX_REPLY_DEPTH:
        return found
    try:
        data = fetch_json(db, url)
        author = get_user(db, id_of(data.get("attributedTo")) or "")
    except FetchError as e:
        log.info("could not fetch parent %s: %s", url, e)
        return None
    return store_object(db, data, author, None, depth=depth + 1, allow_fetch=allow_fetch, notify=notify)


ATTACHMENT_TYPES = ("Image", "Document", "Video", "Audio", "Link")


MAX_REMOTE_ATTACHMENTS = 10


def _attachments(obj: dict) -> list[tuple[str, str | None, str | None]]:
    """(url, media type, name) of each usable attachment of a remote object, in order."""
    items = obj.get("attachment")
    if isinstance(items, dict):
        items = [items]
    if not isinstance(items, list):
        return []
    found = []
    for att in items:
        if not isinstance(att, dict) or att.get("type") not in ATTACHMENT_TYPES:
            continue
        url = att.get("url") if att.get("type") != "Link" else att.get("href")
        if isinstance(url, list):
            url = url[0] if url else None
        if isinstance(url, dict):
            url = url.get("href")
        if not isinstance(url, str) or not url.startswith(("https://", "http://")) or len(url) > 2048:
            continue
        media_type = att.get("mediaType") if isinstance(att.get("mediaType"), str) else None
        name = att.get("name") if isinstance(att.get("name"), str) else None
        if media_type is None and att.get("type") == "Image":
            media_type = "image/*"
        found.append((url, (media_type or "")[:127] or None, (name or "")[:255] or None))
        if len(found) == MAX_REMOTE_ATTACHMENTS:
            break
    return found


def _set_remote_attachments(item, obj: dict) -> None:
    wanted = _attachments(obj)
    if [(a.url, a.media_type, a.name) for a in item.attachments] != wanted:
        item.attachments = [Attachment(position=i, url=url, media_type=media_type, name=name)
                            for i, (url, media_type, name) in enumerate(wanted)]


def store_object(db: Session, obj: dict, author: User, sf: Subforum | None, *, depth: int = 0,
                 allow_fetch: bool = True, check_permissions: bool = False,
                 trusted_group: bool = False, notify: bool = True) -> Thread | Post | None:
    """Create or update a Thread/Post from a remote Page/Note.

    `sf` (when given) is the subforum the object must belong to.
    `check_permissions` enforces bans/locks (used for content sent to our own subforums).
    `trusted_group` lets moderator-controlled fields (pinned, locked) be set.
    `notify=False` stores it without notifying anyone (used when backfilling old comments).
    """
    kind = obj.get("type")
    ap_id = obj.get("id")
    if kind not in CONTENT_TYPES or not isinstance(ap_id, str):
        return None
    if urls.is_local(ap_id):
        return _find_content(db, ap_id)
    if host_of(ap_id) != host_of(author.ap_id):
        raise InboxError("object and author are on different hosts", 403)
    if author.is_suspended:
        return None

    existing = _find_content(db, ap_id)
    if isinstance(existing, Post) or (existing is not None and _is_reply(obj)):
        return _update_held(db, existing, obj, author, sf, notify)
    html = _object_html(obj)
    source = _markdown_source(obj)
    published = _parse_time(obj.get("published")) or utcnow()
    updated = _parse_time(obj.get("updated"))
    in_reply_to = id_of(obj.get("inReplyTo"))

    if kind in THREAD_TYPES or not in_reply_to:
        target = sf or _target_group(db, obj, allow_fetch)
        if target is None:
            return None
        if target.local and target.deleted:
            raise InboxError("this subforum was deleted", 410)
        if sf is not None and _target_group(db, obj, False) not in (None, sf):
            raise InboxError("object addressed to a different subforum", 400)
        thread = db.scalar(select(Thread).where(Thread.ap_id == ap_id))
        is_new = thread is None
        if thread is not None:
            if thread.author_id != author.id:
                raise InboxError("cannot change the author of an existing thread", 403)
            if (trusted_group and thread.subforum_id != target.id and not thread.subforum.local
                    and host_of(thread.subforum.ap_id) == host_of(target.ap_id)):
                # Its server moved it to another of its subforums (it deleted it from the old one).
                thread.subforum = target
                if not thread.held:
                    thread.deleted = False
            if thread.deleted and not thread.held:
                return thread
        else:
            if check_permissions:
                try:
                    services.check_can_post_thread(db, author, target)
                except services.ServiceError as e:
                    raise InboxError(e.message, 403)
            thread = Thread(ap_id=ap_id, subforum_id=target.id, author_id=author.id, local=False,
                            created_at=published, last_activity_at=published, title="")
            db.add(thread)
        title = obj.get("name") if isinstance(obj.get("name"), str) else ""
        options = _poll_options(obj)
        if options is not None:
            html = _strip_poll_fallback(html)
        thread.title = (title or _title_from(html) or "(untitled)")[:300]
        thread.content_html = html
        thread.object_links = aliases_from_tags(as_list(obj.get("tag")), html)
        _apply_poll(thread, obj, options)
        thread.source = source
        _set_remote_attachments(thread, obj)
        thread.url = obj.get("url") if isinstance(obj.get("url"), str) else ap_id
        thread.updated_at = updated
        # An admin's decision here outlasts what the thread's server says.
        thread.nsfw = target.nsfw or thread.nsfw_admin == "on" or (
            thread.nsfw_admin != "off" and obj.get("sensitive") is True)
        if is_new:
            why = services.screen_remote(db, author, target, thread.title, html)
            if why:
                db.flush()
                services.hold_remote(db, thread, why)
                return thread
        if trusted_group:
            if "commentsEnabled" in obj:
                thread.locked = obj.get("commentsEnabled") is False
            if "stickied" in obj:
                thread.pinned = bool(obj.get("stickied"))
        db.flush()
        if notify:
            _notify_recent(db, thread, is_new, published)
        return thread

    parent = _resolve_parent(db, in_reply_to, depth, allow_fetch, notify)
    if parent is None:
        return None
    thread = parent if isinstance(parent, Thread) else parent.thread
    if thread.subforum.local and thread.subforum.deleted:
        raise InboxError("this subforum was deleted", 410)
    if sf is not None and thread.subforum_id != sf.id:
        raise InboxError("reply belongs to a different subforum", 400)
    # Resolving the parent can have stored this very reply (a thread's replies are fetched with it).
    post = db.scalar(select(Post).where(Post.ap_id == ap_id))
    if post is not None:
        return _update_held(db, post, obj, author, sf, notify)
    # Whether or not it's addressed to the subforum: Mastodon addresses only whoever is answered.
    if check_permissions or thread.subforum.local:
        try:
            services.check_can_reply(db, author, thread)
        except services.ServiceError as e:
            raise InboxError(e.message, 403)
    post = Post(ap_id=ap_id, thread_id=thread.id, author_id=author.id, local=False,
                parent_id=parent.id if isinstance(parent, Post) else None, created_at=published)
    db.add(post)
    post.content_html = html
    post.object_links = aliases_from_tags(as_list(obj.get("tag")), html)
    post.source = source
    _set_remote_attachments(post, obj)
    post.url = obj.get("url") if isinstance(obj.get("url"), str) else ap_id
    post.updated_at = updated
    db.flush()
    why = services.screen_remote(db, author, thread.subforum, None, html)
    if why:
        services.hold_remote(db, post, why)
        return post
    thread.reply_count += 1
    thread.last_activity_at = max(thread.last_activity_at, published)
    if notify:
        _notify_recent(db, post, True, published)
    return post


def _title_from(html: str) -> str:
    """A title for a thread begun by mentioning the subforum in a post without one: its first line."""
    text = html
    while (rest := _LEADING_MENTION.sub(r"\1", text, count=1)) != text:
        text = rest
    first = next((t for t in (excerpt(line, 80) for line in re.split(r"</p>|<br\s*/?>", text)) if t), "")
    return first or excerpt(html, 80)


def _is_reply(obj: dict) -> bool:
    return obj.get("type") not in THREAD_TYPES and bool(id_of(obj.get("inReplyTo")))


def _update_held(db: Session, item: Thread | Post, obj: dict, author: User, sf: Subforum | None,
                 notify: bool) -> Thread | Post:
    """A new version of a reply we hold, or of a post that a moderator here turned from a reply into
    a thread or back (its server still sends it as what it was). It stays where it is."""
    if item.author_id != author.id:
        raise InboxError("cannot change the author of an existing post", 403)
    if sf is not None and _subforum_of(item).id != sf.id:
        raise InboxError("reply belongs to a different subforum", 400)
    if item.deleted and not item.held:
        return item
    html = _object_html(obj)
    item.content_html = html
    item.object_links = aliases_from_tags(as_list(obj.get("tag")), html)
    item.source = _markdown_source(obj)
    _set_remote_attachments(item, obj)
    item.url = obj.get("url") if isinstance(obj.get("url"), str) else item.ap_id
    item.updated_at = _parse_time(obj.get("updated"))
    db.flush()
    if notify:
        _notify_recent(db, item, False, _parse_time(obj.get("published")) or utcnow())
    return item


# ---- resolving a pasted address -------------------------------------------------------------


def find_held(db: Session, url: str) -> User | Subforum | Thread | Post | None:
    """What a remote URL points to, if we already hold it (by id or `url`); fetches nothing."""
    url = url.split("#", 1)[0]
    return (_find_content(db, url) or find_actor(db, url)
            or db.scalar(select(Thread).where(Thread.url == url))
            or db.scalar(select(Post).where(Post.url == url)))


def resolve_reference(db: Session, query: str) -> User | Subforum | Thread | Post:
    """What a pasted handle or URL points to: a user, a subforum, a thread or a reply.

    A URL we already hold (as an object's id or its `url`) is looked up without fetching
    anything. Otherwise it's fetched; a Page/Note in a group is stored here (without
    notifying anyone) so it can be opened like any other thread. Raises FetchError."""
    query = query.strip()
    if not query.startswith(("http://", "https://")):
        return get_actor(db, webfinger(db, query))
    url = query.split("#", 1)[0]
    if urls.is_local(url):
        url = url.split("?", 1)[0].rstrip("/")
        found = _find_content(db, url) or find_actor(db, url)
        if found is None:
            raise FetchError("there is nothing at that address here")
        return found
    found = find_held(db, url)
    if found is not None:
        return found
    data = fetch_json(db, url)
    if data.get("type") not in CONTENT_TYPES:
        return upsert_actor(db, data)
    ap_id = data.get("id")
    if not isinstance(ap_id, str):
        raise FetchError("the object has no id")
    found = _find_content(db, ap_id)
    if found is not None:
        return found
    author_id = id_of(data.get("attributedTo"))
    if not author_id:
        raise FetchError("the object has no author")
    author = get_user(db, author_id)
    try:
        item = store_object(db, data, author, None, notify=False)
    except InboxError as e:
        raise FetchError(str(e))
    if item is None:
        raise FetchError("it isn't a thread or reply in a subforum")
    return item


# ---- polls ----------------------------------------------------------------------------------
# Mastodon's Question (and fedibbs's Page with the same fields): `oneOf` (one choice) or `anyOf`
# (several), each option a Note with a `name` and a `replies.totalItems` count.

MAX_POLL_OPTIONS = 20


def _poll_options(obj: dict) -> list[tuple[str, int]] | None:
    items = obj.get("oneOf") if isinstance(obj.get("oneOf"), list) else obj.get("anyOf")
    if not isinstance(items, list):
        return None
    options = []
    for item in items[:MAX_POLL_OPTIONS]:
        if not isinstance(item, dict) or not isinstance(item.get("name"), str):
            continue
        name = " ".join(item["name"].split())[:200]
        replies = item.get("replies")
        total = replies.get("totalItems") if isinstance(replies, dict) else 0
        if name and name not in (n for n, _ in options):
            options.append((name, total if isinstance(total, int) and total >= 0 else 0))
    return options if len(options) >= 2 else None


def _strip_poll_fallback(html: str) -> str:
    from .serialize import POLL_FALLBACK_MARK
    cut = html.rfind(POLL_FALLBACK_MARK)
    return html[:cut] if cut >= 0 else html


def _apply_poll(thread: Thread, obj: dict, options: list[tuple[str, int]] | None) -> None:
    """Create or update a remote thread's poll from its object (counts come from its server)."""
    if options is None:
        return
    poll = thread.poll
    if poll is None:
        poll = thread.poll = Poll()
    if [o.name for o in poll.options] != [n for n, _ in options]:
        poll.options = [PollOption(position=i, name=n, votes=c) for i, (n, c) in enumerate(options)]
    else:
        for opt, (_, count) in zip(poll.options, options):
            opt.votes = count
    poll.multiple = not isinstance(obj.get("oneOf"), list)
    end = _parse_time(obj.get("endTime"), allow_future=True)
    closed = obj.get("closed")
    if isinstance(closed, str):
        end = _parse_time(closed, allow_future=True) or end
    elif closed is True and end is None:
        end = utcnow()
    poll.closes_at = end
    voters = obj.get("votersCount")
    poll.voters_count = voters if isinstance(voters, int) and voters >= 0 else max(
        (o.votes for o in poll.options), default=0)
    poll.fetched_at = utcnow()


def _vote_name(obj: dict) -> str | None:
    """A Mastodon poll vote is a Note with a `name` (the option) and no content."""
    name = obj.get("name")
    if obj.get("type") != "Note" or not isinstance(name, str) or not name.strip():
        return None
    content = obj.get("content")
    return name if not (isinstance(content, str) and content.strip()) else None


def _on_vote(db: Session, obj: dict, actor: User) -> bool:
    """Count a vote on one of our polls. True if `obj` was a vote (counted or not)."""
    name = _vote_name(obj)
    target = _find_content(db, id_of(obj.get("inReplyTo"))) if name else None
    if not isinstance(target, Thread) or target.poll is None:
        return False
    if not target.local:
        return True   # a vote on someone else's poll: not ours to count, and not a reply
    ap_id = obj.get("id") if isinstance(obj.get("id"), str) else None
    if ap_id and host_of(ap_id) != host_of(actor.ap_id):
        return True
    services.record_remote_vote(db, actor, target, name, ap_id)
    return True


POLL_REFRESH = timedelta(minutes=10)
_refreshing: set[int] = set()
_refresh_lock = threading.Lock()


def poll_needs_refresh(thread: Thread) -> bool:
    poll = thread.poll
    if thread.local or poll is None:
        return False
    if poll.closed and poll.fetched_at and poll.closes_at and poll.fetched_at > poll.closes_at:
        return False   # final counts already in
    return poll.fetched_at is None or utcnow() - poll.fetched_at > POLL_REFRESH


def refresh_poll(thread_id: int) -> None:
    """Fetch a remote thread again for its poll's current counts."""
    with SessionLocal() as db:
        thread = db.get(Thread, thread_id)
        if thread is None or thread.local or thread.poll is None:
            return
        thread.poll.fetched_at = utcnow()
        db.commit()
        try:
            obj = fetch_json(db, thread.ap_id)
        except FetchError as e:
            log.info("could not refresh poll %s: %s", thread.ap_id, e)
            return
        if obj.get("id") != thread.ap_id or id_of(obj.get("attributedTo")) != thread.author.ap_id:
            return
        _apply_poll(thread, obj, _poll_options(obj))
        db.commit()


def start_poll_refresh(thread_id: int) -> None:
    with _refresh_lock:
        if thread_id in _refreshing:
            return
        _refreshing.add(thread_id)

    def run():
        try:
            refresh_poll(thread_id)
        except Exception:
            log.exception("refreshing poll of thread %s failed", thread_id)
        finally:
            with _refresh_lock:
                _refreshing.discard(thread_id)

    threading.Thread(target=run, daemon=True, name="fedibbs-poll").start()


NOTIFY_MAX_AGE = timedelta(days=2)


def _notify_recent(db: Session, item: Thread | Post, is_new: bool, published: datetime) -> None:
    """Notify local users about remote content, unless it's old (e.g. fetched by a backfill)."""
    if utcnow() - published <= NOTIFY_MAX_AGE:
        services.notify_for(db, item, new=is_new)


# ---- entry point --------------------------------------------------------------------------


def handle(db: Session, activity: dict, signer: User | Subforum) -> None:
    actor_id = id_of(activity.get("actor"))
    if actor_id != signer.ap_id:
        raise InboxError("activity actor does not match signature", 401)
    if isinstance(signer, User) and signer.is_suspended:
        return
    if not _mark_seen(db, activity.get("id")):
        return
    kind = activity.get("type")
    handler = {
        "Follow": _on_follow,
        "Undo": _on_undo,
        "Accept": _on_accept,
        "Reject": _on_reject,
        "Announce": _on_announce,
        "Create": _on_create,
        "Update": _on_update,
        "Delete": _on_delete,
        "Lock": _on_lock,
        "Add": _on_collection,
        "Remove": _on_collection,
        "Like": _on_like,
        "Flag": _on_flag,
        "Block": _on_block,
        "Resolve": _on_resolve,
    }.get(kind)
    if handler is None:
        log.debug("ignoring %s from %s", kind, actor_id)
        db.commit()
        return
    handler(db, activity, signer)
    db.commit()


# ---- reports -------------------------------------------------------------------------------

MAX_FLAG_OBJECTS = 20


def _on_flag(db: Session, act: dict, actor: User | Subforum) -> None:
    """Another server reporting something here.

    - Lemmy: a user Flags a post or comment, sent to the subforum. Kept if the subforum is ours.
    - Mastodon: the server's instance actor Flags an account, often with some of its posts.
      Posts in our subforums become reports for their moderators; otherwise the account,
      if it's ours, becomes a report for the admins.
    Reports about content elsewhere are ignored: moderating it is up to its own server.
    """
    from ..content import html_to_text
    if not isinstance(actor, User):
        return
    flag_id = act.get("id") if isinstance(act.get("id"), str) else None
    if flag_id and db.scalar(select(Report.id).where(Report.ap_id == flag_id)) is not None:
        return
    reason = act.get("content") or act.get("summary") or ""
    reason = html_to_text(reason if isinstance(reason, str) else "")[: services.MAX_REPORT_REASON].strip()
    origin = host_of(actor.ap_id)
    items, accounts = [], []
    for ref in as_list(act.get("object"))[:MAX_FLAG_OBJECTS]:
        ref_id = id_of(ref)
        item = _find_content(db, ref_id)
        if item is not None:
            sf = _subforum_of(item)
            # Ours, or one that someone here moderates (its server passes its reports on to them).
            if not item.deleted and (sf.local or (host_of(sf.ap_id) == origin and _moderated_here(db, sf))):
                items.append(item)
            continue
        target = find_actor(db, ref_id) if ref_id else None
        if isinstance(target, User) and target.local:
            accounts.append(target)
    rows = []
    for item in items:
        thread = item if isinstance(item, Thread) else item.thread
        rows.append(Report(thread_id=thread.id, post_id=item.id if isinstance(item, Post) else None,
                           target_user_id=item.author_id, subforum_id=thread.subforum_id))
    if not rows:
        rows = [Report(target_user_id=u.id) for u in accounts[:1]]
    for n, report in enumerate(rows):
        report.reporter_id = actor.id
        report.reason = reason
        report.origin_domain = origin
        if flag_id:
            report.ap_id = flag_id if n == 0 else f"{flag_id}#{n}"
        db.add(report)
    for item in items:
        outbound.report_to_moderators(db, item, reason, origin)
    if rows:
        log.info("report from %s about %d item(s)", origin, len(rows))


# ---- follows -------------------------------------------------------------------------------


def _local_subforum(db: Session, ap_id: str | None) -> Subforum | None:
    if not ap_id:
        return None
    return db.scalar(select(Subforum).where(Subforum.ap_id == ap_id, Subforum.local.is_(True)))


def _on_follow(db: Session, act: dict, actor: User | Subforum) -> None:
    sf = _local_subforum(db, id_of(act.get("object")))
    if sf is None or not isinstance(actor, User) or not services.federates(sf):
        return                       # a subforum kept on this server isn't known elsewhere
    if sf.deleted or services.is_banned(db, actor, sf):
        outbound.reject_follow(db, sf, actor, act)
        return
    sub = db.scalar(select(Subscription).where(Subscription.subforum_id == sf.id, Subscription.user_id == actor.id))
    if sub is None:
        sub = Subscription(subforum_id=sf.id, user_id=actor.id)
        db.add(sub)
    sub.accepted = True
    sub.follow_ap_id = act.get("id")
    db.flush()
    outbound.accept_follow(db, sf, actor, act)
    from ..discovery import learn_software
    learn_software(db, host_of(actor.ap_id))


def _on_undo(db: Session, act: dict, actor: User | Subforum) -> None:
    inner = act.get("object")
    inner_id = id_of(inner)
    if isinstance(actor, Subforum):
        return  # group-issued Undo only matters inside an Announce
    if isinstance(inner, dict) and inner.get("type") == "Follow" or (
        isinstance(inner, str) and db.scalar(select(Subscription).where(Subscription.follow_ap_id == inner))
    ):
        target = id_of(inner.get("object")) if isinstance(inner, dict) else None
        q = select(Subscription).where(Subscription.user_id == actor.id)
        if target:
            sf = _local_subforum(db, target)
            if sf is None:
                return
            q = q.where(Subscription.subforum_id == sf.id)
        else:
            q = q.where(Subscription.follow_ap_id == inner_id)
        for sub in db.scalars(q).all():
            db.delete(sub)
        return
    if isinstance(inner, dict) and inner.get("type") == "Like" or (
        isinstance(inner, str) and db.scalar(select(Like.id).where(Like.ap_id == inner, Like.user_id == actor.id))
    ):
        item = _apply_like(db, actor, inner, on=False)
        if item is not None and _subforum_of(item).local:
            outbound.announce(db, _subforum_of(item), act)
        return
    if isinstance(inner, dict) and inner.get("type") == "Block":
        sf = _local_subforum(db, id_of(inner.get("target")))
        target = find_actor(db, id_of(inner.get("object")) or "")
        if sf is not None:
            if isinstance(target, User):
                _moderate(db, act, actor, sf, lambda: services.unban_user(db, actor, sf, target))
        else:
            _site_ban(db, inner, actor, ban=False)
        return
    if isinstance(inner, dict) and inner.get("type") == "Lock":
        _on_lock(db, act, actor, lock=False)
        return
    if isinstance(inner, dict) and inner.get("type") == "Delete":
        item = _find_content(db, id_of(inner.get("object")))
        if item is not None and item.author_id == actor.id:
            services.set_remote_deleted(db, item, False)
            sf = _subforum_of(item)
            if sf.local and not item.held:
                outbound.announce(db, sf, act)
        elif item is not None:
            _moderate(db, act, actor, _subforum_of(item), lambda: services.restore_removed(db, actor, item))


# ---- moderators of our subforums on other servers ----------------------------------------------


def _moderate(db: Session, act: dict, actor: User | Subforum, sf: Subforum, do) -> None:
    """Someone on another server moderating a local subforum, from there. `do` is the service function
    for it, which checks and logs it as it would for a moderator here; the Group then announces `act`.
    Ignored unless they're one of its moderators."""
    if not isinstance(actor, User) or not sf.local or sf.deleted or not services.federates(sf) \
            or not services.is_moderator(db, actor, sf):
        return
    try:
        with outbound.relaying(act):
            do()
    except services.ServiceError as e:
        log.info("%s by %s in %s refused: %s", act.get("type"), actor.ap_id, sf.name, e.message)


def _on_lock(db: Session, act: dict, actor: User | Subforum, lock: bool = True) -> None:
    obj = act.get("object") if lock else act["object"].get("object")
    thread = _find_content(db, id_of(obj))
    if not isinstance(thread, Thread):
        return
    if _from_home(actor, thread.subforum):
        thread.locked = lock
        return
    _moderate(db, act, actor, thread.subforum, lambda: services.set_locked(db, actor, thread, lock))


def _from_home(actor: User | Subforum, sf: Subforum) -> bool:
    """Whether someone on a remote subforum's own server did this. Mbin sends its moderators' locks
    and pins straight from them, without the Group announcing them."""
    return isinstance(actor, User) and not sf.local and host_of(actor.ap_id) == host_of(sf.ap_id)


def _on_collection(db: Session, act: dict, actor: User | Subforum) -> None:
    """Add to or Remove from one of our subforums' collections: pinned threads, or moderators. Who
    moderates is decided here, so from elsewhere a moderator can only take themselves off."""
    target, add = id_of(act.get("target")) or "", act.get("type") == "Add"
    if target.endswith("/featured"):
        thread = _find_content(db, id_of(act.get("object")))
        if isinstance(thread, Thread) and _from_home(actor, thread.subforum):
            if host_of(target) == host_of(thread.subforum.ap_id):
                thread.pinned = add
        elif isinstance(thread, Thread) and target == f"{thread.subforum.ap_id}/featured":
            _moderate(db, act, actor, thread.subforum, lambda: services.set_pinned(db, actor, thread, add))
    elif target.endswith("/moderators") and not add and id_of(act.get("object")) == actor.ap_id:
        sf = _local_subforum(db, target.removesuffix("/moderators"))
        if sf is not None:
            _moderate(db, act, actor, sf, lambda: services.remove_moderator(db, actor, sf, actor))


def _find_subscription_for(db: Session, group: Subforum, follow) -> Subscription | None:
    follow_id = id_of(follow)
    if follow_id:
        sub = db.scalar(select(Subscription).where(Subscription.subforum_id == group.id,
                                                   Subscription.follow_ap_id == follow_id))
        if sub is not None:
            return sub
    if isinstance(follow, dict):
        follower = find_actor(db, id_of(follow.get("actor")) or "")
        if isinstance(follower, User) and follower.local:
            return db.scalar(select(Subscription).where(Subscription.subforum_id == group.id,
                                                        Subscription.user_id == follower.id))
    return None


def _on_accept(db: Session, act: dict, actor: User | Subforum) -> None:
    if not isinstance(actor, Subforum) or actor.local:
        return
    sub = _find_subscription_for(db, actor, act.get("object"))
    if sub is None:
        return
    first = not sub.accepted
    sub.accepted = True
    db.flush()
    if first:
        start_backfill(actor.id)


def _on_reject(db: Session, act: dict, actor: User | Subforum) -> None:
    if not isinstance(actor, Subforum) or actor.local:
        return
    sub = _find_subscription_for(db, actor, act.get("object"))
    if sub is not None:
        db.delete(sub)


# ---- content sent directly ---------------------------------------------------------------


def _object_from(db: Session, act: dict) -> dict | None:
    obj = act.get("object")
    if isinstance(obj, str):
        try:
            obj = fetch_json(db, obj)
        except FetchError:
            return None
    return obj if isinstance(obj, dict) else None


def _on_create(db: Session, act: dict, actor: User | Subforum) -> None:
    if not isinstance(actor, User):
        return
    obj = _object_from(db, act)
    if obj is None or id_of(obj.get("attributedTo")) != actor.ap_id:
        return
    if _on_vote(db, obj, actor):
        return
    if _is_private(obj, act):
        # Never stored as a public post: a direct message, or meant for the author's followers only.
        if not _to_followers(obj, act, actor):
            _on_private_message(db, obj, act, actor)
        return
    # Only accept direct content for our own subforums, or for threads we already have.
    target = _target_group(db, obj, allow_fetch=False)
    local_target = target is not None and target.local
    item = store_object(db, obj, actor, target if local_target else None,
                        allow_fetch=local_target, check_permissions=local_target)
    if item is not None and not item.held:
        sf = _subforum_of(item)
        if sf.local:
            outbound.announce(db, sf, act)


# ---- private messages ---------------------------------------------------------------------


def _addresses(obj: dict, act: dict) -> list[str]:
    found = [id_of(a) for a in as_list(obj.get("to")) + as_list(obj.get("cc"))]
    if not any(found):
        found = [id_of(a) for a in as_list(act.get("to")) + as_list(act.get("cc"))]
    return [a for a in found if a]


def _is_private(obj: dict, act: dict) -> bool:
    """A ChatMessage, or an object addressed to someone but not to the public. (Objects with no
    addressing at all are treated as public, as they always were.)"""
    if obj.get("type") == "ChatMessage":
        return True
    addresses = _addresses(obj, act)
    return bool(addresses) and not any(a in PUBLIC_ALIASES for a in addresses)


def _to_followers(obj: dict, act: dict, actor: User) -> bool:
    return any(a == f"{actor.ap_id}/followers" or a.endswith("/followers") for a in _addresses(obj, act))


_LEADING_MENTION = re.compile(
    r'^(\s*<p>)\s*(?:<span class="h-card"[^>]*>\s*)?<a [^>]*>@(?:<span>)?[^<]*(?:</span>)?[^<]*</a>'
    r'(?:\s*</span>)?\s*', re.S)


def _strip_leading_mentions(html: str) -> str:
    """'<p>@alice @bob hi</p>' -> '<p>hi</p>': a direct message starts by naming whom it's to."""
    for _ in range(MAX_MESSAGE_ADDRESSES):
        stripped = _LEADING_MENTION.sub(r"\1", html, count=1)
        if stripped == html:
            break
        html = stripped
    return re.sub(r"^\s*<p>\s*</p>", "", html)


MAX_MESSAGE_ADDRESSES = 40


def _on_private_message(db: Session, obj: dict, act: dict, actor: User) -> None:
    if obj.get("type") not in ("Note", "ChatMessage"):
        return
    ap_id = obj.get("id")
    if not isinstance(ap_id, str) or len(ap_id) > 2048 or urls.is_local(ap_id) or host_of(ap_id) != host_of(actor.ap_id):
        return
    if obj.get("type") == "ChatMessage":
        actor.chat_messages = True
    if db.scalar(select(Message.id).where(Message.ap_id == ap_id)) is not None:
        return
    recipients: list[User] = []
    fetched = 0
    for address in dict.fromkeys(_addresses(obj, act)[:MAX_MESSAGE_ADDRESSES]):
        if address == actor.ap_id or address in PUBLIC_ALIASES:
            continue
        if urls.is_local(address):
            u = db.scalar(select(User).where(User.ap_id == address, User.local.is_(True)))
        else:
            u = find_actor(db, address)
            if u is None and fetched < services.MAX_PARTICIPANTS:
                fetched += 1
                try:
                    u = get_actor(db, address)
                except FetchError:
                    u = None
        if isinstance(u, User):
            recipients.append(u)
    context = obj.get("context") or obj.get("conversation")
    context = context if isinstance(context, str) and len(context) <= 2048 else None
    services.receive_message(
        db, actor, recipients, _strip_leading_mentions(_object_html(obj)), ap_id=ap_id,
        published=_parse_time(obj.get("published")) or utcnow(), source=_markdown_source(obj),
        reply_to=id_of(obj.get("inReplyTo")), context=context)


def _on_update(db: Session, act: dict, actor: User | Subforum) -> None:
    obj = _object_from(db, act)
    if obj is None:
        return
    if isinstance(actor, Subforum) or obj.get("type") in ("Person", "Group", "Service", "Application"):
        if obj.get("id") == actor.ap_id:
            get_actor(db, actor.ap_id, refresh=True)
        return
    if id_of(obj.get("attributedTo")) != actor.ap_id:
        return
    msg = db.scalar(select(Message).where(Message.ap_id == obj.get("id"))) if isinstance(obj.get("id"), str) else None
    if msg is not None:
        if msg.sender_id == actor.id and not msg.deleted:
            msg.content_html = _strip_leading_mentions(_object_html(obj))
            msg.source = _markdown_source(obj)
            msg.updated_at = utcnow()
        return
    existing = _find_content(db, obj.get("id"))
    if existing is None:
        return  # we don't create content from Updates of things we never saw
    item = store_object(db, obj, actor, _subforum_of(existing), allow_fetch=False)
    if item is not None and not item.held and _subforum_of(item).local:
        outbound.announce(db, _subforum_of(item), act)


def _delete_actor(db: Session, user: User, remove_data: bool = True) -> None:
    """A remote account was deleted. Its posts go too, unless its server said `removeData: false`
    (Lemmy, when the person chose to keep them)."""
    user.is_suspended = True
    if not remove_data:
        return
    db.execute(update(Thread).where(Thread.author_id == user.id).values(deleted=True))
    db.execute(update(Post).where(Post.author_id == user.id).values(deleted=True))
    services.recount_replies(db, Thread.id.in_(select(Post.thread_id).where(Post.author_id == user.id)))
    db.execute(update(Report).where(Report.kind == "held", Report.status == "open", Report.target_user_id == user.id)
               .values(status="dismissed", handled_at=utcnow()))


def _on_delete(db: Session, act: dict, actor: User | Subforum) -> None:
    target_id = id_of(act.get("object"))
    if target_id == actor.ap_id and isinstance(actor, User):
        _delete_actor(db, actor, remove_data=act.get("removeData") is not False)
        return
    msg = db.scalar(select(Message).where(Message.ap_id == target_id)) if target_id else None
    if msg is not None:
        if isinstance(actor, User) and msg.sender_id == actor.id:
            msg.deleted, msg.content_html, msg.source = True, "", None
        return
    item = _find_content(db, target_id)
    if item is None or not isinstance(actor, User):
        return
    if item.author_id != actor.id:
        why = act.get("summary") if isinstance(act.get("summary"), str) else ""
        remove = services.delete_thread if isinstance(item, Thread) else services.delete_post
        _moderate(db, act, actor, _subforum_of(item), lambda: remove(db, actor, item, why[:500]))
        return
    was_held = item.held
    services.set_remote_deleted(db, item, True)
    sf = _subforum_of(item)
    if sf.local and not was_held:
        outbound.announce(db, sf, act)


# ---- likes -------------------------------------------------------------------------------------


def _apply_like(db: Session, user: User, like, on: bool, group: Subforum | None = None) -> Thread | Post | None:
    """Record (or, with on=False, remove) `user`'s Like. `like` is the Like activity or, for
    an Undo, possibly just its id. Returns the liked item if anything changed."""
    like_id = id_of(like)
    if isinstance(like, dict):
        if id_of(like.get("actor")) not in (None, user.ap_id):
            return None
        item = _find_content(db, id_of(like.get("object")))
    else:
        row = db.scalar(select(Like).where(Like.ap_id == like_id, Like.user_id == user.id)) if like_id else None
        item = None if row is None else (db.get(Thread, row.thread_id) if row.thread_id else db.get(Post, row.post_id))
    if item is None:
        return None
    sf = _subforum_of(item)
    if group is not None and sf.id != group.id:
        return None
    if on:
        if item.deleted or item.author_id == user.id or services.is_banned(db, user, sf) \
                or not services.can_read_subforum(db, user, sf) or (not user.local and not services.federates(sf)):
            return None
        return item if services.record_like(db, user, item, ap_id=like_id) is not None else None
    row = services.find_like(db, user, item)
    if row is None:
        return None
    db.delete(row)
    db.flush()
    return item


def _on_like(db: Session, act: dict, actor: User | Subforum) -> None:
    if not isinstance(actor, User):
        return
    item = _find_content(db, id_of(act.get("object")))
    if item is None:
        return
    sf = _subforum_of(item)
    # Direct Likes count for our own subforums and for our users' posts; others arrive via their group.
    if not (sf.local or item.author.local):
        return
    if _apply_like(db, actor, act, on=True) is not None and sf.local:
        outbound.announce(db, sf, act)


# ---- activity relayed by a remote Group -------------------------------------------------


def _on_announce(db: Session, act: dict, group: User | Subforum) -> None:
    if not isinstance(group, Subforum) or group.local:
        return  # we only process Announces from remote groups (not boosts by users)
    inner = act.get("object")
    if not _has_local_subscribers(db, group) and not _moderated_here(db, group) and not (
            isinstance(inner, dict) and urls.is_local(id_of(inner.get("object")))
            and (id_of(inner.get("target")) or "").endswith("/moderators")):
        return
    if isinstance(inner, str):
        # Could be an Announce of a bare object (Mastodon-style boost) or an activity id.
        try:
            inner = fetch_json(db, inner)
        except FetchError:
            return
    if not isinstance(inner, dict):
        return
    if inner.get("type") in CONTENT_TYPES:
        inner = {"type": "Create", "id": None, "actor": id_of(inner.get("attributedTo")), "object": inner}
    elif inner.get("id") and not _mark_seen(db, inner["id"]):
        return
    _apply_group_activity(db, inner, group)


def _apply_group_activity(db: Session, inner: dict, group: Subforum) -> None:
    kind = inner.get("type")
    obj = inner.get("object")

    if kind in ("Create", "Update"):
        if urls.is_local(id_of(obj)):
            return  # our own content echoed back; we are authoritative for it
        if isinstance(obj, str) or (isinstance(obj, dict) and host_of(obj.get("id")) != host_of(group.ap_id)):
            # Relayed from a third host: fetch the authoritative copy.
            try:
                obj = fetch_json(db, id_of(obj) or "")
            except FetchError:
                return
        if not isinstance(obj, dict):
            return
        if obj.get("type") == "Group" and obj.get("id") == group.ap_id:
            get_actor(db, group.ap_id, refresh=True)
            return
        author_id = id_of(obj.get("attributedTo"))
        if not author_id:
            return
        try:
            author = get_user(db, author_id)
        except FetchError:
            return
        if kind == "Update" and _find_content(db, obj.get("id")) is None:
            return
        try:
            store_object(db, obj, author, group, trusted_group=True)
        except InboxError as e:
            log.info("rejected relayed object from %s: %s", group.ap_id, e)
        return

    if kind == "Like" or (kind == "Undo" and isinstance(obj, dict) and obj.get("type") == "Like"):
        liker_id = id_of(inner.get("actor"))
        if not liker_id or urls.is_local(liker_id):
            return  # our own users' likes echoed back
        try:
            liker = get_user(db, liker_id)
        except FetchError:
            return
        if not liker.is_suspended:
            _apply_like(db, liker, inner if kind == "Like" else obj, on=kind == "Like", group=group)
        return

    if kind in ("Delete", "Undo") and not (kind == "Undo" and not isinstance(obj, dict)):
        target = obj if kind == "Delete" else obj.get("object") if isinstance(obj, dict) else None
        undo_kind = obj.get("type") if kind == "Undo" and isinstance(obj, dict) else None
        if kind == "Undo" and undo_kind == "Lock":
            item = _find_content(db, id_of(target))
            if isinstance(item, Thread) and item.subforum_id == group.id:
                item.locked = False
            return
        if kind == "Undo" and undo_kind == "Block":
            _apply_ban(db, group, obj, ban=False)
            return
        if kind == "Undo" and undo_kind != "Delete":
            return
        item = _find_content(db, id_of(target))
        if item is not None and _subforum_of(item).id == group.id:
            services.set_remote_deleted(db, item, kind == "Delete")
        return

    if kind == "Lock":
        item = _find_content(db, id_of(obj))
        if isinstance(item, Thread) and item.subforum_id == group.id:
            item.locked = True
        return

    if kind in ("Add", "Remove"):
        target = id_of(inner.get("target")) or ""
        if target.endswith("/featured") or target.endswith("/stickied"):
            item = _find_content(db, id_of(obj))
            if isinstance(item, Thread) and item.subforum_id == group.id:
                item.pinned = kind == "Add"
        elif target.endswith("/moderators") and host_of(target) == host_of(group.ap_id):
            user = find_actor(db, id_of(obj) or "")
            if isinstance(user, User):
                _set_moderator(db, group, user, kind == "Add")
        return

    if kind == "Block":
        _apply_ban(db, group, inner, ban=True)


def _apply_ban(db: Session, group: Subforum, block: dict, ban: bool) -> None:
    target = find_actor(db, id_of(block.get("object")) or "")
    if not isinstance(target, User):
        return
    existing = db.scalar(select(SubforumBan).where(SubforumBan.subforum_id == group.id,
                                                   SubforumBan.user_id == target.id))
    if ban:
        if existing is None:
            existing = SubforumBan(subforum_id=group.id, user_id=target.id)
            db.add(existing)
        existing.reason = block.get("summary") if isinstance(block.get("summary"), str) else None
        existing.expires_at = _block_end(block)
        if block.get("removeData") is True:
            _remove_content(db, target, Thread.subforum_id == group.id)
    elif existing is not None:
        db.delete(existing)


def _block_end(block: dict) -> datetime | None:
    """When a temporary ban ends: Lemmy 0.18-0.19 send `expires`, Lemmy 1.0 sends `endTime`."""
    return _parse_time(block.get("endTime") or block.get("expires"), allow_future=True)


def _remove_content(db: Session, user: User, where) -> None:
    """A ban with removeData: remove `user`'s threads and replies in the threads matching `where`
    (Lemmy doesn't send separate Deletes for them)."""
    for item in db.scalars(select(Thread).where(Thread.author_id == user.id, where)).all():
        services.set_remote_deleted(db, item, True)
    for item in db.scalars(select(Post).join(Thread, Thread.id == Post.thread_id)
                           .where(Post.author_id == user.id, where)).all():
        services.set_remote_deleted(db, item, True)


def _site_ban(db: Session, block: dict, actor: User, ban: bool) -> None:
    """A Lemmy instance banning a user site-wide (Block whose target is the instance itself).

    Banned by their own server: they're suspended here too (until the ban ends), and with
    removeData all their content is removed. Banned by another server: only their content in
    that server's subforums is removed, as Lemmy does."""
    target = id_of(block.get("target")) or ""
    if not target or find_actor(db, target) is not None:
        return   # a subforum ban sent directly: those only count when the subforum announces them
    if host_of(target) != host_of(actor.ap_id):
        return   # only an instance's own admins ban from it
    user = find_actor(db, id_of(block.get("object")) or "")
    if not isinstance(user, User) or user.local:
        return
    home = host_of(user.ap_id) == host_of(target)
    if not ban:
        if home and user.suspended:
            user.suspended, user.suspended_until = False, None
        return
    if home:
        user.suspended, user.suspended_until = True, _block_end(block)
    if block.get("removeData") is True:
        if home:
            _remove_content(db, user, Thread.id.is_not(None))
        else:
            instance_groups = select(Subforum.id).where(Subforum.local.is_(False),
                                                        Subforum.ap_id.like(f"%://{host_of(target)}/%"))
            _remove_content(db, user, Thread.subforum_id.in_(instance_groups))


def _on_block(db: Session, act: dict, actor: User | Subforum) -> None:
    if not isinstance(actor, User):
        return
    sf = _local_subforum(db, id_of(act.get("target")))
    if sf is None:
        _site_ban(db, act, actor, ban=True)
        return
    target = find_actor(db, id_of(act.get("object")) or "")
    if isinstance(target, User):
        why = act.get("summary") if isinstance(act.get("summary"), str) else ""
        _moderate(db, act, actor, sf, lambda: services.ban_user(
            db, actor, sf, target, why[:500], act.get("removeData") is True, until=_block_end(act)))


def _on_resolve(db: Session, act: dict, actor: User | Subforum) -> None:
    """Lemmy 1.0: a moderator on the server we sent a report to marked it handled."""
    flag = act.get("object")
    report = db.scalar(select(Report).where(Report.ap_id == id_of(flag), Report.status == "open")) if id_of(flag) else None
    if report is not None and report.sent_to and report.sent_to == host_of(actor.ap_id):
        report.status, report.handled_at = "resolved", utcnow()


# ---- backfill -------------------------------------------------------------------------------


def backfill(subforum_id: int, limit: int = 20) -> int:
    """Pull recent threads from a remote Group's outbox. Returns threads stored."""
    stored = 0
    with SessionLocal() as db:
        sf = db.get(Subforum, subforum_id)
        if sf is None or sf.local:
            return 0
        try:
            sync_moderators(db, sf)
            db.commit()
        except FetchError as e:
            db.rollback()
            log.info("could not read the moderators of %s: %s", sf.ap_id, e)
        if not sf.outbox_url:
            return 0
        try:
            outbox = fetch_json(db, sf.outbox_url)
            page = outbox
            if "orderedItems" not in outbox and "items" not in outbox and outbox.get("first"):
                first = outbox["first"]
                page = first if isinstance(first, dict) else fetch_json(db, first)
        except FetchError as e:
            log.info("backfill of %s failed: %s", sf.ap_id, e)
            return 0
        items = (page.get("orderedItems") or page.get("items") or [])[:limit]
        for item in items:
            try:
                if isinstance(item, dict) and item.get("type") == "Announce":
                    item = item.get("object")
                if isinstance(item, dict) and item.get("type") == "Create":
                    _apply_group_activity(db, item, sf)
                    db.commit()
                    stored += 1
            except Exception as e:  # one bad item shouldn't stop the rest
                db.rollback()
                log.info("backfill item failed: %s", e)
    return stored


_backfilling: set[int] = set()
_backfilling_lock = threading.Lock()


def backfill_running(subforum_id: int) -> bool:
    """Whether recent threads are being fetched for this remote forum right now."""
    with _backfilling_lock:
        return subforum_id in _backfilling


def start_backfill(subforum_id: int) -> None:
    """Fetch a remote forum's recent threads in the background (once at a time per forum)."""
    with _backfilling_lock:
        if subforum_id in _backfilling:
            return
        _backfilling.add(subforum_id)

    def run():
        try:
            backfill(subforum_id)
        except Exception:
            log.exception("backfill of subforum %s failed", subforum_id)
        finally:
            with _backfilling_lock:
                _backfilling.discard(subforum_id)

    threading.Thread(target=run, daemon=True, name="fedibbs-backfill").start()
