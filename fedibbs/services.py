"""Domain logic for local actions: permission checks, persistence, federation."""

from __future__ import annotations

from sqlalchemy import delete, func, select, update
from sqlalchemy.orm import Session

from . import urls
from .ap import outbound
from .config import settings
from .content import normalize_format, render, render_markdown
from .models import (
    InstanceBlock,
    ModLogEntry,
    Post,
    Subforum,
    SubforumBan,
    SubforumModerator,
    Subscription,
    Thread,
    User,
    utcnow,
)
from .security import generate_keypair, hash_password, valid_name

MAX_TITLE = 300
MAX_BODY = 50_000


class ServiceError(Exception):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.message = message
        self.status = status


# ---- permissions ----------------------------------------------------------------


def is_moderator(db: Session, user: User | None, sf: Subforum) -> bool:
    if user is None or user.is_suspended:
        return False
    if user.is_admin and user.local and sf.local:
        return True
    return db.scalar(
        select(SubforumModerator.id).where(
            SubforumModerator.subforum_id == sf.id, SubforumModerator.user_id == user.id
        )
    ) is not None


def is_banned(db: Session, user: User, sf: Subforum) -> bool:
    return db.scalar(
        select(SubforumBan.id).where(SubforumBan.subforum_id == sf.id, SubforumBan.user_id == user.id)
    ) is not None


def check_can_post_thread(db: Session, user: User, sf: Subforum) -> None:
    if user.is_suspended:
        raise ServiceError("Your account is suspended.", 403)
    if is_banned(db, user, sf):
        raise ServiceError("You are banned from this subforum.", 403)
    if sf.posting_restricted_to_mods and not is_moderator(db, user, sf):
        raise ServiceError("Only moderators can start threads here.", 403)


def check_can_reply(db: Session, user: User, thread: Thread) -> None:
    if user.is_suspended:
        raise ServiceError("Your account is suspended.", 403)
    if thread.deleted:
        raise ServiceError("This thread was deleted.", 404)
    if is_banned(db, user, thread.subforum):
        raise ServiceError("You are banned from this subforum.", 403)
    if thread.locked and not is_moderator(db, user, thread.subforum):
        raise ServiceError("This thread is locked.", 403)


def require_moderator(db: Session, user: User, sf: Subforum) -> None:
    if not is_moderator(db, user, sf):
        raise ServiceError("Moderator permission required.", 403)
    if not sf.local:
        raise ServiceError("Moderating remote subforums happens on their home instance.", 400)


def require_admin(user: User) -> None:
    if not (user.local and user.is_admin and not user.is_suspended):
        raise ServiceError("Admin permission required.", 403)


def modlog(db: Session, action: str, target: str, moderator: User | None,
           sf: Subforum | None = None, reason: str | None = None) -> None:
    db.add(ModLogEntry(action=action, target=target, moderator_id=moderator.id if moderator else None,
                       subforum_id=sf.id if sf else None, reason=reason or None))


def _clean_text(value: str, limit: int, what: str, required: bool = True) -> str:
    value = (value or "").strip()
    if required and not value:
        raise ServiceError(f"{what} cannot be empty.")
    if len(value) > limit:
        raise ServiceError(f"{what} is too long (max {limit} characters).")
    return value


# ---- accounts & subforums -------------------------------------------------------


def _name_taken(db: Session, name: str) -> bool:
    """Users and subforums share one WebFinger namespace on this instance."""
    return (
        db.scalar(select(User.id).where(User.local.is_(True), User.username == name)) is not None
        or db.scalar(select(Subforum.id).where(Subforum.local.is_(True), Subforum.name == name)) is not None
        or name in {"actor", "admin", "inbox", "static"}
    )


def register(db: Session, username: str, password: str, display_name: str = "") -> User:
    username = username.strip().lower()
    if not valid_name(username):
        raise ServiceError("Username must be 2-32 characters: a-z, 0-9 and _.")
    if len(password) < 8:
        raise ServiceError("Password must be at least 8 characters.")
    if _name_taken(db, username):
        raise ServiceError("That name is taken.")
    first = db.scalar(select(func.count()).select_from(User).where(User.local.is_(True))) == 0
    priv, pub = generate_keypair()
    user = User(
        username=username, domain=settings.domain, local=True, ap_id=urls.user(username),
        display_name=display_name.strip()[:255] or None, password_hash=hash_password(password),
        private_key_pem=priv, public_key_pem=pub, is_admin=first,
    )
    user.url = user.ap_id
    user.inbox = f"{user.ap_id}/inbox"
    user.shared_inbox = urls.shared_inbox()
    db.add(user)
    db.commit()
    return user


