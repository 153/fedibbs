"""Turn local database rows into ActivityStreams JSON."""

from __future__ import annotations

import html
from datetime import datetime
from urllib.parse import urlsplit

from sqlalchemy import func, select
from sqlalchemy.orm import Session, object_session

from .. import urls
from ..config import settings
from ..content import mentioned_urls
from ..objectlinks import object_link_tags, parse_aliases
from ..models import Post, Subforum, SubforumModerator, Subscription, Thread, User
from . import AS_PUBLIC, CONTEXT


def iso(dt: datetime | None) -> str | None:
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ") if dt else None


def with_context(obj: dict) -> dict:
    return {"@context": CONTEXT, **obj}


def _public_key(owner: str, pem: str | None) -> dict:
    return {"id": f"{owner}#main-key", "owner": owner, "publicKeyPem": pem}


def user_actor(user: User) -> dict:
    ap_id = user.ap_id
    actor = {
        "type": "Person",
        "id": ap_id,
        "preferredUsername": user.username,
        "name": user.display_name or user.username,
        "summary": user.bio or "",
        "url": ap_id,
        "inbox": f"{ap_id}/inbox",
        "outbox": f"{ap_id}/outbox",
        "endpoints": {"sharedInbox": urls.shared_inbox()},
        "publicKey": _public_key(ap_id, user.public_key_pem),
        "published": iso(user.created_at),
        "discoverable": True,
        "manuallyApprovesFollowers": False,
    }
    if user.avatar_url:
        url = settings.base_url + user.avatar_url if user.avatar_url.startswith("/") else user.avatar_url
        actor["icon"] = {"type": "Image", "mediaType": "image/png", "url": url}
    if user.signature_html and settings.signature_max_length:
        actor["signature"] = user.signature_html
    return with_context(actor)


def subforum_actor(sf: Subforum) -> dict:
    ap_id = sf.ap_id
    logo = {"icon": {"type": "Image", "mediaType": "image/png", "url": settings.base_url + sf.logo_url}} \
        if sf.logo_url else {}
    return with_context({
        "type": "Group",
        "id": ap_id,
        "preferredUsername": sf.name,
        "name": sf.title or sf.name,
        "summary": sf.description or "",
        "url": ap_id,
        "inbox": f"{ap_id}/inbox",
        "outbox": f"{ap_id}/outbox",
        "followers": f"{ap_id}/followers",
        "attributedTo": f"{ap_id}/moderators",
        "moderators": f"{ap_id}/moderators",
        "featured": f"{ap_id}/featured",
        "endpoints": {"sharedInbox": urls.shared_inbox()},
        "publicKey": _public_key(ap_id, sf.public_key_pem),
        "postingRestrictedToMods": sf.posting_restricted_to_mods,
        "published": iso(sf.created_at),
        "sensitive": sf.nsfw,
        **logo,
    })


def instance_actor(public_pem: str) -> dict:
    ap_id = urls.instance_actor()
    return with_context({
        "type": "Application",
        "id": ap_id,
        "preferredUsername": settings.domain,
        "name": settings.instance_name,
        "inbox": urls.shared_inbox(),
        "outbox": f"{ap_id}/outbox",
        "url": urls.base(),
        "publicKey": _public_key(ap_id, pem=public_pem),
        "manuallyApprovesFollowers": True,
    })


def site_actor(public_pem: str, since: datetime) -> dict:
    """What Lemmy reads at a server's address itself, to know the site (its name, for one)."""
    return {**instance_actor(public_pem), "id": f"{urls.base()}/", "published": iso(since),
            "icon": {"type": "Image", "url": f"{urls.base()}/icon/{settings.site_accent}-180.png", "mediaType": "image/png"},
            "publicKey": _public_key(f"{urls.base()}/", pem=public_pem)}


def report_actor(public_pem: str) -> dict:
    """Who passes reports on to moderators elsewhere: Lemmy takes them only from a person or a bot."""
    ap_id = urls.report_actor()
    return with_context({
        "type": "Service",
        "id": ap_id,
        "preferredUsername": "reports.bot",
        "name": f"Reports from {settings.instance_name}",
        "inbox": urls.shared_inbox(),
        "outbox": f"{urls.instance_actor()}/outbox",
        "url": urls.base(),
        "publicKey": _public_key(ap_id, pem=public_pem),
        "endpoints": {"sharedInbox": urls.shared_inbox()},
        "manuallyApprovesFollowers": True,
        "discoverable": False,
    })


def _add_mentions(obj: dict, html: str) -> None:
    """Mention tags (so other servers notify the people mentioned) and cc them."""
    hrefs = mentioned_urls(html)
    if not hrefs:
        return
    obj["tag"] = [{"type": "Mention", "href": h, "name": "@" + h.rstrip("/").rsplit("/", 1)[-1]} for h in hrefs]
    obj["cc"] = list(dict.fromkeys([*obj["cc"], *(h for h in hrefs if not urls.is_local(h))]))


