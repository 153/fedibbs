"""Database models.

Every federated object (users, subforums, threads, posts) can be either local
(created on this instance, `local=True`) or a cached copy of a remote object.
`ap_id` is the canonical ActivityPub id (a URL) in both cases.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone

from sqlalchemy import (
    Boolean,
    DateTime,
    ForeignKey,
    Integer,
    LargeBinary,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, backref, mapped_column, relationship

from .db import Base


def utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def placeholder_id() -> str:
    """Temporary ap_id for a local row before its integer id is known."""
    return f"urn:uuid:{uuid.uuid4()}"


class User(Base):
    __tablename__ = "users"
    __table_args__ = (UniqueConstraint("username", "domain"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    username: Mapped[str] = mapped_column(String(64), index=True)
    domain: Mapped[str] = mapped_column(String(255), index=True)
    local: Mapped[bool] = mapped_column(Boolean, default=False, index=True)
    ap_id: Mapped[str] = mapped_column(String(2048), unique=True, default=placeholder_id)
    url: Mapped[str | None] = mapped_column(String(2048))
    inbox: Mapped[str | None] = mapped_column(String(2048))
    shared_inbox: Mapped[str | None] = mapped_column(String(2048))
    display_name: Mapped[str | None] = mapped_column(String(255))
    bio: Mapped[str | None] = mapped_column(Text)  # rendered HTML
    bio_source: Mapped[str | None] = mapped_column(Text)  # local users: its Markdown; None if saved before 0031
    # Local users: "/avatars/<id>.png" (served from the avatars table). Remote users: their icon URL.
    avatar_url: Mapped[str | None] = mapped_column(String(2048))
    post_format: Mapped[str | None] = mapped_column(String(16))  # last format used: markdown/bbcode
    time_format: Mapped[str | None] = mapped_column(String(16))  # "relative" (None) or "absolute"
    theme: Mapped[str | None] = mapped_column(String(16))  # a key from themes.THEMES; None: the site's default
    language: Mapped[str | None] = mapped_column(String(16))  # from i18n.languages(); None: their browser's
    accent: Mapped[str | None] = mapped_column(String(6))  # six hex digits; None: the theme's own accent
    # Confirmed 18+ and wants to see subforums marked NSFW (they're hidden behind a notice otherwise).
    show_nsfw: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")
    # Show every subforum in the reader's own theme, without its moderators' CSS.
    plain_subforums: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")
    # Keep loading a thread's replies as you scroll, instead of its page links. Off by default.
    scroll_threads: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")
    # Remote users on Lemmy and servers like it: private messages to them go as ChatMessage, one to one.
    chat_messages: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")
    # Shown under the user's posts on this server (not federated). Source kept for editing.
    signature_source: Mapped[str | None] = mapped_column(Text)
    signature_format: Mapped[str | None] = mapped_column(String(16))
    signature_html: Mapped[str | None] = mapped_column(Text)
    public_key_pem: Mapped[str | None] = mapped_column(Text)
    private_key_pem: Mapped[str | None] = mapped_column(Text)
    password_hash: Mapped[str | None] = mapped_column(String(255))
    # Stored in the login session; raising it (e.g. on a password change) logs out every other session.
    session_version: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    is_admin: Mapped[bool] = mapped_column(Boolean, default=False)
    # Suspended: can't log in or post, and their server's activities are ignored. Silenced: can log
    # in and read, but not post or send messages. Each either lasts until lifted (`*_until` None)
    # or ends by itself at `*_until`. Read them through is_suspended / is_silenced.
    suspended: Mapped[bool] = mapped_column("is_suspended", Boolean, default=False)
    suspended_until: Mapped[datetime | None] = mapped_column(DateTime)
    silenced: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")
    silenced_until: Mapped[datetime | None] = mapped_column(DateTime)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    # Local users: the network address they signed up from, and the one they last used (for IP bans).
    registration_ip: Mapped[str | None] = mapped_column(String(45))
    last_ip: Mapped[str | None] = mapped_column(String(45), index=True)
    # Local users who deleted their account. The row stays (its name and address can't be reused:
    # other servers remember them), emptied of everything personal.
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime)
    # Remote users: when their account was made on their own server (the actor's `published`).
    published_at: Mapped[datetime | None] = mapped_column(DateTime)
    fetched_at: Mapped[datetime | None] = mapped_column(DateTime)

    # The groups an admin put this (local) user in, in the admin's order.
    groups: Mapped[list["UserGroup"]] = relationship(
        secondary="user_group_members", lazy="selectin", viewonly=True, order_by="UserGroup.position")

    @property
    def is_suspended(self) -> bool:
        return self.suspended and (self.suspended_until is None or self.suspended_until > utcnow())

    @is_suspended.setter
    def is_suspended(self, value: bool) -> None:
        """Suspend until lifted (True) or lift (False). For a fixed time, use services.set_suspended."""
        self.suspended, self.suspended_until = bool(value), None

    @property
    def is_silenced(self) -> bool:
        return self.silenced and (self.silenced_until is None or self.silenced_until > utcnow())

    @property
    def joined_at(self) -> datetime | None:
        """Registration date: ours for local users, the home server's (if it says) for remote ones."""
        return self.created_at if self.local else self.published_at

    @property
    def handle(self) -> str:
        return f"{self.username}@{self.domain}"

    @property
    def name(self) -> str:
        return self.display_name or self.username

    @property
    def delivery_inbox(self) -> str | None:
        return self.shared_inbox or self.inbox



