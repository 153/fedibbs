"""Build ActivityPub activities for local actions and queue their delivery.

Federation model (FEP-1b12 / Lemmy):
- A local user acting in a *remote* subforum sends the activity to that Group's inbox;
  the remote Group then Announces it to its followers.
- A local user acting in a *local* subforum: our Group Announces it directly to all
  remote followers.
"""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar

from sqlalchemy import select
from sqlalchemy.orm import Session

from .. import urls
from ..models import KnownInstance, Post, Subforum, Subscription, Thread, User
from . import AS_PUBLIC, CONTEXT, id_of
from .delivery import enqueue, worker
from .serialize import add_custom_emoji, iso, post_object, thread_object


def html_to_emoji_text(html: str) -> str:
    """Lemmy has no custom emoji: smilies go as their :name: text."""
    from ..smilies import as_custom_emoji
    return as_custom_emoji(html)[0] if "smilie" in (html or "") else html


def follower_inboxes(db: Session, sf: Subforum) -> list[str]:
    users = db.scalars(
        select(User).join(Subscription, Subscription.user_id == User.id)
        .where(Subscription.subforum_id == sf.id, Subscription.accepted.is_(True), User.local.is_(False))
    ).all()
    return [u.delivery_inbox for u in users if u.delivery_inbox]


def _activity(kind: str, actor: str, obj, sf: Subforum, **extra) -> dict:
    act = {
        "@context": CONTEXT,
        "type": kind,
        "id": urls.activity(kind),
        "actor": actor,
        "to": [AS_PUBLIC],
        "cc": [sf.ap_id],
        "audience": sf.ap_id,
        "object": obj,
    }
    act.update(extra)
    return act


def _kept_here(sf: Subforum) -> bool:
    """A local subforum that doesn't federate: nothing about it is sent anywhere."""
    from ..services import federates
    return sf.local and not federates(sf)


def announce(db: Session, sf: Subforum, inner: dict, extra_inboxes: list[str] = ()) -> None:
    """Group re-broadcasts `inner` to its followers (local subforums only)."""
    assert sf.local
    if _kept_here(sf):
        return
    inner = {k: v for k, v in inner.items() if k != "@context"}
    act = {
        "@context": CONTEXT,
        "type": "Announce",
        "id": urls.activity("announce"),
        "actor": sf.ap_id,
        "to": [AS_PUBLIC],
        "cc": [f"{sf.ap_id}/followers"],
        "object": inner,
    }
    followers = follower_inboxes(db, sf)
    enqueue(db, act, sf, [*followers, *extra_inboxes])
    if inner.get("type") in ("Create", "Delete"):
        thread = db.scalar(select(Thread).where(Thread.ap_id == id_of(inner.get("object"))))
        if thread is not None:
            _boost(db, sf, thread, inner["type"] == "Create", followers)
    worker.wake()


# ---- servers without groups (Mastodon, Misskey…) ----------------------------------------------
#
# They ignore a Group announcing somebody's activity, which is all that Lemmy and the like need. For
# them the Group also boosts each new thread, as Lemmy does, and people here send what they do
# themselves: their edits and deletions, and replies to the people they answer or mention.

GROUP_AWARE = {"fedibbs", "lemmy", "piefed", "mbin", "kbin", "nodebb"}
# These read a thread's replies only once, when it first reaches them, so later ones are sent to them.
# (Mastodon looks again when someone opens the thread, and refuses replies nobody there asked for.)
READS_REPLIES_ONCE = {"pleroma", "akkoma", "rebased"}


def _running(db: Session, inboxes: list[str], software: set[str]) -> list[str]:
    """Those of `inboxes` on servers known to run one of `software`."""
    from .fetch import host_of
    hosts = {host_of(i) for i in inboxes}
    known = set(db.scalars(select(KnownInstance.domain).where(KnownInstance.domain.in_(hosts),
                                                              KnownInstance.software.in_(software))))
    return [i for i in inboxes if host_of(i) in known]


def _without_groups(db: Session, inboxes: list[str]) -> list[str]:
    """Those of `inboxes` on servers not known to understand groups."""
    aware = set(_running(db, inboxes, GROUP_AWARE))
    return [i for i in inboxes if i not in aware]