def create_subforum(db: Session, creator: User, name: str, title: str, description: str,
                    restricted: bool = False) -> Subforum:
    if creator.is_suspended:
        raise ServiceError("Your account is suspended.", 403)
    name = name.strip().lower()
    if not valid_name(name):
        raise ServiceError("Subforum name must be 2-32 characters: a-z, 0-9 and _.")
    if _name_taken(db, name):
        raise ServiceError("That name is taken.")
    title = _clean_text(title or name, 255, "Title")
    description = _clean_text(description, 5000, "Description", required=False)
    priv, pub = generate_keypair()
    sf = Subforum(
        name=name, domain=settings.domain, local=True, ap_id=urls.subforum(name), title=title,
        description=render_markdown(description) if description else "",
        private_key_pem=priv, public_key_pem=pub, creator_id=creator.id,
        posting_restricted_to_mods=restricted,
    )
    sf.url = sf.ap_id
    sf.inbox = f"{sf.ap_id}/inbox"
    sf.shared_inbox = urls.shared_inbox()
    sf.followers_url = f"{sf.ap_id}/followers"
    sf.outbox_url = f"{sf.ap_id}/outbox"
    db.add(sf)
    db.flush()
    db.add(SubforumModerator(subforum_id=sf.id, user_id=creator.id))
    db.add(Subscription(subforum_id=sf.id, user_id=creator.id, accepted=True))
    db.commit()
    return sf


def update_subforum(db: Session, actor: User, sf: Subforum, title: str, description: str,
                    restricted: bool) -> None:
    require_moderator(db, actor, sf)
    sf.title = _clean_text(title, 255, "Title")
    description = _clean_text(description, 5000, "Description", required=False)
    sf.description = render_markdown(description) if description else ""
    sf.posting_restricted_to_mods = restricted
    db.commit()
    # Followers learn about the change via an Update of the Group actor.
    from .ap.serialize import subforum_actor
    act = outbound._activity("Update", sf.ap_id, {k: v for k, v in subforum_actor(sf).items() if k != "@context"}, sf)
    outbound.announce(db, sf, act)
    db.commit()


# ---- threads & posts --------------------------------------------------------------


def create_thread(db: Session, author: User, sf: Subforum, title: str, body: str,
                  fmt: str = "markdown") -> Thread:
    check_can_post_thread(db, author, sf)
    title = _clean_text(title, MAX_TITLE, "Title")
    body = _clean_text(body, MAX_BODY, "Body", required=False)
    fmt = normalize_format(fmt)
    now = utcnow()
    thread = Thread(
        subforum_id=sf.id, author_id=author.id, local=True, title=title,
        source=body, source_format=fmt, content_html=render(body, fmt),
        created_at=now, last_activity_at=now,
    )
    author.post_format = fmt
    db.add(thread)
    db.flush()
    thread.ap_id = thread.url = urls.thread(thread.id)
    db.commit()
    outbound.thread_created(db, thread)
    db.commit()
    return thread


def create_reply(db: Session, author: User, thread: Thread, body: str, parent: Post | None = None,
                 fmt: str = "markdown") -> Post:
    check_can_reply(db, author, thread)
    body = _clean_text(body, MAX_BODY, "Reply")
    if parent is not None and parent.thread_id != thread.id:
        raise ServiceError("Parent post is in a different thread.")
    fmt = normalize_format(fmt)
    post = Post(
        thread_id=thread.id, author_id=author.id, parent_id=parent.id if parent else None,
        local=True, source=body, source_format=fmt, content_html=render(body, fmt),
    )
    author.post_format = fmt
    db.add(post)
    db.flush()
    post.ap_id = post.url = urls.post(post.id)
    thread.reply_count += 1
    thread.last_activity_at = post.created_at
    db.commit()
    outbound.post_created(db, post)
    db.commit()
    return post


def edit_thread(db: Session, actor: User, thread: Thread, title: str, body: str,
                fmt: str = "markdown") -> None:
    if thread.author_id != actor.id or not thread.local:
        raise ServiceError("You can only edit your own threads.", 403)
    if thread.deleted:
        raise ServiceError("Thread was deleted.", 404)
    thread.title = _clean_text(title, MAX_TITLE, "Title")
    body = _clean_text(body, MAX_BODY, "Body", required=False)
    thread.source = body
    thread.source_format = normalize_format(fmt)
    thread.content_html = render(body, thread.source_format)
    thread.updated_at = utcnow()
    db.commit()
    outbound.thread_updated(db, thread, actor)
    db.commit()