class IPBan(Base):
    """A network address, or a range of them, that can't sign up, log in or post (reading still works)."""

    __tablename__ = "ip_bans"

    id: Mapped[int] = mapped_column(primary_key=True)
    network: Mapped[str] = mapped_column(String(64), unique=True)   # "203.0.113.7/32", "2001:db8::/48"
    reason: Mapped[str | None] = mapped_column(String(255))
    created_by_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime)

    created_by: Mapped["User | None"] = relationship()

    @property
    def active(self) -> bool:
        return self.expires_at is None or self.expires_at > utcnow()


class PasswordReset(Base):
    """A one-time link that lets a local user choose a new password. Only a hash of the
    link's token is stored, so the database alone can't be used to reset anyone's password."""

    __tablename__ = "password_resets"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    token_hash: Mapped[str] = mapped_column(String(64), unique=True)  # sha256 hex
    # The admin who made it; None when made from the command line.
    created_by_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    expires_at: Mapped[datetime] = mapped_column(DateTime)
    used_at: Mapped[datetime | None] = mapped_column(DateTime)

    user: Mapped[User] = relationship(foreign_keys=[user_id])
    created_by: Mapped[User | None] = relationship(foreign_keys=[created_by_id])


class Avatar(Base):
    """A local user's uploaded avatar, already resized and re-encoded as PNG."""

    __tablename__ = "avatars"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    data: Mapped[bytes] = mapped_column(LargeBinary)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class LinkPreview(Base):
    """What a linked page looks like: fetched once per URL and shared by every post that links it.

    `status`: pending (not fetched yet), ok, or failed (nothing worth showing). The image is a small
    re-encoded copy, served from this server so readers don't contact the linked site.
    """

    __tablename__ = "link_previews"

    id: Mapped[int] = mapped_column(primary_key=True)
    url: Mapped[str] = mapped_column(String(2048), unique=True)
    status: Mapped[str] = mapped_column(String(16), default="pending")
    title: Mapped[str | None] = mapped_column(String(300))
    description: Mapped[str | None] = mapped_column(String(500))
    site_name: Mapped[str | None] = mapped_column(String(100))
    image: Mapped[bytes | None] = mapped_column(LargeBinary)
    image_type: Mapped[str | None] = mapped_column(String(32))
    fetched_at: Mapped[datetime | None] = mapped_column(DateTime)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)

    @property
    def shown(self) -> bool:
        return self.status == "ok" and bool(self.title)