def _boost(db: Session, sf: Subforum, thread: Thread, on: bool, followers: list[str]) -> None:
    boost = {
        "type": "Announce",
        "id": f"{urls.base()}/activities/boost/{sf.id}-{thread.id}",
        "actor": sf.ap_id,
        "published": iso(thread.created_at),
        "to": [AS_PUBLIC],
        "cc": [f"{sf.ap_id}/followers"],
        "object": thread.ap_id,
    }
    act = {"@context": CONTEXT, **boost} if on else {
        "@context": CONTEXT, "type": "Undo", "id": urls.activity("undo"), "actor": sf.ap_id,
        "to": [AS_PUBLIC], "cc": [f"{sf.ap_id}/followers"], "object": boost}
    enqueue(db, act, sf, _without_groups(db, followers))


_relaying: ContextVar[list | None] = ContextVar("relaying", default=None)


@contextmanager
def relaying(activity: dict):
    """While someone on another server moderates a local subforum: the Group announces the activity
    their server sent, once, rather than one we'd make up in their name (which nobody would accept)."""
    token = _relaying.set([activity])
    try:
        yield
    finally:
        _relaying.reset(token)


def publish(db: Session, sf: Subforum, activity: dict, actor: User, extra_inboxes: list[str] = ()) -> None:
    """Send an activity performed by a local user in subforum `sf`."""
    if _kept_here(sf):
        return
    received = _relaying.get()
    if received is not None:
        if received:
            announce(db, sf, received.pop(), extra_inboxes)
        return
    if sf.local:
        announce(db, sf, activity, extra_inboxes)
        kind, obj = activity["type"], activity["object"]
        own = isinstance(obj, dict) and obj.get("attributedTo") == actor.ap_id and kind in ("Create", "Update")
        if own or kind in ("Like", "Undo"):
            to = list(extra_inboxes)
            if kind == "Update":
                to += follower_inboxes(db, sf)
            elif kind == "Create" and obj.get("inReplyTo"):
                to += _running(db, follower_inboxes(db, sf), READS_REPLIES_ONCE)
            enqueue(db, activity, actor, _without_groups(db, to))
            worker.wake()
    else:
        enqueue(db, activity, actor, [sf.delivery_inbox or "", *extra_inboxes])
        worker.wake()


def _mention_inboxes(db: Session, html: str) -> list[str]:
    """Inboxes of remote users @mentioned in `html`."""
    from ..content import mentioned_urls
    hrefs = [h for h in mentioned_urls(html) if not urls.is_local(h)]
    if not hrefs:
        return []
    users = db.scalars(select(User).where(User.ap_id.in_(hrefs), User.local.is_(False))).all()
    return [u.delivery_inbox for u in users if u.delivery_inbox]


def _reply_extra_inboxes(db: Session, post: Post) -> list[str]:
    inboxes = _mention_inboxes(db, post.content_html)
    parent_author = post.parent.author if post.parent else post.thread.author
    if not parent_author.local and parent_author.delivery_inbox:
        inboxes.append(parent_author.delivery_inbox)
    return list(dict.fromkeys(inboxes))


# ---- content ------------------------------------------------------------------


def profile_updated(db: Session, user: User) -> None:
    """Tell servers that show this user's posts that their profile changed (name, bio,
    avatar, signature), so they refresh it now instead of at their next periodic fetch.

    Sent to remote subforums the user follows or has posted in, and to the remote
    followers of local subforums the user has posted in.
    """
    from sqlalchemy import union
    from .serialize import user_actor

    posted_in = union(
        select(Thread.subforum_id).where(Thread.author_id == user.id),
        select(Thread.subforum_id).join(Post, Post.thread_id == Thread.id).where(Post.author_id == user.id),
        select(Subscription.subforum_id).where(Subscription.user_id == user.id),
    ).subquery()
    subforums = db.scalars(select(Subforum).where(Subforum.id.in_(select(posted_in.c[0])))).all()
    inboxes: list[str] = []
    for sf in subforums:
        if sf.local:
            inboxes.extend(follower_inboxes(db, sf))
        elif sf.delivery_inbox:
            inboxes.append(sf.delivery_inbox)
    if not inboxes:
        return
    person = {k: v for k, v in user_actor(user).items() if k != "@context"}
    act = {
        "@context": CONTEXT,
        "type": "Update",
        "id": urls.activity("update"),
        "actor": user.ap_id,
        "to": [AS_PUBLIC],
        "object": person,
    }
    enqueue(db, act, user, inboxes)
    worker.wake()


def thread_created(db: Session, thread: Thread) -> None:
    page = thread_object(thread)
    act = _activity("Create", thread.author.ap_id, page, thread.subforum, to=page["to"], cc=page["cc"])
    publish(db, thread.subforum, act, thread.author, _mention_inboxes(db, thread.content_html))