def edit_post(db: Session, actor: User, post: Post, body: str, fmt: str = "markdown") -> None:
    if post.author_id != actor.id or not post.local:
        raise ServiceError("You can only edit your own posts.", 403)
    if post.deleted:
        raise ServiceError("Post was deleted.", 404)
    body = _clean_text(body, MAX_BODY, "Reply")
    post.source = body
    post.source_format = normalize_format(fmt)
    post.content_html = render(body, post.source_format)
    post.updated_at = utcnow()
    db.commit()
    outbound.post_updated(db, post, actor)
    db.commit()


def delete_thread(db: Session, actor: User, thread: Thread, reason: str = "") -> None:
    sf = thread.subforum
    own = thread.author_id == actor.id
    if not own:
        require_moderator(db, actor, sf)
    if thread.deleted:
        return
    thread.deleted = True
    if not own:
        modlog(db, "delete_thread", thread.ap_id, actor, sf, reason)
    db.commit()
    outbound.deleted(db, sf, thread.ap_id, actor, reason or None)
    db.commit()


def delete_post(db: Session, actor: User, post: Post, reason: str = "") -> None:
    sf = post.thread.subforum
    own = post.author_id == actor.id
    if not own:
        require_moderator(db, actor, sf)
    if post.deleted:
        return
    post.deleted = True
    if not own:
        modlog(db, "delete_post", post.ap_id, actor, sf, reason)
    db.commit()
    outbound.deleted(db, sf, post.ap_id, actor, reason or None)
    db.commit()


# ---- moderation ---------------------------------------------------------------------


def set_locked(db: Session, actor: User, thread: Thread, lock: bool) -> None:
    require_moderator(db, actor, thread.subforum)
    if thread.locked == lock:
        return
    thread.locked = lock
    modlog(db, "lock" if lock else "unlock", thread.ap_id, actor, thread.subforum)
    db.commit()
    outbound.locked(db, thread, actor, lock)
    db.commit()


def set_pinned(db: Session, actor: User, thread: Thread, pin: bool) -> None:
    require_moderator(db, actor, thread.subforum)
    if thread.pinned == pin:
        return
    thread.pinned = pin
    modlog(db, "pin" if pin else "unpin", thread.ap_id, actor, thread.subforum)
    db.commit()
    outbound.pinned(db, thread, actor, pin)
    db.commit()


def ban_user(db: Session, actor: User, sf: Subforum, target: User, reason: str = "",
             remove_content: bool = False) -> None:
    require_moderator(db, actor, sf)
    if target.id == actor.id:
        raise ServiceError("You cannot ban yourself.")
    if is_moderator(db, target, sf):
        raise ServiceError("Remove their moderator role first.")
    if is_banned(db, target, sf):
        return
    db.add(SubforumBan(subforum_id=sf.id, user_id=target.id, reason=reason or None))
    db.execute(delete(Subscription).where(Subscription.subforum_id == sf.id, Subscription.user_id == target.id))
    modlog(db, "ban", target.ap_id, actor, sf, reason)
    db.commit()
    outbound.banned(db, sf, target, actor, True, reason or None)
    db.commit()
    if remove_content:
        threads = db.scalars(select(Thread).where(Thread.subforum_id == sf.id, Thread.author_id == target.id,
                                                  Thread.deleted.is_(False))).all()
        posts = db.scalars(select(Post).join(Thread).where(Thread.subforum_id == sf.id, Post.author_id == target.id,
                                                           Post.deleted.is_(False))).all()
        for t in threads:
            delete_thread(db, actor, t, reason or "banned")
        for p in posts:
            delete_post(db, actor, p, reason or "banned")


def unban_user(db: Session, actor: User, sf: Subforum, target: User) -> None:
    require_moderator(db, actor, sf)
    ban = db.scalar(select(SubforumBan).where(SubforumBan.subforum_id == sf.id, SubforumBan.user_id == target.id))
    if ban is None:
        return
    db.delete(ban)
    modlog(db, "unban", target.ap_id, actor, sf)
    db.commit()
    outbound.banned(db, sf, target, actor, False, None)
    db.commit()


def add_moderator(db: Session, actor: User, sf: Subforum, target: User) -> None:
    require_moderator(db, actor, sf)
    if not target.local:
        raise ServiceError("Only local users can moderate local subforums (for now).")
    if db.scalar(select(SubforumModerator.id).where(
            SubforumModerator.subforum_id == sf.id, SubforumModerator.user_id == target.id)) is not None:
        return
    db.add(SubforumModerator(subforum_id=sf.id, user_id=target.id))
    db.execute(delete(SubforumBan).where(SubforumBan.subforum_id == sf.id, SubforumBan.user_id == target.id))
    modlog(db, "add_moderator", target.ap_id, actor, sf)
    db.commit()
    outbound.moderator_changed(db, sf, target, actor, True)
    db.commit()