class Category(Base):
    """A heading on the front page that groups this server's subforums. Not federated."""

    __tablename__ = "categories"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(100))
    position: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class UserGroup(Base):
    """A set of local users an admin names ("Regulars", "Staff"): shown as a badge on their posts
    if `show_badge`, and usable in subforum rules (who can start threads, reply, or read)."""

    __tablename__ = "user_groups"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(40))
    colour: Mapped[str] = mapped_column(String(16), default="grey", server_default="grey")
    show_badge: Mapped[bool] = mapped_column(Boolean, default=True, server_default="1")
    position: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class UserGroupMember(Base):
    __tablename__ = "user_group_members"
    __table_args__ = (UniqueConstraint("group_id", "user_id"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    group_id: Mapped[int] = mapped_column(ForeignKey("user_groups.id", ondelete="CASCADE"))
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    added_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class SubforumGroupRule(Base):
    """Limits a subforum to some groups: `kind` "post" (who can start threads), "reply" (who can
    reply) or "read" (who can see it at all, for non-public subforums). No rows of a kind: no limit."""

    __tablename__ = "subforum_group_rules"
    __table_args__ = (UniqueConstraint("subforum_id", "group_id", "kind"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    subforum_id: Mapped[int] = mapped_column(ForeignKey("subforums.id", ondelete="CASCADE"), index=True)
    group_id: Mapped[int] = mapped_column(ForeignKey("user_groups.id", ondelete="CASCADE"))
    kind: Mapped[str] = mapped_column(String(8))


class SubforumTag(Base):
    """A label for a subforum's threads ("Question", "Review"), shown before their titles. Each
    belongs to one subforum; its moderators add them (and, if it lets them, so do people posting).
    Each thread has at most one. Only this server sees them."""

    __tablename__ = "subforum_tags"

    id: Mapped[int] = mapped_column(primary_key=True)
    subforum_id: Mapped[int] = mapped_column(ForeignKey("subforums.id", ondelete="CASCADE"), index=True)
    name: Mapped[str] = mapped_column(String(32))
    colour: Mapped[str] = mapped_column(String(16), default="grey", server_default="grey")
    position: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    # Only moderators can put it on a thread, or take it off ("Announcement", "Solved").
    mod_only: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")


class Subforum(Base):
    __tablename__ = "subforums"
    __table_args__ = (UniqueConstraint("name", "domain"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(64), index=True)
    domain: Mapped[str] = mapped_column(String(255), index=True)
    local: Mapped[bool] = mapped_column(Boolean, default=False, index=True)
    ap_id: Mapped[str] = mapped_column(String(2048), unique=True, default=placeholder_id)
    url: Mapped[str | None] = mapped_column(String(2048))
    title: Mapped[str] = mapped_column(String(255), default="")
    description: Mapped[str | None] = mapped_column(Text)
    inbox: Mapped[str | None] = mapped_column(String(2048))
    shared_inbox: Mapped[str | None] = mapped_column(String(2048))
    followers_url: Mapped[str | None] = mapped_column(String(2048))
    outbox_url: Mapped[str | None] = mapped_column(String(2048))
    public_key_pem: Mapped[str | None] = mapped_column(Text)
    private_key_pem: Mapped[str | None] = mapped_column(Text)
    posting_restricted_to_mods: Mapped[bool] = mapped_column(Boolean, default=False)
    # Slow mode: each person (moderators aside) can post here once per this many seconds. 0: off.
    slow_mode_seconds: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    # Adult content (federated as the Group's `sensitive`).
    nsfw: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")
    # Deleted by an admin (local subforums): hidden with all its threads, closed to posting, and
    # gone for other servers. An admin can restore it. Its name stays taken.
    deleted: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")
    # Deleted permanently: its threads, replies, followers and moderators are gone and it can't be
    # restored. The row stays, so the name stays taken and other servers keep getting "gone".
    purged: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")
    creator_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    fetched_at: Mapped[datetime | None] = mapped_column(DateTime)
    # Where a local subforum sits on the front page: under a category (None = the uncategorized group
    # at the end), in `position` order.
    category_id: Mapped[int | None] = mapped_column(ForeignKey("categories.id", ondelete="SET NULL"), index=True)
    position: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    # A local subforum can sit inside another local one (shown in it, and not on the front page).
    # Only this server sees the nesting: to other servers every subforum is a community of its own.
    # Its `category_id` is kept for when it's taken out; `position` orders it among its siblings.
    parent_id: Mapped[int | None] = mapped_column(ForeignKey("subforums.id", ondelete="SET NULL"), index=True)
    # New threads here must have one of its tags (moderators aside).
    require_tag: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")
    # Anyone posting here can add a tag to its list by typing a new one (otherwise only moderators add them).
    open_tags: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")
    # A remote subforum an admin shows on the front page, in its "From other servers" table.
    on_front_page: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")
    # Who can read a local subforum: "public" (anyone, and it federates), or, kept on this server
    # (never federated): "local" (anyone here, guests included), "members" (logged-in members) or
    # "groups" (members of its "read" groups). Moderators and admins can always read it.
    visibility: Mapped[str] = mapped_column(String(16), default="public", server_default="public")
    # Its logo: "/subforum-logos/<id>.png" (from subforum_logos), or for remote ones their icon's URL.
    logo_url: Mapped[str | None] = mapped_column(String(2048))
    # Its moderators' own CSS, as typed (see subforum_css.py). Local subforums only.
    custom_css: Mapped[str | None] = mapped_column(Text)

    creator: Mapped[User | None] = relationship(foreign_keys=[creator_id])
    category: Mapped[Category | None] = relationship()
    parent: Mapped[Subforum | None] = relationship(remote_side="Subforum.id", foreign_keys=[parent_id])

    @property
    def handle(self) -> str:
        return f"{self.name}@{self.domain}"

    @property
    def delivery_inbox(self) -> str | None:
        return self.shared_inbox or self.inbox


class SubforumLogo(Base):
    """A local subforum's uploaded logo, already resized and re-encoded as PNG."""

    __tablename__ = "subforum_logos"

    id: Mapped[int] = mapped_column(primary_key=True)
    subforum_id: Mapped[int] = mapped_column(ForeignKey("subforums.id", ondelete="CASCADE"), index=True)
    data: Mapped[bytes] = mapped_column(LargeBinary)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)

    subforum: Mapped[Subforum] = relationship()


class SubforumModerator(Base):
    __tablename__ = "subforum_moderators"
    __table_args__ = (UniqueConstraint("subforum_id", "user_id"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    subforum_id: Mapped[int] = mapped_column(ForeignKey("subforums.id", ondelete="CASCADE"), index=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)

    user: Mapped[User] = relationship()


class Subscription(Base):
    """A user following a subforum.

    - remote user -> local subforum: the subforum Announces activity to them.
    - local user  -> remote subforum: we sent a Follow; `accepted` once Accept arrives.
    - local user  -> local subforum: plain subscription, no federation needed.
    """

    __tablename__ = "subscriptions"
    __table_args__ = (UniqueConstraint("subforum_id", "user_id"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    subforum_id: Mapped[int] = mapped_column(ForeignKey("subforums.id", ondelete="CASCADE"), index=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    accepted: Mapped[bool] = mapped_column(Boolean, default=False)
    follow_ap_id: Mapped[str | None] = mapped_column(String(2048))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)

    user: Mapped[User] = relationship()
    subforum: Mapped[Subforum] = relationship()


class Thread(Base):
    __tablename__ = "threads"

    id: Mapped[int] = mapped_column(primary_key=True)
    subforum_id: Mapped[int] = mapped_column(ForeignKey("subforums.id", ondelete="CASCADE"), index=True)
    author_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    local: Mapped[bool] = mapped_column(Boolean, default=False)
    ap_id: Mapped[str] = mapped_column(String(2048), unique=True, default=placeholder_id)
    url: Mapped[str | None] = mapped_column(String(2048))
    title: Mapped[str] = mapped_column(String(300))
    tag_id: Mapped[int | None] = mapped_column(ForeignKey("subforum_tags.id", ondelete="SET NULL"), index=True)
    content_html: Mapped[str] = mapped_column(Text, default="")
    source: Mapped[str | None] = mapped_column(Text)
    source_format: Mapped[str | None] = mapped_column(String(16))  # "markdown" (None) or "bbcode"
    # Remote content: FEP-e232 object links, as JSON {address linked in content: object id}.
    object_links: Mapped[str | None] = mapped_column(Text)
    locked: Mapped[bool] = mapped_column(Boolean, default=False)
    pinned: Mapped[bool] = mapped_column(Boolean, default=False)
    # Adult content (federated as `sensitive`). Always set on threads started in an NSFW subforum;
    # read it through `is_nsfw`, which also covers subforums marked NSFW later.
    nsfw: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")
    # An admin's decision, which the author (and, for remote threads, its server) can't undo:
    # "on" = marked NSFW by an admin, "off" = the mark removed by an admin, None = the author's call.
    nsfw_admin: Mapped[str | None] = mapped_column(String(8))
    deleted: Mapped[bool] = mapped_column(Boolean, default=False)
    # Waiting for a moderator's approval (word filter, new account): also `deleted` until approved,
    # so everything that hides deleted content hides it too. Not federated until approved.
    held: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")
    reply_count: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime | None] = mapped_column(DateTime)
    last_activity_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)
    # Remote threads: when we last pulled in comments made before we saw the thread.
    replies_fetched_at: Mapped[datetime | None] = mapped_column(DateTime)
    preview_id: Mapped[int | None] = mapped_column(ForeignKey("link_previews.id", ondelete="SET NULL"))
    # Crossposted: the first thread it was crossposted from, so each can link to the others.
    crosspost_of_id: Mapped[int | None] = mapped_column(ForeignKey("threads.id", ondelete="SET NULL"), index=True)

    subforum: Mapped[Subforum] = relationship()
    author: Mapped[User] = relationship()
    tag: Mapped[SubforumTag | None] = relationship(lazy="joined")
    preview: Mapped[LinkPreview | None] = relationship()
    attachments: Mapped[list["Attachment"]] = relationship(
        order_by="Attachment.position", cascade="all, delete-orphan", passive_deletes=True, lazy="selectin",
        primaryjoin="Attachment.thread_id == Thread.id")

    @property
    def is_nsfw(self) -> bool:
        return self.nsfw or self.subforum.nsfw


class Post(Base):
    """A reply inside a thread (the thread's opening post lives on Thread itself)."""

    __tablename__ = "posts"

    id: Mapped[int] = mapped_column(primary_key=True)
    thread_id: Mapped[int] = mapped_column(ForeignKey("threads.id", ondelete="CASCADE"), index=True)
    author_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    parent_id: Mapped[int | None] = mapped_column(ForeignKey("posts.id", ondelete="SET NULL"))
    local: Mapped[bool] = mapped_column(Boolean, default=False)
    ap_id: Mapped[str] = mapped_column(String(2048), unique=True, default=placeholder_id)
    url: Mapped[str | None] = mapped_column(String(2048))
    content_html: Mapped[str] = mapped_column(Text, default="")
    source: Mapped[str | None] = mapped_column(Text)
    source_format: Mapped[str | None] = mapped_column(String(16))  # "markdown" (None) or "bbcode"
    # Remote content: FEP-e232 object links, as JSON {address linked in content: object id}.
    object_links: Mapped[str | None] = mapped_column(Text)
    deleted: Mapped[bool] = mapped_column(Boolean, default=False)
    # Waiting for a moderator's approval (word filter, new account): also `deleted` until approved,
    # so everything that hides deleted content hides it too. Not federated until approved.
    held: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)
    updated_at: Mapped[datetime | None] = mapped_column(DateTime)
    preview_id: Mapped[int | None] = mapped_column(ForeignKey("link_previews.id", ondelete="SET NULL"))

    thread: Mapped[Thread] = relationship()
    author: Mapped[User] = relationship()
    parent: Mapped["Post | None"] = relationship(remote_side=[id])
    preview: Mapped[LinkPreview | None] = relationship()
    attachments: Mapped[list["Attachment"]] = relationship(
        order_by="Attachment.position", cascade="all, delete-orphan", passive_deletes=True, lazy="selectin",
        primaryjoin="Attachment.post_id == Post.id")


class Moved(Base):
    """Where a thread or reply went when a moderator merged or split threads.

    A merged thread's opening post becomes a reply, and the first of the replies split off becomes a
    thread's opening post. The new row takes over the `ap_id`, so other servers' edits, deletes and
    replies still find it. The old row stays, emptied and marked deleted, so its number isn't used
    again and its address can lead to the new place."""

    __tablename__ = "moved"

    id: Mapped[int] = mapped_column(primary_key=True)
    from_thread_id: Mapped[int | None] = mapped_column(ForeignKey("threads.id", ondelete="CASCADE"), unique=True)
    from_post_id: Mapped[int | None] = mapped_column(ForeignKey("posts.id", ondelete="CASCADE"), unique=True)
    to_thread_id: Mapped[int | None] = mapped_column(ForeignKey("threads.id", ondelete="CASCADE"), index=True)
    to_post_id: Mapped[int | None] = mapped_column(ForeignKey("posts.id", ondelete="CASCADE"), index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)

    to_thread: Mapped[Thread | None] = relationship(foreign_keys=[to_thread_id])
    to_post: Mapped[Post | None] = relationship(foreign_keys=[to_post_id])


class Poll(Base):
    """A poll on a thread (the thread's title is the question).

    Local polls count their votes from PollVote rows. A remote poll's counts come from its home
    server (its `oneOf`/`anyOf` options' `replies.totalItems`); our own users' votes are kept too,
    so we know who voted, and are sent there as Mastodon-style votes.
    """

    __tablename__ = "polls"

    id: Mapped[int] = mapped_column(primary_key=True)
    thread_id: Mapped[int] = mapped_column(ForeignKey("threads.id", ondelete="CASCADE"), unique=True)
    multiple: Mapped[bool] = mapped_column(Boolean, default=False)
    closes_at: Mapped[datetime | None] = mapped_column(DateTime)
    voters_count: Mapped[int] = mapped_column(Integer, default=0)
    fetched_at: Mapped[datetime | None] = mapped_column(DateTime)   # remote polls: counts last refreshed
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)

    thread: Mapped[Thread] = relationship(backref=backref("poll", uselist=False, passive_deletes=True))
    options: Mapped[list["PollOption"]] = relationship(order_by="PollOption.position",
                                                       cascade="all, delete-orphan", passive_deletes=True)

    @property
    def closed(self) -> bool:
        return self.closes_at is not None and self.closes_at <= utcnow()


class PollOption(Base):
    __tablename__ = "poll_options"

    id: Mapped[int] = mapped_column(primary_key=True)
    poll_id: Mapped[int] = mapped_column(ForeignKey("polls.id", ondelete="CASCADE"), index=True)
    position: Mapped[int] = mapped_column(Integer, default=0)
    name: Mapped[str] = mapped_column(String(200))
    votes: Mapped[int] = mapped_column(Integer, default=0)


class PollVote(Base):
    __tablename__ = "poll_votes"
    __table_args__ = (UniqueConstraint("option_id", "user_id"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    poll_id: Mapped[int] = mapped_column(ForeignKey("polls.id", ondelete="CASCADE"), index=True)
    option_id: Mapped[int] = mapped_column(ForeignKey("poll_options.id", ondelete="CASCADE"), index=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    ap_id: Mapped[str | None] = mapped_column(String(2048))   # the vote's Note id, for federated votes
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class Attachment(Base):
    """A file attached to a thread or a reply: a local upload ("/uploads/<id>/<name>") or a remote URL."""

    __tablename__ = "attachments"

    id: Mapped[int] = mapped_column(primary_key=True)
    thread_id: Mapped[int | None] = mapped_column(ForeignKey("threads.id", ondelete="CASCADE"), index=True)
    post_id: Mapped[int | None] = mapped_column(ForeignKey("posts.id", ondelete="CASCADE"), index=True)
    position: Mapped[int] = mapped_column(Integer, default=0)
    url: Mapped[str] = mapped_column(String(2048))
    media_type: Mapped[str | None] = mapped_column(String(127))   # if known
    name: Mapped[str | None] = mapped_column(String(255))
    upload_id: Mapped[int | None] = mapped_column(ForeignKey("uploads.id", ondelete="SET NULL"))

    @property
    def is_image(self) -> bool:
        return (self.media_type or "").startswith("image/")


class ThreadRead(Base):
    """How far a local user has read a thread: everything active up to `read_at` counts as read."""

    __tablename__ = "thread_reads"
    __table_args__ = (UniqueConstraint("user_id", "thread_id"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    thread_id: Mapped[int] = mapped_column(ForeignKey("threads.id", ondelete="CASCADE"), index=True)
    read_at: Mapped[datetime] = mapped_column(DateTime)


class SubforumRead(Base):
    """A local user's "mark all read" in a subforum: its threads active up to `read_at` count as read."""

    __tablename__ = "subforum_reads"
    __table_args__ = (UniqueConstraint("user_id", "subforum_id"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    subforum_id: Mapped[int] = mapped_column(ForeignKey("subforums.id", ondelete="CASCADE"), index=True)
    read_at: Mapped[datetime] = mapped_column(DateTime)


class Revision(Base):
    """An earlier version of a thread's opening post (and title) or of a reply, saved when it was
    edited (here or on its home server). See fedibbs/revisions.py."""

    __tablename__ = "revisions"

    id: Mapped[int] = mapped_column(primary_key=True)
    thread_id: Mapped[int | None] = mapped_column(ForeignKey("threads.id", ondelete="CASCADE"), index=True)
    post_id: Mapped[int | None] = mapped_column(ForeignKey("posts.id", ondelete="CASCADE"), index=True)
    title: Mapped[str | None] = mapped_column(String(300))       # threads only
    content_html: Mapped[str] = mapped_column(Text, default="")
    source: Mapped[str | None] = mapped_column(Text)
    source_format: Mapped[str | None] = mapped_column(String(16))
    written_at: Mapped[datetime] = mapped_column(DateTime)       # when this version was posted or last edited
    replaced_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class ThreadSubscription(Base):
    """A local user who wants a notification for every new reply in a thread."""

    __tablename__ = "thread_subscriptions"
    __table_args__ = (UniqueConstraint("thread_id", "user_id"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    thread_id: Mapped[int] = mapped_column(ForeignKey("threads.id", ondelete="CASCADE"), index=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class Notification(Base):
    """Something a local user should see: they were quoted or @mentioned, or a thread
    they subscribed to got a reply. `post_id` is None when it's about the opening post."""

    __tablename__ = "notifications"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    kind: Mapped[str] = mapped_column(String(16))  # quote | mention | reply | approved | rejected
    actor_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    thread_id: Mapped[int] = mapped_column(ForeignKey("threads.id", ondelete="CASCADE"), index=True)
    post_id: Mapped[int | None] = mapped_column(ForeignKey("posts.id", ondelete="CASCADE"), index=True)
    read: Mapped[bool] = mapped_column(Boolean, default=False, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)

    actor: Mapped[User] = relationship(foreign_keys=[actor_id])
    thread: Mapped[Thread] = relationship()
    post: Mapped["Post | None"] = relationship()


class Upload(Base):
    """A file attached to a local thread or reply. Images are already cleaned (see uploads.py)."""

    __tablename__ = "uploads"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    filename: Mapped[str] = mapped_column(String(255))
    media_type: Mapped[str] = mapped_column(String(127))
    size: Mapped[int] = mapped_column(Integer)
    data: Mapped[bytes] = mapped_column(LargeBinary)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class Draft(Base):
    """Unsent text a user saved while writing. `key` says what it's for:
    "thread:<subforum id>", "reply:<thread id>" or "message:<recipient id>"."""

    __tablename__ = "drafts"
    __table_args__ = (UniqueConstraint("user_id", "key"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    key: Mapped[str] = mapped_column(String(64))
    title: Mapped[str | None] = mapped_column(String(300))
    body: Mapped[str] = mapped_column(Text, default="")
    format: Mapped[str | None] = mapped_column(String(16))
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class Conversation(Base):
    """Private messages between two or more people, local or remote."""

    __tablename__ = "conversations"

    id: Mapped[int] = mapped_column(primary_key=True)
    # The id other servers use for it (a reply's `context`/`conversation`), when one of them started it.
    ap_id: Mapped[str | None] = mapped_column(String(2048), unique=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    last_message_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)

    members: Mapped[list["ConversationMember"]] = relationship(
        back_populates="conversation", cascade="all, delete-orphan", passive_deletes=True, lazy="selectin")

    @property
    def users(self) -> list[User]:
        return [m.user for m in self.members]

    def others(self, user: User) -> list[User]:
        return [m.user for m in self.members if m.user_id != user.id]

    def member(self, user: User) -> "ConversationMember | None":
        return next((m for m in self.members if m.user_id == user.id), None)


class ConversationMember(Base):
    """One person in a conversation. Each keeps their own place: messages up to `last_read_id` are
    read, and those up to `cleared_id` were deleted from their view (the others keep them)."""

    __tablename__ = "conversation_members"
    __table_args__ = (UniqueConstraint("conversation_id", "user_id"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    conversation_id: Mapped[int] = mapped_column(ForeignKey("conversations.id", ondelete="CASCADE"), index=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    last_read_id: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    cleared_id: Mapped[int] = mapped_column(Integer, default=0, server_default="0")

    conversation: Mapped[Conversation] = relationship(back_populates="members")
    user: Mapped[User] = relationship(lazy="joined")


class Message(Base):
    """A private message in a conversation."""

    __tablename__ = "messages"

    id: Mapped[int] = mapped_column(primary_key=True)
    conversation_id: Mapped[int] = mapped_column(ForeignKey("conversations.id", ondelete="CASCADE"), index=True)
    sender_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    # Remote messages: their id. Local ones: urls.message(id), set once the id is known.
    ap_id: Mapped[str | None] = mapped_column(String(2048), unique=True, index=True)
    content_html: Mapped[str] = mapped_column(Text, default="")
    source: Mapped[str | None] = mapped_column(Text)
    source_format: Mapped[str | None] = mapped_column(String(16))
    deleted: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")   # by its sender
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)
    updated_at: Mapped[datetime | None] = mapped_column(DateTime)

    conversation: Mapped[Conversation] = relationship()
    sender: Mapped[User] = relationship(foreign_keys=[sender_id])


class SubforumBan(Base):
    __tablename__ = "subforum_bans"
    __table_args__ = (UniqueConstraint("subforum_id", "user_id"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    subforum_id: Mapped[int] = mapped_column(ForeignKey("subforums.id", ondelete="CASCADE"), index=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    reason: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime)   # None: until lifted

    @property
    def active(self) -> bool:
        return self.expires_at is None or self.expires_at > utcnow()

    user: Mapped[User] = relationship()


class Report(Base):
    """Someone telling moderators about a post or an account.

    - About a thread's opening post (`thread_id`) or a reply (`post_id`); `target_user_id` is its author.
      `subforum_id` is where it was posted: that subforum's moderators handle it if it's local.
    - About an account alone (only from other servers' Flags): `target_user_id` set, no content; admins handle it.
    `reporter_id` is None when another server reported anonymously (as Mastodon does).
    """

    __tablename__ = "reports"

    id: Mapped[int] = mapped_column(primary_key=True)
    reporter_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), index=True)
    thread_id: Mapped[int | None] = mapped_column(ForeignKey("threads.id", ondelete="CASCADE"), index=True)
    post_id: Mapped[int | None] = mapped_column(ForeignKey("posts.id", ondelete="CASCADE"), index=True)
    target_user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    subforum_id: Mapped[int | None] = mapped_column(ForeignKey("subforums.id", ondelete="CASCADE"), index=True)
    reason: Mapped[str] = mapped_column(Text, default="")
    status: Mapped[str] = mapped_column(String(16), default="open", index=True)  # open | resolved | dismissed
    # report: from a person or server · held: a post waiting for approval · filter: an edit matched a held word
    kind: Mapped[str] = mapped_column(String(16), default="report", server_default="report")
    # Incoming: the Flag's id. Outgoing (a local user reporting content in a remote subforum): the Flag we sent.
    ap_id: Mapped[str | None] = mapped_column(String(2048), unique=True)
    origin_domain: Mapped[str | None] = mapped_column(String(255))  # the server an incoming Flag came from
    sent_to: Mapped[str | None] = mapped_column(String(255))        # the server an outgoing Flag went to
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)
    handled_by_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    handled_at: Mapped[datetime | None] = mapped_column(DateTime)

    reporter: Mapped[User | None] = relationship(foreign_keys=[reporter_id])
    target_user: Mapped[User | None] = relationship(foreign_keys=[target_user_id])
    handled_by: Mapped[User | None] = relationship(foreign_keys=[handled_by_id])
    thread: Mapped["Thread | None"] = relationship(foreign_keys=[thread_id])
    post: Mapped["Post | None"] = relationship(foreign_keys=[post_id])
    subforum: Mapped["Subforum | None"] = relationship(foreign_keys=[subforum_id])

    @property
    def item(self):
        return self.post or self.thread


class Bookmark(Base):
    """A local user saving a thread's opening post (`post_id` None) or a reply to come back to."""

    __tablename__ = "bookmarks"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    thread_id: Mapped[int] = mapped_column(ForeignKey("threads.id", ondelete="CASCADE"), index=True)
    post_id: Mapped[int | None] = mapped_column(ForeignKey("posts.id", ondelete="CASCADE"), index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)

    thread: Mapped["Thread"] = relationship()
    post: Mapped["Post | None"] = relationship()

    @property
    def item(self):
        return self.post or self.thread


class UserIgnore(Base):
    """A local user ignoring someone: their threads drop out of lists and search, their replies are
    collapsed, they can't notify or message the user. Only the user who ignores sees any of this."""

    __tablename__ = "user_ignores"
    __table_args__ = (UniqueConstraint("user_id", "ignored_id"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    ignored_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)

    ignored: Mapped[User] = relationship(foreign_keys=[ignored_id])


class UserNote(Base):
    """A private note about a user (local or remote), written by and for this server's moderators and admins."""

    __tablename__ = "user_notes"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    author_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    body: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)

    author: Mapped[User | None] = relationship(foreign_keys=[author_id])


class InstanceBlock(Base):
    __tablename__ = "instance_blocks"

    id: Mapped[int] = mapped_column(primary_key=True)
    domain: Mapped[str] = mapped_column(String(255), unique=True)
    reason: Mapped[str | None] = mapped_column(Text)
    # block: no contact at all · hold: federate as usual, but new posts from there wait for approval
    severity: Mapped[str] = mapped_column(String(16), default="block", server_default="block")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class ModLogEntry(Base):
    __tablename__ = "modlog"

    id: Mapped[int] = mapped_column(primary_key=True)
    subforum_id: Mapped[int | None] = mapped_column(ForeignKey("subforums.id", ondelete="SET NULL"), index=True)
    moderator_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    action: Mapped[str] = mapped_column(String(64))
    target: Mapped[str] = mapped_column(String(2048))
    reason: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)

    moderator: Mapped[User | None] = relationship()
    subforum: Mapped[Subforum | None] = relationship()


class Delivery(Base):
    """Outgoing ActivityPub POST waiting to be delivered (with retries)."""

    __tablename__ = "deliveries"

    id: Mapped[int] = mapped_column(primary_key=True)
    inbox: Mapped[str] = mapped_column(String(2048))
    payload: Mapped[str] = mapped_column(Text)
    signer_kind: Mapped[str] = mapped_column(String(16))  # user | subforum | instance
    signer_id: Mapped[int | None] = mapped_column(Integer)
    status: Mapped[str] = mapped_column(String(16), default="pending", index=True)  # pending | done | failed
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    next_attempt_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)
    last_error: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class SeenActivity(Base):
    """Ids of incoming activities already processed (deduplication)."""

    __tablename__ = "seen_activities"

    id: Mapped[int] = mapped_column(primary_key=True)
    ap_id: Mapped[str] = mapped_column(String(2048), unique=True)
    received_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class KeyValue(Base):
    __tablename__ = "kv"

    key: Mapped[str] = mapped_column(String(128), primary_key=True)
    value: Mapped[str] = mapped_column(Text)


class Like(Base):
    """A user liking a thread's opening post (`thread_id`) or a reply (`post_id`); exactly one is set."""

    __tablename__ = "likes"
    __table_args__ = (UniqueConstraint("user_id", "thread_id"), UniqueConstraint("user_id", "post_id"))

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    thread_id: Mapped[int | None] = mapped_column(ForeignKey("threads.id", ondelete="CASCADE"), index=True)
    post_id: Mapped[int | None] = mapped_column(ForeignKey("posts.id", ondelete="CASCADE"), index=True)
    ap_id: Mapped[str] = mapped_column(String(2048), unique=True, default=placeholder_id)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)

    user: Mapped[User] = relationship()


class KnownInstance(Base):
    """Another server, for the discover page: found in what federates here, or added by an admin.
    Crawled now and then for what software it runs (NodeInfo) and which forums it hosts."""

    __tablename__ = "known_instances"

    id: Mapped[int] = mapped_column(primary_key=True)
    domain: Mapped[str] = mapped_column(String(255), unique=True)
    source: Mapped[str] = mapped_column(String(16), default="seen")   # seen · admin · peer
    # Learned from another fedibbs server's list: not crawled, listed or passed on until an admin
    # approves it (or it federates with us directly).
    pending: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0", index=True)
    learned_from: Mapped[str | None] = mapped_column(String(255))
    software: Mapped[str | None] = mapped_column(String(64))          # from NodeInfo, lowercased
    version: Mapped[str | None] = mapped_column(String(64))
    name: Mapped[str | None] = mapped_column(String(255))
    description: Mapped[str | None] = mapped_column(Text)            # plain text
    open_signups: Mapped[bool | None] = mapped_column(Boolean)
    users: Mapped[int | None] = mapped_column(Integer)
    featured: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")
    hidden: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")
    # new (never crawled) · ok · error
    status: Mapped[str] = mapped_column(String(16), default="new", server_default="new")
    last_error: Mapped[str | None] = mapped_column(Text)
    failures: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    crawled_at: Mapped[datetime | None] = mapped_column(DateTime)
    next_crawl_at: Mapped[datetime | None] = mapped_column(DateTime, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)

    communities: Mapped[list[DirectoryCommunity]] = relationship(
        back_populates="instance", cascade="all, delete-orphan", passive_deletes=True)


class DirectoryCommunity(Base):
    """A forum (Group) on a known server, as its server lists it. Not a Subforum: it becomes one
    (through the usual actor fetch) when someone here opens or follows it."""

    __tablename__ = "directory_communities"

    id: Mapped[int] = mapped_column(primary_key=True)
    instance_id: Mapped[int] = mapped_column(ForeignKey("known_instances.id", ondelete="CASCADE"), index=True)
    ap_id: Mapped[str] = mapped_column(String(2048), unique=True)
    name: Mapped[str] = mapped_column(String(64))
    title: Mapped[str] = mapped_column(String(255), default="")
    description: Mapped[str | None] = mapped_column(Text)            # plain text
    subscribers: Mapped[int | None] = mapped_column(Integer)
    posts: Mapped[int | None] = mapped_column(Integer)
    last_activity_at: Mapped[datetime | None] = mapped_column(DateTime)
    nsfw: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")
    featured: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")
    hidden: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")
    seen_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)

    instance: Mapped[KnownInstance] = relationship(back_populates="communities")

    @property
    def handle(self) -> str:
        return f"{self.name}@{self.instance.domain}"