def thread_updated(db: Session, thread: Thread, actor: User) -> None:
    page = thread_object(thread)
    act = _activity("Update", actor.ap_id, page, thread.subforum, to=page["to"], cc=page["cc"])
    publish(db, thread.subforum, act, actor, _mention_inboxes(db, thread.content_html))


def post_created(db: Session, post: Post) -> None:
    note = post_object(post)
    sf = post.thread.subforum
    act = _activity("Create", post.author.ap_id, note, sf, to=note["to"], cc=note["cc"])
    publish(db, sf, act, post.author, _reply_extra_inboxes(db, post))


def post_updated(db: Session, post: Post, actor: User) -> None:
    note = post_object(post)
    sf = post.thread.subforum
    act = _activity("Update", actor.ap_id, note, sf, to=note["to"], cc=note["cc"])
    publish(db, sf, act, actor, _reply_extra_inboxes(db, post))


def announce_object(db: Session, item: Thread | Post) -> None:
    """The Group announces a post from another server by itself (not the author's Create, which we
    don't keep): used when a moderator approves a held post. Receivers fetch it from its home
    server to check it."""
    sf = item.subforum if isinstance(item, Thread) else item.thread.subforum
    announce(db, sf, {"@context": CONTEXT, **(thread_object(item) if isinstance(item, Thread) else post_object(item))})


def deleted(db: Session, sf: Subforum, object_ap_id: str, actor: User, reason: str | None = None) -> None:
    extra = {"summary": reason} if reason is not None else {}
    act = _activity("Delete", actor.ap_id, object_ap_id, sf, **extra)
    publish(db, sf, act, actor)
    item = next(filter(None, (db.scalar(select(m).where(m.ap_id == object_ap_id)) for m in (Thread, Post))), None)
    if sf.local and not _kept_here(sf) and item is not None and item.deleted and item.author.local:
        # A moderator's deletion too: elsewhere only the author's counts. (A moved one isn't deleted.)
        to = follower_inboxes(db, sf) + (_reply_extra_inboxes(db, item) if isinstance(item, Post)
                                         else _mention_inboxes(db, item.content_html))
        enqueue(db, _activity("Delete", item.author.ap_id, object_ap_id, sf), item.author, _without_groups(db, to))
        worker.wake()


def restored(db: Session, sf: Subforum, object_ap_id: str, actor: User) -> None:
    """A moderator taking back a moderator's deletion."""
    inner = {k: v for k, v in _activity("Delete", actor.ap_id, object_ap_id, sf, summary="").items() if k != "@context"}
    publish(db, sf, _activity("Undo", actor.ap_id, inner, sf), actor)


def liked(db: Session, user: User, item: Thread | Post, like_id: str, on: bool) -> None:
    """A local user's Like (or Undo of it), sent like Lemmy's votes: to the subforum, which relays it."""
    sf = item.subforum if isinstance(item, Thread) else item.thread.subforum
    like = _activity("Like", user.ap_id, item.ap_id, sf, id=like_id)
    act = like if on else _activity("Undo", user.ap_id, {k: v for k, v in like.items() if k != "@context"}, sf)
    author = item.author
    extra = [author.delivery_inbox] if not author.local and author.delivery_inbox else []
    publish(db, sf, act, user, extra)


def poll_voted(db: Session, user: User, thread: Thread, votes: list[tuple[str, str]]) -> None:
    """A local user's vote on a remote poll, sent the way Mastodon does: a Note per chosen option,
    named after it, in reply to the poll, addressed only to the poll's author."""
    author = thread.author
    if not author.delivery_inbox:
        return
    for vote_id, name in votes:
        note = {"id": vote_id, "type": "Note", "attributedTo": user.ap_id, "name": name,
                "inReplyTo": thread.ap_id, "to": [author.ap_id]}
        act = {"@context": CONTEXT, "type": "Create", "id": f"{vote_id}/activity", "actor": user.ap_id,
               "to": [author.ap_id], "object": note}
        enqueue(db, act, user, [author.delivery_inbox])
    worker.wake()


# ---- deleted accounts --------------------------------------------------------------