def add_custom_emoji(obj: dict) -> None:
    """Smilies go out as Mastodon-style custom emoji: :name: in the text, and an Emoji tag each."""
    from ..smilies import as_custom_emoji
    if "smilie" not in (obj.get("content") or ""):
        return
    obj["content"], tags = as_custom_emoji(obj["content"])
    if tags:
        obj["tag"] = [*obj.get("tag", []), *tags]


def _add_object_links(obj: dict, item: Thread | Post) -> None:
    """FEP-e232 tags for links to threads and replies we hold (by their canonical ids)."""
    db = object_session(item)
    if db is None:
        return
    tags = object_link_tags(db, item.content_html or "", parse_aliases(item.object_links))
    if tags:
        obj["tag"] = [*obj.get("tag", []), *tags]


def _add_attachment(obj: dict, item: Thread | Post) -> None:
    attachments = []
    for a in item.attachments:
        url = settings.base_url + a.url if a.url.startswith("/") else a.url
        att = {"type": "Image" if a.is_image else "Document", "url": url}
        if a.media_type:
            att["mediaType"] = a.media_type
        if a.name:
            att["name"] = a.name
        attachments.append(att)
    if not attachments:
        return
    obj["attachment"] = attachments
    first_image = next((att for att in attachments if att["type"] == "Image"), None)
    if first_image:
        obj["image"] = {"type": "Image", "url": first_image["url"]}   # Lemmy's thumbnail


POLL_FALLBACK_MARK = "<hr><p>Poll ("


def poll_fallback(thread: Thread) -> str:
    """The poll as text, for servers that don't show polls (Lemmy): appended to the content.
    Fedibbs servers recognise it by POLL_FALLBACK_MARK and strip it."""
    poll = thread.poll
    how = "choose one or more" if poll.multiple else "choose one"
    when = ""
    if poll.closes_at:
        when = f", {'closed' if poll.closed else 'closes'} {poll.closes_at.strftime('%Y-%m-%d %H:%M')} UTC"
    items = "".join(f"<li>{html.escape(o.name)}</li>" for o in poll.options)
    link = html.escape(thread.url or thread.ap_id)
    return (f'{POLL_FALLBACK_MARK}{how}{when}):</p><ul>{items}</ul>'
            f'<p><a href="{link}">Vote on {html.escape(urlsplit(link).netloc)}</a></p>')


def _add_poll(obj: dict, thread: Thread) -> None:
    """Mastodon's Question fields on our Page (Lemmy only accepts Page, and ignores these)."""
    poll = thread.poll
    obj["oneOf" if not poll.multiple else "anyOf"] = [
        {"type": "Note", "name": o.name, "replies": {"type": "Collection", "totalItems": o.votes}}
        for o in poll.options]
    obj["votersCount"] = poll.voters_count
    if poll.closes_at:
        obj["endTime"] = iso(poll.closes_at)
        if poll.closed:
            obj["closed"] = iso(poll.closes_at)
    obj["content"] = (obj["content"] or "") + poll_fallback(thread)


def _add_replies(obj: dict, thread: Thread) -> None:
    """The replies' addresses, written out as Mastodon does. Pleroma and Akkoma ignore `replies` when
    it's only a link, and then show the thread without any."""
    address = f"{thread.ap_id}/replies"
    db = object_session(thread)
    ids = _reply_ids(db, thread) if db is not None else []
    obj["replies"] = {"id": address, "type": "Collection", "totalItems": len(ids),
                      "first": {"type": "CollectionPage", "partOf": address, "items": ids}}


def thread_object(thread: Thread) -> dict:
    sf = thread.subforum
    obj = {
        "type": "Page",
        "id": thread.ap_id,
        "attributedTo": thread.author.ap_id,
        "to": [sf.ap_id, AS_PUBLIC],
        "cc": [],
        "audience": sf.ap_id,
        "name": thread.title,
        "content": thread.content_html,
        "mediaType": "text/html",
        "url": thread.url or thread.ap_id,
        "published": iso(thread.created_at),
        "sensitive": thread.is_nsfw,
        "commentsEnabled": not thread.locked,
        "stickied": thread.pinned,
    }
    if thread.ap_id == urls.thread(thread.id):   # not if it was split off: then it has a reply's address
        _add_replies(obj, thread)
    if thread.poll is not None:
        _add_poll(obj, thread)
    _add_mentions(obj, thread.content_html)
    _add_object_links(obj, thread)
    add_custom_emoji(obj)
    _add_attachment(obj, thread)
    if thread.source is not None and (thread.source_format or "markdown") == "markdown":
        obj["source"] = {"content": thread.source, "mediaType": "text/markdown"}
    if thread.updated_at:
        obj["updated"] = iso(thread.updated_at)
    return obj