def remove_moderator(db: Session, actor: User, sf: Subforum, target: User) -> None:
    require_moderator(db, actor, sf)
    row = db.scalar(select(SubforumModerator).where(
        SubforumModerator.subforum_id == sf.id, SubforumModerator.user_id == target.id))
    if row is None:
        return
    count = db.scalar(select(func.count()).select_from(SubforumModerator)
                      .where(SubforumModerator.subforum_id == sf.id))
    if count <= 1 and not actor.is_admin:
        raise ServiceError("A subforum needs at least one moderator.")
    db.delete(row)
    modlog(db, "remove_moderator", target.ap_id, actor, sf)
    db.commit()
    outbound.moderator_changed(db, sf, target, actor, False)
    db.commit()


# ---- subscriptions -----------------------------------------------------------------


def subscribe(db: Session, user: User, sf: Subforum) -> Subscription:
    if is_banned(db, user, sf):
        raise ServiceError("You are banned from this subforum.", 403)
    sub = db.scalar(select(Subscription).where(Subscription.subforum_id == sf.id, Subscription.user_id == user.id))
    if sub is None:
        sub = Subscription(subforum_id=sf.id, user_id=user.id, accepted=sf.local)
        db.add(sub)
    if not sf.local and not sub.accepted:
        sub.follow_ap_id = outbound.follow(db, user, sf)
    db.commit()
    return sub


def unsubscribe(db: Session, user: User, sf: Subforum) -> None:
    sub = db.scalar(select(Subscription).where(Subscription.subforum_id == sf.id, Subscription.user_id == user.id))
    if sub is None:
        return
    if not sf.local:
        outbound.unfollow(db, user, sf, sub.follow_ap_id)
    db.delete(sub)
    db.commit()


# ---- instance administration ----------------------------------------------------


def set_suspended(db: Session, admin: User, target: User, suspended: bool, reason: str = "") -> None:
    require_admin(admin)
    if target.id == admin.id:
        raise ServiceError("You cannot suspend yourself.")
    target.is_suspended = suspended
    modlog(db, "suspend" if suspended else "unsuspend", target.ap_id, admin, None, reason)
    db.commit()


def set_admin(db: Session, admin: User, target: User, is_admin: bool) -> None:
    require_admin(admin)
    if not target.local:
        raise ServiceError("Only local users can be admins.")
    if target.id == admin.id and not is_admin:
        raise ServiceError("You cannot remove your own admin role.")
    target.is_admin = is_admin
    modlog(db, "add_admin" if is_admin else "remove_admin", target.ap_id, admin)
    db.commit()


def block_domain(db: Session, admin: User, domain: str, reason: str = "") -> None:
    require_admin(admin)
    domain = domain.strip().lower().removeprefix("https://").removeprefix("http://").strip("/")
    if not domain or domain == settings.domain.lower():
        raise ServiceError("Invalid domain.")
    if db.scalar(select(InstanceBlock.id).where(InstanceBlock.domain == domain)) is None:
        db.add(InstanceBlock(domain=domain, reason=reason or None))
        modlog(db, "block_domain", domain, admin, None, reason)
    # Stop federating with it: drop follows and pending deliveries.
    remote_ids = select(User.id).where(User.local.is_(False), (User.domain == domain) | User.domain.like(f"%.{domain}"))
    db.execute(delete(Subscription).where(Subscription.user_id.in_(remote_ids)))
    from .models import Delivery
    db.execute(update(Delivery).where(Delivery.status == "pending",
                                      (Delivery.inbox.like(f"%://{domain}/%") | Delivery.inbox.like(f"%.{domain}/%")))
               .values(status="failed", last_error="domain blocked"))
    db.commit()


def unblock_domain(db: Session, admin: User, domain: str) -> None:
    require_admin(admin)
    db.execute(delete(InstanceBlock).where(InstanceBlock.domain == domain))
    modlog(db, "unblock_domain", domain, admin)
    db.commit()


# ---- avatars --------------------------------------------------------------------


def set_avatar(db: Session, user: User, png: bytes | None) -> None:
    """Replace (or with None, remove) a local user's avatar. `png` is already processed."""
    from .models import Avatar

    if not user.local:
        raise ServiceError("Only local users have uploaded avatars.", 403)
    for old in db.scalars(select(Avatar).where(Avatar.user_id == user.id)).all():
        db.delete(old)
    user.avatar_url = None
    if png is not None:
        avatar = Avatar(user_id=user.id, data=png)
        db.add(avatar)
        db.flush()
        # A new id per upload, so the URL can be cached forever.
        user.avatar_url = f"/avatars/{avatar.id}.png"
    db.commit()