def account_deleted(db: Session, user: User, remove_data: bool) -> None:
    """Tell every server we know that a local account is gone. `removeData` (Lemmy's) says whether
    its posts should go too; Mastodon removes them either way."""
    act = {"@context": CONTEXT, "type": "Delete", "id": urls.activity("delete"), "actor": user.ap_id,
           "object": user.ap_id, "to": [AS_PUBLIC], "removeData": remove_data}
    inboxes = set()
    for shared, own in db.execute(select(User.shared_inbox, User.inbox).where(User.local.is_(False))):
        if shared or own:
            inboxes.add(shared or own)
    for shared, own in db.execute(select(Subforum.shared_inbox, Subforum.inbox).where(Subforum.local.is_(False))):
        if shared or own:
            inboxes.add(shared or own)
    if inboxes:
        enqueue(db, act, user, sorted(inboxes))
        worker.wake()


# ---- private messages -----------------------------------------------------------


def _mention_html(u: User) -> str:
    from html import escape
    return (f'<span class="h-card"><a href="{escape(u.url or u.ap_id)}" class="u-url mention">'
            f'@<span>{escape(u.username)}</span></a></span>')


def message_sent(db: Session, msg) -> None:
    """Deliver a local user's private message to the conversation's members on other servers.

    Most servers (Mastodon and the like) get a direct Note: addressed and mentioned to everyone in the
    conversation and nobody else, in reply to the message before it. Lemmy and servers like it only
    take ChatMessage, from one person to one other."""
    from ..models import Message
    conv, sender = msg.conversation, msg.sender
    remote = [u for u in conv.others(sender) if not u.local and u.delivery_inbox]
    if not remote:
        return
    published = msg.created_at.replace(microsecond=0).isoformat() + "Z"
    source = None
    if msg.source is not None and msg.source_format is None:
        source = {"content": msg.source, "mediaType": "text/markdown"}

    for u in [u for u in remote if u.chat_messages]:
        chat = {"type": "ChatMessage", "id": msg.ap_id, "attributedTo": sender.ap_id, "to": [u.ap_id],
                "content": html_to_emoji_text(msg.content_html), "mediaType": "text/html", "published": published}
        if source:
            chat["source"] = source
        enqueue(db, {"@context": CONTEXT, "type": "Create", "id": f"{msg.ap_id}/create", "actor": sender.ap_id,
                     "to": [u.ap_id], "object": chat}, sender, [u.inbox or u.delivery_inbox])

    notes_to = [u for u in remote if not u.chat_messages]
    if notes_to:
        everyone = [u for u in conv.others(sender) if not u.chat_messages]
        mentions = " ".join(_mention_html(u) for u in everyone)
        previous = db.scalar(select(Message.ap_id).where(Message.conversation_id == conv.id, Message.id < msg.id)
                             .order_by(Message.id.desc()).limit(1))
        note = {
            "type": "Note", "id": msg.ap_id, "attributedTo": sender.ap_id,
            "to": [u.ap_id for u in everyone], "cc": [],
            "content": f"<p>{mentions}</p>{msg.content_html}" if mentions else msg.content_html,
            "mediaType": "text/html", "published": published, "sensitive": False,
            "context": conv.ap_id or urls.conversation(conv.id),
            "tag": [{"type": "Mention", "href": u.ap_id, "name": f"@{u.handle}"} for u in everyone],
        }
        add_custom_emoji(note)
        if previous:
            note["inReplyTo"] = previous
        if source:
            note["source"] = source
        inboxes = list(dict.fromkeys(u.delivery_inbox for u in notes_to))
        enqueue(db, {"@context": CONTEXT, "type": "Create", "id": f"{msg.ap_id}/create", "actor": sender.ap_id,
                     "to": note["to"], "cc": [], "object": note}, sender, inboxes)
    worker.wake()


# ---- moderation (local subforums) -------------------------------------------


def locked(db: Session, thread: Thread, actor: User, lock: bool) -> None:
    sf = thread.subforum
    act = _activity("Lock", actor.ap_id, thread.ap_id, sf)
    if not lock:
        act = _activity("Undo", actor.ap_id, {k: v for k, v in act.items() if k != "@context"}, sf)
    publish(db, sf, act, actor)


def pinned(db: Session, thread: Thread, actor: User, pin: bool) -> None:
    sf = thread.subforum
    act = _activity("Add" if pin else "Remove", actor.ap_id, thread.ap_id, sf, target=f"{sf.ap_id}/featured")
    publish(db, sf, act, actor)


def banned(db: Session, sf: Subforum, target: User, actor: User, ban: bool, reason: str | None,
           expires=None) -> None:
    block = _activity("Block", actor.ap_id, target.ap_id, sf, target=sf.ap_id, removeData=False)
    if reason:
        block["summary"] = reason
    if expires is not None:
        # Lemmy 0.18-0.19 read `expires`, Lemmy 1.0 reads `endTime`.
        block["expires"] = block["endTime"] = expires.strftime("%Y-%m-%dT%H:%M:%SZ")
    act = block if ban else _activity("Undo", actor.ap_id, {k: v for k, v in block.items() if k != "@context"}, sf)
    extra = [target.delivery_inbox] if (not target.local and target.delivery_inbox) else []
    publish(db, sf, act, actor, extra)