def post_object(post: Post) -> dict:
    thread = post.thread
    sf = thread.subforum
    parent = post.parent
    in_reply_to = parent.ap_id if parent else thread.ap_id
    parent_author = parent.author if parent else thread.author
    cc = [sf.ap_id]
    if parent_author.ap_id != post.author.ap_id:
        cc.append(parent_author.ap_id)
    obj = {
        "type": "Note",
        "id": post.ap_id,
        "attributedTo": post.author.ap_id,
        "to": [AS_PUBLIC],
        "cc": cc,
        "audience": sf.ap_id,
        "inReplyTo": in_reply_to,
        "context": thread.ap_id,
        "content": post.content_html,
        "mediaType": "text/html",
        "url": post.url or post.ap_id,
        "published": iso(post.created_at),
        "distinguished": False,
    }
    _add_mentions(obj, post.content_html)
    if not parent_author.local and parent_author.ap_id in cc:   # so that Mastodon tells them of the answer
        mention = {"type": "Mention", "href": parent_author.ap_id, "name": f"@{parent_author.handle}"}
        obj["tag"] = [mention, *(t for t in obj.get("tag", []) if t["href"] != parent_author.ap_id)]
    _add_object_links(obj, post)
    add_custom_emoji(obj)
    _add_attachment(obj, post)
    if post.source is not None and (post.source_format or "markdown") == "markdown":
        obj["source"] = {"content": post.source, "mediaType": "text/markdown"}
    if post.updated_at:
        obj["updated"] = iso(post.updated_at)
    return obj


def tombstone(ap_id: str, former_type: str) -> dict:
    return with_context({"type": "Tombstone", "id": ap_id, "formerType": former_type})


def ordered_collection(ap_id: str, items: list, total: int | None = None) -> dict:
    return with_context({
        "type": "OrderedCollection",
        "id": ap_id,
        "totalItems": len(items) if total is None else total,
        "orderedItems": items,
    })


MAX_REPLIES_LISTED = 1000


def _reply_ids(db: Session, thread: Thread) -> list[str]:
    return list(db.scalars(
        select(Post.ap_id).where(Post.thread_id == thread.id, Post.deleted.is_(False))
        .order_by(Post.created_at, Post.id).limit(MAX_REPLIES_LISTED)
    ))


def replies_collection(db: Session, thread: Thread) -> dict:
    """Every visible reply in a local thread, oldest first, so other servers can backfill them."""
    return ordered_collection(f"{thread.ap_id}/replies", _reply_ids(db, thread))


def moderators_collection(db: Session, sf: Subforum) -> dict:
    mods = db.scalars(
        select(User).join(SubforumModerator, SubforumModerator.user_id == User.id)
        .where(SubforumModerator.subforum_id == sf.id)
    ).all()
    return ordered_collection(f"{sf.ap_id}/moderators", [u.ap_id for u in mods])


def followers_collection(db: Session, sf: Subforum) -> dict:
    count = db.scalar(
        select(func.count()).select_from(Subscription)
        .where(Subscription.subforum_id == sf.id, Subscription.accepted.is_(True))
    )
    return with_context({"type": "Collection", "id": f"{sf.ap_id}/followers", "totalItems": count})


def featured_collection(db: Session, sf: Subforum) -> dict:
    threads = db.scalars(
        select(Thread).where(Thread.subforum_id == sf.id, Thread.pinned.is_(True), Thread.deleted.is_(False))
    ).all()
    return ordered_collection(f"{sf.ap_id}/featured", [thread_object(t) for t in threads])


def subforum_outbox(db: Session, sf: Subforum, limit: int = 20) -> dict:
    """Recent threads as Announce(Create(Page)), the shape Lemmy uses for backfill."""
    threads = db.scalars(
        select(Thread).where(Thread.subforum_id == sf.id, Thread.deleted.is_(False))
        .order_by(Thread.created_at.desc()).limit(limit)
    ).all()
    items = []
    for t in threads:
        page = thread_object(t)
        items.append({
            "type": "Announce",
            "id": f"{t.ap_id}#announce",
            "actor": sf.ap_id,
            "to": [AS_PUBLIC],
            "cc": [f"{sf.ap_id}/followers"],
            "object": {
                "type": "Create",
                "id": f"{t.ap_id}#create",
                "actor": t.author.ap_id,
                "to": page["to"],
                "cc": page["cc"],
                "audience": sf.ap_id,
                "object": page,
            },
        })
    return ordered_collection(f"{sf.ap_id}/outbox", items)