def moderator_changed(db: Session, sf: Subforum, target: User, actor: User, added: bool) -> None:
    act = _activity("Add" if added else "Remove", actor.ap_id, target.ap_id, sf, target=f"{sf.ap_id}/moderators")
    publish(db, sf, act, actor, [target.delivery_inbox] if not target.local and target.delivery_inbox else [])


# ---- reports -----------------------------------------------------------------------


def flagged(db: Session, reporter: User, item: Thread | Post, flag_id: str, reason: str) -> None:
    """A local user reporting content in a remote subforum: a Flag to that Group, as Lemmy sends it."""
    sf = item.subforum if isinstance(item, Thread) else item.thread.subforum
    act = {
        "@context": CONTEXT,
        "type": "Flag",
        "id": flag_id,
        "actor": reporter.ap_id,
        "to": [sf.ap_id],
        "object": item.ap_id,
        "summary": reason,
        "content": reason,
        "audience": sf.ap_id,
    }
    enqueue(db, act, reporter, [sf.inbox or sf.delivery_inbox or ""])
    worker.wake()


def report_to_moderators(db: Session, item: Thread | Post, reason: str, from_host: str | None = None) -> None:
    """A report about a post in a local subforum, for its moderators on other servers. It comes from
    this server rather than from whoever reported it. `from_host`: the server the report came from,
    which already has it."""
    from ..models import SubforumModerator
    from .fetch import host_of
    sf = item.subforum if isinstance(item, Thread) else item.thread.subforum
    if not sf.local or _kept_here(sf):
        return
    mods = db.scalars(select(User).join(SubforumModerator, SubforumModerator.user_id == User.id)
                      .where(SubforumModerator.subforum_id == sf.id, User.local.is_(False))).all()
    inboxes = [u.delivery_inbox for u in mods if u.delivery_inbox and host_of(u.ap_id) != from_host]
    if not inboxes:
        return
    enqueue(db, {"@context": CONTEXT, "type": "Flag", "id": urls.activity("flag"), "actor": urls.report_actor(),
                 "to": [sf.ap_id], "object": item.ap_id, "summary": reason, "content": reason, "audience": sf.ap_id},
            None, inboxes)
    worker.wake()


# ---- follows ----------------------------------------------------------------------


def follow(db: Session, user: User, sf: Subforum) -> str:
    act = {
        "@context": CONTEXT,
        "type": "Follow",
        "id": urls.activity("follow"),
        "actor": user.ap_id,
        "object": sf.ap_id,
        "to": [sf.ap_id],
    }
    enqueue(db, act, user, [sf.inbox or sf.delivery_inbox or ""])
    worker.wake()
    return act["id"]


def unfollow(db: Session, user: User, sf: Subforum, follow_id: str | None) -> None:
    act = {
        "@context": CONTEXT,
        "type": "Undo",
        "id": urls.activity("undo"),
        "actor": user.ap_id,
        "to": [sf.ap_id],
        "object": {"type": "Follow", "id": follow_id or urls.activity("follow"),
                   "actor": user.ap_id, "object": sf.ap_id},
    }
    enqueue(db, act, user, [sf.inbox or sf.delivery_inbox or ""])
    worker.wake()


def accept_follow(db: Session, sf: Subforum, follower: User, follow_activity: dict) -> None:
    act = {
        "@context": CONTEXT,
        "type": "Accept",
        "id": urls.activity("accept"),
        "actor": sf.ap_id,
        "to": [follower.ap_id],
        "object": {k: v for k, v in follow_activity.items() if k != "@context"},
    }
    enqueue(db, act, sf, [follower.inbox or follower.delivery_inbox or ""])
    worker.wake()


def reject_follow(db: Session, sf: Subforum, follower: User, follow_activity: dict) -> None:
    act = {
        "@context": CONTEXT,
        "type": "Reject",
        "id": urls.activity("reject"),
        "actor": sf.ap_id,
        "to": [follower.ap_id],
        "object": {k: v for k, v in follow_activity.items() if k != "@context"},
    }
    enqueue(db, act, sf, [follower.inbox or follower.delivery_inbox or ""])
    worker.wake()
