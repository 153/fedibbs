"""Domain logic for local actions: permission checks, persistence, federation."""

from __future__ import annotations

import hashlib
import logging
import re
import secrets
from datetime import timedelta

from sqlalchemy import and_, delete, func, or_, select, update
from sqlalchemy.orm import Session

from .i18n import N_, SOURCE, _, ngettext, using
from . import revisions as _revisions  # noqa: F401  (saves edit history)
from . import previews as _previews  # noqa: F401  (picks link previews for new and edited posts)
from . import search as _search  # noqa: F401  (keeps the search index up to date)
from . import filters, urls
from .ap import outbound
from .config import settings
from .content import html_to_markdown, normalize_format, render, render_markdown
from .models import (
    InstanceBlock,
    Like,
    PasswordReset,
    Report,
    Revision,
    UserNote,
    Bookmark,
    Category,
    Poll,
    PollOption,
    PollVote,
    UserIgnore,
    SubforumRead,
    ThreadRead,
    ModLogEntry,
    Post,
    Subforum,
    SubforumBan,
    SubforumModerator,
    SubforumTag,
    SubforumGroupRule,
    UserGroup,
    UserGroupMember,
    Subscription,
    Thread,
    User,
    utcnow,
)
from .security import generate_keypair, hash_password, valid_name, verify_password

MAX_TITLE = 300
MAX_BODY = 50_000


class ServiceError(Exception):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.message = message
        self.status = status


# ---- durations -------------------------------------------------------------------

# Lengths offered for bans, suspensions and silencing: form value -> (label, length or None = until lifted).
DURATIONS = {
    "": (N_("Until lifted"), None),
    "1d": (N_("1 day"), timedelta(days=1)),
    "3d": (N_("3 days"), timedelta(days=3)),
    "1w": (N_("1 week"), timedelta(weeks=1)),
    "2w": (N_("2 weeks"), timedelta(weeks=2)),
    "30d": (N_("30 days"), timedelta(days=30)),
    "90d": (N_("90 days"), timedelta(days=90)),
}


def until_from(duration: str | None):
    """The end time for a DURATIONS key, or None for "until lifted"."""
    if (duration or "") not in DURATIONS:
        raise ServiceError(_("Unknown duration."))
    length = DURATIONS[duration or ""][1]
    return utcnow() + length if length else None


def _until_text(until) -> str:
    return f"until {until:%Y-%m-%d %H:%M} UTC" if until else ""


def _with_until(reason: str, until) -> str:
    return " ".join(x for x in (reason.strip(), f"({_until_text(until)})" if until else "") if x)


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


def active_ban(db: Session, user: User, sf: Subforum) -> SubforumBan | None:
    ban = db.scalar(select(SubforumBan).where(SubforumBan.subforum_id == sf.id, SubforumBan.user_id == user.id))
    return ban if ban is not None and ban.active else None


def is_banned(db: Session, user: User, sf: Subforum) -> bool:
    return active_ban(db, user, sf) is not None


def _check_not_silenced(user: User) -> None:
    if user.is_silenced:
        until = user.silenced_until
        if until:
            raise ServiceError(_("Your account is silenced until %(time)s UTC: you can read, but not post.",
                                 time=until.strftime("%Y-%m-%d %H:%M")), 403)
        raise ServiceError(_("Your account is silenced: you can read, but not post."), 403)


def _check_can_see(db: Session, user: User, sf: Subforum) -> None:
    """Posting needs reading; and only this server's members post in subforums kept here."""
    if not user.local and not federates(sf):
        raise ServiceError(_("This subforum is only on its own server."), 403)
    if not can_read_subforum(db, user, sf):
        raise ServiceError(_("No such subforum."), 404)


def check_can_post_thread(db: Session, user: User, sf: Subforum) -> None:
    if sf.deleted:
        raise ServiceError(_("This subforum was deleted."), 410)
    _check_can_see(db, user, sf)
    if user.is_suspended:
        raise ServiceError(_("Your account is suspended."), 403)
    _check_not_silenced(user)
    if is_banned(db, user, sf):
        raise ServiceError(_("You are banned from this subforum."), 403)
    if sf.posting_restricted_to_mods and not is_moderator(db, user, sf):
        raise ServiceError(_("Only moderators can start threads here."), 403)
    _check_group_rule(db, user, sf, "post")


def check_can_reply(db: Session, user: User, thread: Thread) -> None:
    if user.is_suspended:
        raise ServiceError(_("Your account is suspended."), 403)
    _check_not_silenced(user)
    if thread.deleted:
        raise ServiceError(_("This thread was deleted."), 404)
    if thread.subforum.deleted:
        raise ServiceError(_("This subforum was deleted."), 410)
    _check_can_see(db, user, thread.subforum)
    if is_banned(db, user, thread.subforum):
        raise ServiceError(_("You are banned from this subforum."), 403)
    if thread.locked and not is_moderator(db, user, thread.subforum):
        raise ServiceError(_("This thread is locked."), 403)
    _check_group_rule(db, user, thread.subforum, "reply")


def require_moderator(db: Session, user: User, sf: Subforum, remote_ok: bool = False) -> None:
    """`remote_ok`: for what a moderator can also do in a subforum on another server, by sending it there."""
    if not is_moderator(db, user, sf):
        raise ServiceError(_("Moderator permission required."), 403)
    if not sf.local and not remote_ok:
        raise ServiceError(_("That can only be done on %(domain)s, the subforum's own server.", domain=sf.domain), 400)


def require_admin(user: User) -> None:
    if not (user.local and user.is_admin and not user.is_suspended):
        raise ServiceError(_("Admin permission required."), 403)


# What the moderation log calls each action (kept as "delete_thread"), for the translators.
MODLOG_ACTIONS = [
    N_("account deleted"), N_("add admin"), N_("remove admin"), N_("add moderator"), N_("approve"), N_("ban"),
    N_("block domain"), N_("hold domain"), N_("change css"), N_("change logo"), N_("delete post"),
    N_("delete subforum"), N_("delete thread"), N_("ip ban"), N_("ip unban"), N_("lock"), N_("unlock"),
    N_("mark nsfw"), N_("unmark nsfw"), N_("merge thread"), N_("move thread"), N_("pin"), N_("unpin"),
    N_("purge subforum"), N_("reject"), N_("remove moderator"), N_("restore subforum"), N_("restore post"),
    N_("restore thread"), N_("silence"), N_("unsilence"), N_("slow mode"), N_("split thread"), N_("suspend"),
    N_("unsuspend"), N_("unban"), N_("unblock domain"),
]


def modlog(db: Session, action: str, target: str, moderator: User | None,
           sf: Subforum | None = None, reason: str | None = None) -> None:
    db.add(ModLogEntry(action=action, target=target, moderator_id=moderator.id if moderator else None,
                       subforum_id=sf.id if sf else None, reason=reason or None))


def _clean_text(value: str, limit: int, what: str, required: bool = True) -> str:
    value = (value or "").strip()
    if required and not value:
        raise ServiceError(_("%(what)s cannot be empty.", what=what))
    if len(value) > limit:
        raise ServiceError(_("%(what)s is too long (max %(limit)s characters).", what=what, limit=limit))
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
        raise ServiceError(_("Username must be 2-32 characters: a-z, 0-9 and _."))
    check_new_password(password)
    if _name_taken(db, username):
        raise ServiceError(_("That name is taken."))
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
                    restricted: bool = False, nsfw: bool = False, parent: Subforum | None = None) -> Subforum:
    """`parent`: put it inside that subforum, which the creator must moderate."""
    if creator.is_silenced:
        raise ServiceError(_("Your account is silenced: you can read, but not post."), 403)
    if creator.is_suspended:
        raise ServiceError(_("Your account is suspended."), 403)
    name = name.strip().lower()
    if not valid_name(name):
        raise ServiceError(_("Subforum name must be 2-32 characters: a-z, 0-9 and _."))
    if _name_taken(db, name):
        raise ServiceError(_("That name is taken."))
    title = _clean_text(title or name, 255, _("Title"))
    description = _clean_text(description, 5000, _("Description"), required=False)
    if parent is not None:
        _check_parent(db, creator, parent, None)
    priv, pub = generate_keypair()
    sf = Subforum(
        name=name, domain=settings.domain, local=True, ap_id=urls.subforum(name), title=title,
        description=render_markdown(description) if description else "",
        private_key_pem=priv, public_key_pem=pub, creator_id=creator.id,
        posting_restricted_to_mods=restricted, nsfw=nsfw,
    )
    if parent is not None:
        sf.parent_id, sf.position = parent.id, _next_position(db, None, parent.id)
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
                    restricted: bool, nsfw: bool | None = None) -> None:
    require_moderator(db, actor, sf)
    sf.title = _clean_text(title, 255, _("Title"))
    description = _clean_text(description.replace("\r\n", "\n"), 5000, _("Description"), required=False)
    if description != html_to_markdown(sf.description or "").strip():   # what the form showed: unchanged
        sf.description = render_markdown(description) if description else ""
    sf.posting_restricted_to_mods = restricted
    if nsfw is not None:
        sf.nsfw = nsfw
    db.commit()
    _subforum_updated(db, sf)


def _subforum_updated(db: Session, sf: Subforum) -> None:
    """Followers learn about a change to the subforum itself via an Update of the Group actor."""
    from .ap.serialize import subforum_actor
    act = outbound._activity("Update", sf.ap_id, {k: v for k, v in subforum_actor(sf).items() if k != "@context"}, sf)
    outbound.announce(db, sf, act)
    db.commit()


def set_subforum_logo(db: Session, actor: User, sf: Subforum, png: bytes | None) -> None:
    """Replace (or with None, remove) a local subforum's logo. `png` is already processed."""
    from .models import SubforumLogo
    require_moderator(db, actor, sf)
    db.execute(delete(SubforumLogo).where(SubforumLogo.subforum_id == sf.id))
    sf.logo_url = None
    if png is not None:
        logo = SubforumLogo(subforum_id=sf.id, data=png)
        db.add(logo)
        db.flush()
        sf.logo_url = f"/subforum-logos/{logo.id}.png"
    modlog(db, "change_logo", sf.ap_id, actor, sf, None if png is not None else "Removed.")
    db.commit()
    _subforum_updated(db, sf)


def set_subforum_css(db: Session, actor: User, sf: Subforum, css: str) -> None:
    """Save the CSS a subforum's moderators give its pages (empty: none)."""
    from .subforum_css import CssError, compile_css
    require_moderator(db, actor, sf)
    if not settings.subforum_css and css.strip():
        raise ServiceError(_("Subforum CSS is turned off on this server."), 403)
    css = css.replace("\r\n", "\n").strip()
    try:
        compile_css(css)
    except CssError as e:
        raise ServiceError(_("Not saved: %(problem)s", problem=e)) from None
    if css == (sf.custom_css or ""):
        return
    sf.custom_css = css or None
    modlog(db, "change_css", sf.ap_id, actor, sf, None if css else "Removed.")
    db.commit()


def subforum_stylesheet(sf: Subforum | None, viewer: User | None) -> str | None:
    """The stylesheet for `sf`'s pages as `viewer` sees them, or None for the site's own look."""
    from .subforum_css import CssError, compile_css
    if sf is None or not sf.local or not sf.custom_css or not settings.subforum_css:
        return None
    if viewer is not None and viewer.plain_subforums:
        return None
    try:
        return compile_css(sf.custom_css)
    except CssError:      # the rules got stricter since it was saved
        return None


# ---- threads & posts --------------------------------------------------------------


# ---- attachments ----------------------------------------------------------------------


def _add_attachments(db: Session, owner: User, item: Thread | Post, files) -> None:
    """Store already-checked uploads (uploads.CleanFile) and attach them to `item`, after any it has."""
    from .models import Attachment, Upload
    files = list(files or ())
    if not files:
        return
    if len(item.attachments) + len(files) > settings.max_attachments:
        n = settings.max_attachments
        raise ServiceError(ngettext("A post can have up to %(num)s attachment.",
                                    "A post can have up to %(num)s attachments.", n))
    position = max((a.position for a in item.attachments), default=-1) + 1
    for file in files:
        upload = Upload(user_id=owner.id, filename=file.filename, media_type=file.media_type,
                        size=len(file.data), data=file.data)
        db.add(upload)
        db.flush()
        item.attachments.append(Attachment(position=position, url=f"/uploads/{upload.id}/{file.filename}",
                                           media_type=file.media_type, name=file.filename, upload_id=upload.id))
        position += 1


def _remove_attachments(db: Session, item: Thread | Post, ids) -> None:
    """Take attachments off `item` (by id); a local upload's file is deleted too."""
    from .models import Upload
    ids = {int(i) for i in ids or () if str(i).isdigit()}
    for att in [a for a in item.attachments if a.id in ids]:
        if att.upload_id is not None:
            db.execute(delete(Upload).where(Upload.id == att.upload_id))
        item.attachments.remove(att)


def _change_attachments(db: Session, actor: User, item: Thread | Post, files, remove_ids) -> None:
    _remove_attachments(db, item, remove_ids)
    _add_attachments(db, actor, item, files)


# ---- word filters, new-account limits, posting interval, held posts --------------------------


def _exempt(db: Session, user: User, sf: Subforum) -> bool:
    return (user.is_admin and user.local) or is_moderator(db, user, sf)


def _check_blocked(*texts: str | None) -> None:
    word = filters.first_match(settings.blocked_words, *texts)
    if word:
        raise ServiceError(_("Your post contains “%(word)s”, which isn't allowed here. Please change it.", word=word))


def _approved_post_count(db: Session, user: User) -> int:
    threads = db.scalar(select(func.count()).select_from(Thread).where(
        Thread.author_id == user.id, Thread.held.is_(False))) or 0
    posts = db.scalar(select(func.count()).select_from(Post).where(
        Post.author_id == user.id, Post.held.is_(False))) or 0
    return threads + posts


def _last_posted_at(db: Session, user: User):
    times = [db.scalar(select(func.max(Thread.created_at)).where(Thread.author_id == user.id)),
             db.scalar(select(func.max(Post.created_at)).where(Post.author_id == user.id))]
    return max((t for t in times if t is not None), default=None)


def _screen_new(db: Session, author: User, sf: Subforum, title: str | None, body: str) -> str | None:
    """Check a new thread or reply against the posting interval and the word filters.
    Raises ServiceError to refuse it; returns why it should be held for approval, or None."""
    if _exempt(db, author, sf):
        return None
    wait = settings.post_interval_seconds
    if wait:
        last = _last_posted_at(db, author)
        if last is not None:
            left = wait - int((utcnow() - last).total_seconds())
            if left > 0:
                raise ServiceError(ngettext("You're posting too quickly: wait %(num)s second and try again.",
                                            "You're posting too quickly: wait %(num)s seconds and try again.",
                                            left), 429)
    _check_blocked(title, body)
    word = filters.first_match(settings.held_words, title, body)
    if word:
        return f"Contains “{word}”."
    left = slow_mode_left(db, author, sf)
    if left:
        raise ServiceError(_("Slow mode is on here: one post every %(time)s per person. Wait %(wait)s "
                             "and try again.", time=_duration_text(sf.slow_mode_seconds), wait=_duration_text(left)), 429)
    why = _new_member_check(db, author, body)
    if why:
        return why
    limit = settings.new_account_held_posts
    if limit and author.local:
        done = _approved_post_count(db, author)
        if done < limit:
            return f"New account: their first {limit} post{'s are' if limit != 1 else ' is'} checked by a moderator."
    return None


_LINK_RE = re.compile(r"https?://|\bwww\.", re.I)
BURST_WINDOW = timedelta(minutes=10)


def _duration_text(seconds: int) -> str:
    if seconds < 60:
        return ngettext("%(num)s second", "%(num)s seconds", seconds)
    if seconds < 3600 and seconds % 60:
        clock = f"{seconds // 60}:{seconds % 60:02d}"
        return _("%(time)s minutes", time=clock)
    if seconds < 3600:
        return ngettext("%(num)s minute", "%(num)s minutes", seconds // 60)
    n = round(seconds / 3600, 1)
    return ngettext("%(time)s hour", "%(time)s hours", 1 if n == 1 else 2, time=format(n, "g"))


def _last_posted_in(db: Session, user: User, sf: Subforum):
    times = [db.scalar(select(func.max(Thread.created_at)).where(Thread.author_id == user.id,
                                                                  Thread.subforum_id == sf.id)),
             db.scalar(select(func.max(Post.created_at)).join(Thread, Post.thread_id == Thread.id)
                       .where(Post.author_id == user.id, Thread.subforum_id == sf.id))]
    return max((t for t in times if t is not None), default=None)


def slow_mode_left(db: Session, user: User, sf: Subforum) -> int:
    """Seconds `user` must still wait before posting in `sf` under slow mode (0 if they can post)."""
    wait = sf.slow_mode_seconds or 0
    if not wait or is_moderator(db, user, sf) or (user.local and user.is_admin):
        return 0
    last = _last_posted_in(db, user, sf)
    if last is None:
        return 0
    return max(0, wait - int((utcnow() - last).total_seconds()))


def is_new_member(db: Session, user: User) -> bool:
    return bool(user.local and settings.new_member_posts
                and _approved_post_count(db, user) < settings.new_member_posts)


def _new_member_check(db: Session, author: User, body: str) -> str | None:
    """Why a new member's post should wait for approval: too many links, or posting very quickly."""
    if not is_new_member(db, author):
        return None
    links = len(_LINK_RE.findall(body or ""))
    if settings.new_member_max_links and links > settings.new_member_max_links:
        return f"New member, {links} links in one post (more than {settings.new_member_max_links})."
    if settings.new_member_burst:
        since = utcnow() - BURST_WINDOW
        recent = (db.scalar(select(func.count()).select_from(Thread).where(Thread.author_id == author.id,
                                                                           Thread.created_at >= since)) or 0) + \
                 (db.scalar(select(func.count()).select_from(Post).where(Post.author_id == author.id,
                                                                         Post.created_at >= since)) or 0)
        if recent >= settings.new_member_burst:
            return f"New member posting quickly: {recent + 1} posts in 10 minutes."
    return None


def set_slow_mode(db: Session, actor: User, sf: Subforum, seconds: int) -> None:
    require_moderator(db, actor, sf)
    if seconds not in SLOW_MODE_CHOICES:
        raise ServiceError(_("Pick one of the slow mode settings."))
    if seconds == (sf.slow_mode_seconds or 0):
        return
    sf.slow_mode_seconds = seconds
    with using(SOURCE):
        modlog(db, "slow_mode", sf.ap_id, actor, sf,
               f"One post every {_duration_text(seconds)} per person." if seconds else "Turned off.")
    db.commit()


SLOW_MODE_CHOICES = {0: N_("Off"), 30: N_("30 seconds"), 60: N_("1 minute"), 120: N_("2 minutes"), 300: N_("5 minutes"),
                     900: N_("15 minutes"), 1800: N_("30 minutes"), 3600: N_("1 hour")}


def _screen_edit(db: Session, actor: User, sf: Subforum, title: str | None, body: str) -> str | None:
    """Edits: blocked words are refused; returns a held word the edit contains (reported, not held)."""
    if _exempt(db, actor, sf):
        return None
    _check_blocked(title, body)
    return filters.first_match(settings.held_words, title, body)


def screen_remote(db: Session, author: User, sf: Subforum, title: str | None, html: str) -> str | None:
    """Why new content from another server should be held for approval, or None. Held when its
    server's posts are held, or (in our own subforums) when it contains a blocked or held word."""
    from .ap.fetch import domain_policy
    from .content import html_to_text
    if domain_policy(db, author.domain or "") == "hold":
        return f"From {author.domain}, whose posts are held for approval."
    if sf.local:
        word = filters.first_match([*settings.blocked_words, *settings.held_words], title, html_to_text(html))
        if word:
            return f"Contains “{word}”."
        if slow_mode_left(db, author, sf):
            with using(SOURCE):
                return f"Slow mode: posted again within {_duration_text(sf.slow_mode_seconds)}."
    return None


def hold_remote(db: Session, item: Thread | Post, why: str) -> None:
    item.held = item.deleted = True
    _hold(db, item, why)


def recount_replies(db: Session, *where) -> None:
    """Set the reply counts of the threads matching `where`, after replies there were deleted or restored."""
    db.flush()
    visible = select(func.count(Post.id)).where(Post.thread_id == Thread.id, Post.deleted.is_(False)).scalar_subquery()
    db.execute(update(Thread).where(*where).values(reply_count=visible).execution_options(synchronize_session="fetch"))


def set_remote_deleted(db: Session, item: Thread | Post, deleted: bool) -> None:
    """Its home server deleted (or restored) a post. A held post stays held: deleting it takes it
    out of the approval queue, restoring it puts it back, and neither makes it visible."""
    if not item.held:
        item.deleted = deleted
        if isinstance(item, Post):
            recount_replies(db, Thread.id == item.thread_id)
        return
    held_reports = db.scalars(select(Report).where(_report_filter(item), Report.kind == "held")).all()
    for report in held_reports:
        if deleted:
            _close(report, None, "dismissed")
        elif report.status != "open":
            report.status, report.handled_by_id, report.handled_at = "open", None, None


def _report_for(item: Thread | Post, kind: str, reason: str) -> Report:
    thread = _thread_of(item)
    return Report(kind=kind, thread_id=thread.id, post_id=item.id if isinstance(item, Post) else None,
                  target_user_id=item.author_id, subforum_id=thread.subforum_id, reason=reason)


def _hold(db: Session, item: Thread | Post, why: str) -> None:
    db.add(_report_for(item, "held", why))


def _flag_edit(db: Session, item: Thread | Post, word: str) -> None:
    open_one = db.scalar(select(Report.id).where(_report_filter(item), Report.kind == "filter",
                                                 Report.status == "open"))
    if open_one is None:
        db.add(_report_for(item, "filter", f"Edited to include “{word}”."))


def approve_held(db: Session, actor: User, item: Thread | Post) -> None:
    """A moderator approves a held thread or reply: it appears as if posted now, and federates."""
    thread = _thread_of(item)
    if not (actor.is_admin and actor.local and not actor.is_suspended):
        require_moderator(db, actor, thread.subforum)
    if not item.held:
        raise ServiceError(_("That post isn't waiting for approval."))
    if db.scalar(select(Report.id).where(_report_filter(item), Report.kind == "held",
                                         Report.status == "open")) is None:
        raise ServiceError(_("That post was withdrawn by its author."))
    if isinstance(item, Post) and thread.deleted:
        raise ServiceError(_("Its thread was deleted (or is itself waiting for approval)."))
    now = utcnow()
    item.held = item.deleted = False
    if item.local:
        item.created_at = now
    thread.last_activity_at = max(thread.last_activity_at, item.created_at)
    if isinstance(item, Post):
        thread.reply_count += 1
    modlog(db, "approve", item.ap_id, actor, thread.subforum)
    _tell_author(db, item, actor, "approved")
    for report in db.scalars(select(Report).where(_report_filter(item), Report.kind == "held",
                                                  Report.status == "open")).all():
        _close(report, actor, "resolved")
    db.flush()
    notify_for(db, item, new=True)
    db.commit()
    if not item.local:
        if thread.subforum.local:
            outbound.announce_object(db, item)
    elif isinstance(item, Thread):
        outbound.thread_created(db, item)
    else:
        outbound.post_created(db, item)
    db.commit()


def _tell_author(db: Session, item: Thread | Post, moderator: User, kind: str) -> None:
    """Notify a local author that their held post was approved or rejected."""
    from .models import Notification
    if item.local and item.author_id != moderator.id:
        db.add(Notification(user_id=item.author_id, kind=kind, actor_id=moderator.id, thread_id=_thread_of(item).id,
                            post_id=item.id if isinstance(item, Post) else None))


def _reject_held(db: Session, actor: User, item: Thread | Post, reason: str, own: bool) -> None:
    """Delete a held post (its author withdrawing it, or a moderator rejecting it). It was never
    federated, so there's nothing to send. Admins can reject anywhere (held posts from another
    server can be in a remote subforum), moderators in their subforums."""
    if not own and not (actor.is_admin and actor.local and not actor.is_suspended):
        require_moderator(db, actor, _thread_of(item).subforum)
    item.held = False   # stays deleted
    if not own:
        modlog(db, "reject", item.ap_id, actor, _thread_of(item).subforum, reason)
        _tell_author(db, item, actor, "rejected")
    for report in db.scalars(select(Report).where(_report_filter(item), Report.status == "open")).all():
        _close(report, actor, "resolved" if not own else "dismissed")
    db.commit()


def create_thread(db: Session, author: User, sf: Subforum, title: str, body: str,
                  fmt: str = "markdown", attachments=(), poll: PollSpec | None = None,
                  nsfw: bool = False, tag: SubforumTag | None = None, crosspost_of: Thread | None = None) -> Thread:
    """`nsfw` marks the thread as adult content; threads in an NSFW subforum always are.
    `tag`: one of the subforum's tags (needed if the subforum requires one, moderators aside).
    `crosspost_of`: the thread it's a crosspost of; the two pages then link to each other."""
    check_can_post_thread(db, author, sf)
    if crosspost_of is not None:
        check_can_crosspost(db, author, crosspost_of)
    _check_tag_choice(db, author, sf, tag)
    title = _clean_text(title, MAX_TITLE, _("Title"))
    body = _clean_text(body, MAX_BODY, _("Body"), required=False)
    if poll is not None:
        poll.check()
    fmt = normalize_format(fmt)
    hold = _screen_new(db, author, sf, title, body)
    now = utcnow()
    thread = Thread(
        subforum_id=sf.id, author_id=author.id, local=True, title=title,
        source=body, source_format=fmt, content_html=render(body, fmt, mention_lookup(db)),
        created_at=now, last_activity_at=now, held=hold is not None, deleted=hold is not None,
        nsfw=nsfw or sf.nsfw,
        tag_id=tag.id if tag else None,
        crosspost_of_id=(crosspost_of.crosspost_of_id or crosspost_of.id) if crosspost_of else None,
    )
    author.post_format = fmt
    db.add(thread)
    _add_attachments(db, author, thread, attachments)
    if poll is not None:
        thread.poll = poll.build(now)
    db.flush()
    thread.ap_id = thread.url = urls.thread(thread.id)
    if hold is not None:
        _hold(db, thread, hold)
        db.commit()
        return thread
    notify_for(db, thread, new=True)
    db.commit()
    outbound.thread_created(db, thread)
    db.commit()
    return thread


# ---- crossposting ------------------------------------------------------------------------------


def check_can_crosspost(db: Session, user: User, thread: Thread) -> None:
    _check_can_see(db, user, thread.subforum)
    if thread.deleted or thread.subforum.deleted:
        raise ServiceError(_("This thread was deleted."), 404)
    if not federates(thread.subforum):
        raise ServiceError(_("Threads in a subforum that isn't public can't be crossposted."), 403)


def crosspost_targets(db: Session, user: User, thread: Thread) -> list[Subforum]:
    """Where `user` could crosspost a thread: this server's subforums they can start threads in,
    then the remote ones they follow."""
    followed = select(Subscription.subforum_id).where(Subscription.user_id == user.id, Subscription.accepted.is_(True))
    out = []
    for sf in db.scalars(select(Subforum).where(
            Subforum.id != thread.subforum_id, Subforum.deleted.is_(False),
            or_(Subforum.local.is_(True), Subforum.id.in_(followed)))
            .order_by(Subforum.local.desc(), func.lower(Subforum.title), Subforum.name)):
        try:
            check_can_post_thread(db, user, sf)
        except ServiceError:
            continue
        out.append(sf)
    return out


def crosspost_text(user: User, thread: Thread, fmt: str) -> str:
    """What the new thread's text starts as: a link to the original, then its text, quoted if it's
    someone else's (who is then told about it, as with any quote)."""
    from .content import html_to_text, quote_for_reply
    link, sf = thread.url or thread.ap_id, thread.subforum
    bbcode = normalize_format(fmt) == "bbcode"
    title = re.sub(r"[\[\]]", "", thread.title) if bbcode else re.sub(r"([\\\[\]*_`<>])", r"\\\1", thread.title)
    where = sf.title or sf.name
    where = re.sub(r"[\[\]]", "", where) if bbcode else re.sub(r"([\\\[\]*_`<>])", r"\\\1", where)
    text = (f"Crossposted from [url={link}]{title}[/url] in {where}.\n\n" if bbcode
            else f"Crossposted from [{title}](<{link}>) in {where}.\n\n")
    if thread.source is not None and normalize_format(thread.source_format) == normalize_format(fmt):
        body = thread.source
    else:
        body = html_to_text(thread.content_html or "")
    if not body.strip():
        return text
    if thread.author_id == user.id:
        return text + body
    author = thread.author
    return text + quote_for_reply(author.username if author.local else author.handle, body, fmt)


def crossposts(db: Session, user: User | None, thread: Thread) -> list[Thread]:
    """The other threads this one was crossposted to or from, that `user` can read."""
    first = thread.crosspost_of_id or thread.id
    return db.scalars(select(Thread).where(
        or_(Thread.id == first, Thread.crosspost_of_id == first), Thread.id != thread.id,
        Thread.deleted.is_(False), in_live_subforum(), readable(db, user)).order_by(Thread.created_at).limit(20)).all()


def create_reply(db: Session, author: User, thread: Thread, body: str, parent: Post | None = None,
                 fmt: str = "markdown", attachments=()) -> Post:
    check_can_reply(db, author, thread)
    body = _clean_text(body, MAX_BODY, _("Reply"), required=not attachments)
    if parent is not None and parent.thread_id != thread.id:
        raise ServiceError(_("Parent post is in a different thread."))
    fmt = normalize_format(fmt)
    hold = _screen_new(db, author, thread.subforum, None, body)
    post = Post(
        thread_id=thread.id, author_id=author.id, parent_id=parent.id if parent else None,
        local=True, source=body, source_format=fmt, content_html=render(body, fmt, mention_lookup(db)),
        held=hold is not None, deleted=hold is not None,
    )
    author.post_format = fmt
    db.add(post)
    _add_attachments(db, author, post, attachments)
    db.flush()
    post.ap_id = post.url = urls.post(post.id)
    if hold is not None:
        _hold(db, post, hold)
        db.commit()
        return post
    thread.reply_count += 1
    thread.last_activity_at = post.created_at
    db.flush()
    notify_for(db, post, new=True)
    db.commit()
    outbound.post_created(db, post)
    db.commit()
    return post


def edit_thread(db: Session, actor: User, thread: Thread, title: str, body: str,
                fmt: str = "markdown", attachments=(), remove_attachments=()) -> None:
    if thread.author_id != actor.id or not thread.local:
        raise ServiceError(_("You can only edit your own threads."), 403)
    if thread.deleted and not thread.held:
        raise ServiceError(_("Thread was deleted."), 404)
    title = _clean_text(title, MAX_TITLE, _("Title"))
    body = _clean_text(body, MAX_BODY, _("Body"), required=False)
    flagged = _screen_edit(db, actor, thread.subforum, title, body)
    thread.title = title
    thread.source = body
    thread.source_format = normalize_format(fmt)
    thread.content_html = render(body, thread.source_format, mention_lookup(db))
    _change_attachments(db, actor, thread, attachments, remove_attachments)
    thread.updated_at = utcnow()
    if thread.held:
        db.commit()
        return
    if flagged:
        _flag_edit(db, thread, flagged)
    notify_for(db, thread, new=False)
    db.commit()
    outbound.thread_updated(db, thread, actor)
    db.commit()


def edit_post(db: Session, actor: User, post: Post, body: str, fmt: str = "markdown",
              attachments=(), remove_attachments=()) -> None:
    if post.author_id != actor.id or not post.local:
        raise ServiceError(_("You can only edit your own posts."), 403)
    if post.deleted and not post.held:
        raise ServiceError(_("Post was deleted."), 404)
    removing = {int(i) for i in remove_attachments or () if str(i).isdigit()}
    keeps_file = bool(attachments) or any(a.id not in removing for a in post.attachments)
    body = _clean_text(body, MAX_BODY, _("Reply"), required=not keeps_file)
    flagged = _screen_edit(db, actor, post.thread.subforum, None, body)
    post.source = body
    post.source_format = normalize_format(fmt)
    post.content_html = render(body, post.source_format, mention_lookup(db))
    _change_attachments(db, actor, post, attachments, remove_attachments)
    post.updated_at = utcnow()
    if post.held:
        db.commit()
        return
    if flagged:
        _flag_edit(db, post, flagged)
    notify_for(db, post, new=False)
    db.commit()
    outbound.post_updated(db, post, actor)
    db.commit()


def delete_thread(db: Session, actor: User, thread: Thread, reason: str = "") -> None:
    sf = thread.subforum
    own = thread.author_id == actor.id
    if thread.held:
        _reject_held(db, actor, thread, reason, own)
        return
    if not own:
        require_moderator(db, actor, sf, remote_ok=True)
    if thread.deleted:
        return
    thread.deleted = True
    if not own:
        modlog(db, "delete_thread", thread.ap_id, actor, sf, reason)
        close_reports_about(db, thread, actor)
    db.commit()
    # Lemmy takes a Delete with a `summary`, even an empty one, as a moderator's; without, as the author's.
    outbound.deleted(db, sf, thread.ap_id, actor, (reason or None) if own else reason)
    db.commit()


def delete_post(db: Session, actor: User, post: Post, reason: str = "") -> None:
    sf = post.thread.subforum
    own = post.author_id == actor.id
    if post.held:
        _reject_held(db, actor, post, reason, own)
        return
    if not own:
        require_moderator(db, actor, sf, remote_ok=True)
    if post.deleted:
        return
    post.deleted = True
    recount_replies(db, Thread.id == post.thread_id)
    if not own:
        modlog(db, "delete_post", post.ap_id, actor, sf, reason)
        close_reports_about(db, post, actor)
    db.commit()
    outbound.deleted(db, sf, post.ap_id, actor, (reason or None) if own else reason)
    db.commit()


def restore_removed(db: Session, actor: User, item: Thread | Post) -> None:
    """A moderator (on another server: there's no button for it here) takes back a moderator's
    deletion. What its author deleted, and what was merged or split off, stays deleted."""
    sf = _thread_of(item).subforum
    require_moderator(db, actor, sf)
    kind = "thread" if isinstance(item, Thread) else "post"
    removed = db.scalar(select(ModLogEntry.id).where(ModLogEntry.target == item.ap_id, ModLogEntry.subforum_id == sf.id,
                                                     ModLogEntry.action == f"delete_{kind}").limit(1))
    if not item.deleted or item.held or removed is None:
        return
    item.deleted = False
    if isinstance(item, Post):
        recount_replies(db, Thread.id == item.thread_id)
    modlog(db, f"restore_{kind}", item.ap_id, actor, sf)
    db.commit()
    outbound.restored(db, sf, item.ap_id, actor)
    db.commit()


# ---- read tracking ---------------------------------------------------------------------------
# A thread is unread for a local user when it has had activity since they last read it (ThreadRead)
# and since they last marked its subforum read (SubforumRead). Anything older than READ_HORIZON
# counts as read, so new accounts don't start with years of "unread" threads.

READ_HORIZON = timedelta(days=30)


def in_live_subforum():
    """A condition leaving out threads in deleted subforums."""
    return Thread.subforum_id.not_in(select(Subforum.id).where(Subforum.deleted.is_(True)))


def not_nsfw():
    """A condition leaving out NSFW threads (marked so themselves, or in a subforum marked NSFW)."""
    return and_(Thread.nsfw.is_(False),
                Thread.subforum_id.not_in(select(Subforum.id).where(Subforum.nsfw.is_(True))))


def read_cutoff():
    return utcnow() - READ_HORIZON


def _unread_conditions(user: User):
    """Conditions (with the outer joins they need) that pick out threads unread by `user`."""
    joins = [
        (ThreadRead, and_(ThreadRead.thread_id == Thread.id, ThreadRead.user_id == user.id)),
        (SubforumRead, and_(SubforumRead.subforum_id == Thread.subforum_id, SubforumRead.user_id == user.id)),
    ]
    where = [
        Thread.deleted.is_(False),
        Thread.last_activity_at > read_cutoff(),
        or_(ThreadRead.read_at.is_(None), Thread.last_activity_at > ThreadRead.read_at),
        or_(SubforumRead.read_at.is_(None), Thread.last_activity_at > SubforumRead.read_at),
    ]
    return joins, where


def _with_unread(q, user: User):
    joins, where = _unread_conditions(user)
    for model, on in joins:
        q = q.outerjoin(model, on)
    return q.where(*where)


def readable(db: Session, user: User | None):
    """A condition leaving out threads in subforums `user` can't read (none, when all are public)."""
    hidden = hidden_subforum_ids(db, user)
    return Thread.subforum_id.not_in(hidden) if hidden else Thread.id.is_not(None)


def unread_thread_ids(db: Session, user: User | None, threads) -> set[int]:
    ids = [t.id for t in threads]
    if user is None or not ids:
        return set()
    return set(db.scalars(_with_unread(select(Thread.id), user).where(Thread.id.in_(ids))).all())


def subforums_with_unread(db: Session, user: User | None, subforum_ids) -> set[int]:
    ids = list(subforum_ids)
    if user is None or not ids:
        return set()
    return set(db.scalars(_with_unread(select(Thread.subforum_id).distinct(), user).where(readable(db, user))
                          .where(Thread.subforum_id.in_(ids))).all())


def unread_threads(db: Session, user: User, offset: int, limit: int) -> tuple[list[Thread], int]:
    """Unread threads in this server's subforums and the remote ones `user` follows, newest first
    (NSFW subforums only if the user wants to see them)."""
    followed = select(Subscription.subforum_id).where(Subscription.user_id == user.id)
    q = _with_unread(select(Thread).join(Subforum, Subforum.id == Thread.subforum_id), user) \
        .where(or_(Subforum.local.is_(True), Thread.subforum_id.in_(followed)), Thread.author_id.not_in(ignored_by(user)),
               readable(db, user))
    q = q.where(Subforum.deleted.is_(False))
    if not user.show_nsfw:
        q = q.where(Subforum.nsfw.is_(False), Thread.nsfw.is_(False))
    total = db.scalar(select(func.count()).select_from(q.subquery())) or 0
    rows = db.scalars(q.order_by(Thread.last_activity_at.desc()).offset(offset).limit(limit)).all()
    return rows, total


def read_mark(db: Session, user: User | None, thread: Thread):
    """The time up to which `user` has read `thread`, or None when it's all unread (or no user)."""
    if user is None:
        return None
    marks = [read_cutoff()]
    marks += db.scalars(select(ThreadRead.read_at).where(ThreadRead.user_id == user.id,
                                                         ThreadRead.thread_id == thread.id)).all()
    marks += db.scalars(select(SubforumRead.read_at).where(SubforumRead.user_id == user.id,
                                                           SubforumRead.subforum_id == thread.subforum_id)).all()
    return max(marks)


def mark_thread_read(db: Session, user: User, thread: Thread, upto) -> None:
    """Record that `user` has read `thread` up to `upto` (never moves the mark backwards)."""
    row = db.scalar(select(ThreadRead).where(ThreadRead.user_id == user.id, ThreadRead.thread_id == thread.id))
    if row is None:
        db.add(ThreadRead(user_id=user.id, thread_id=thread.id, read_at=upto))
    elif upto > row.read_at:
        row.read_at = upto
    else:
        return
    db.commit()


def mark_subforum_read(db: Session, user: User, sf: Subforum) -> None:
    now = utcnow()
    row = db.scalar(select(SubforumRead).where(SubforumRead.user_id == user.id, SubforumRead.subforum_id == sf.id))
    if row is None:
        db.add(SubforumRead(user_id=user.id, subforum_id=sf.id, read_at=now))
    else:
        row.read_at = now
    db.commit()


def mark_everything_read(db: Session, user: User) -> None:
    """"Mark all read" across this server's subforums and the remote ones `user` follows."""
    now = utcnow()
    followed = select(Subscription.subforum_id).where(Subscription.user_id == user.id)
    ids = db.scalars(select(Subforum.id).where(or_(Subforum.local.is_(True), Subforum.id.in_(followed)))).all()
    have = {r.subforum_id: r for r in db.scalars(select(SubforumRead).where(SubforumRead.user_id == user.id))}
    for sid in ids:
        if sid in have:
            have[sid].read_at = now
        else:
            db.add(SubforumRead(user_id=user.id, subforum_id=sid, read_at=now))
    db.commit()


def first_unread_post(db: Session, user: User, thread: Thread):
    """Where to jump to: "op" if the opening post is unread, else the first unread reply,
    else None (all read: go to the last post)."""
    mark = read_mark(db, user, thread)
    if thread.created_at > mark:
        return "op"
    return db.scalar(select(Post).where(Post.thread_id == thread.id, Post.created_at > mark)
                     .order_by(Post.created_at, Post.id).limit(1))


# ---- reports -------------------------------------------------------------------------------

MAX_REPORT_REASON = 1000
REPORT_STATUSES = ("open", "resolved", "dismissed")


def _report_filter(item: Thread | Post):
    return Report.post_id == item.id if isinstance(item, Post) else (
        (Report.thread_id == item.id) & Report.post_id.is_(None))


def report_content(db: Session, reporter: User, item: Thread | Post, reason: str) -> tuple[Report, bool]:
    """Report a post to its subforum's moderators. Returns (report, is_new): reporting the same
    post again while the first report is open updates its reason instead.

    In a remote subforum the report is also sent to that server as a Flag (its moderators
    decide), and kept here so this server's admins see it too."""
    from .ap.fetch import host_of
    if reporter.is_suspended:
        raise ServiceError(_("Your account is suspended."), 403)
    if item.deleted:
        raise ServiceError(_("That post was deleted."), 404)
    if item.author_id == reporter.id:
        raise ServiceError(_("You can't report your own post."))
    reason = _clean_text(reason, MAX_REPORT_REASON, _("Reason"))
    thread = _thread_of(item)
    sf = thread.subforum
    existing = db.scalar(select(Report).where(_report_filter(item), Report.reporter_id == reporter.id,
                                              Report.status == "open"))
    if existing is not None:
        existing.reason = reason
        db.commit()
        return existing, False
    report = Report(reporter_id=reporter.id, thread_id=thread.id,
                    post_id=item.id if isinstance(item, Post) else None,
                    target_user_id=item.author_id, subforum_id=sf.id, reason=reason)
    if not sf.local:
        report.ap_id = urls.activity("flag")
        report.sent_to = host_of(sf.inbox or sf.ap_id)
    db.add(report)
    db.flush()
    if not sf.local:
        outbound.flagged(db, reporter, item, report.ap_id, reason)
    else:
        outbound.report_to_moderators(db, item, reason)
    db.commit()
    return report, True


def _moderated_subforum_ids(user: User):
    return select(SubforumModerator.subforum_id).where(SubforumModerator.user_id == user.id)


def _visible_reports(user: User):
    """Reports `user` may see and handle: all of them for admins, their subforums' for moderators.
    (Posts held in a subforum on another server are held by this one, so they're for its admins.)"""
    q = select(Report)
    if not (user.is_admin and user.local):
        ours = select(Subforum.id).where(Subforum.local.is_(True))
        q = q.where(Report.subforum_id.in_(_moderated_subforum_ids(user)),
                    or_(Report.kind != "held", Report.subforum_id.in_(ours)))
    return q


def can_review_reports(db: Session, user: User | None) -> bool:
    if user is None or user.is_suspended or not user.local:
        return False
    return user.is_admin or db.scalar(_moderated_subforum_ids(user).limit(1)) is not None


def open_report_count(db: Session, user: User | None) -> int:
    if not can_review_reports(db, user):
        return 0
    q = _visible_reports(user).where(Report.status == "open")
    return db.scalar(select(func.count()).select_from(q.subquery())) or 0


def list_reports(db: Session, user: User, status: str, subforum: Subforum | None = None,
                 offset: int = 0, limit: int = 50) -> tuple[list[Report], int]:
    if not can_review_reports(db, user):
        raise ServiceError(_("Moderators only."), 403)
    q = _visible_reports(user)
    q = q.where(Report.status == "open") if status == "open" else q.where(Report.status != "open")
    if subforum is not None:
        q = q.where(Report.subforum_id == subforum.id)
    total = db.scalar(select(func.count()).select_from(q.subquery())) or 0
    order = Report.created_at.asc() if status == "open" else Report.handled_at.desc()
    return db.scalars(q.order_by(order, Report.id).offset(offset).limit(limit)).all(), total


def can_handle_report(db: Session, user: User, report: Report) -> bool:
    if user.is_suspended or not user.local:
        return False
    if user.is_admin:
        return True
    sf = report.subforum
    return sf is not None and (sf.local or report.kind != "held") and is_moderator(db, user, sf)


def can_delete_reported(db: Session, user: User, report: Report) -> bool:
    item, sf = report.item, report.subforum
    if item is None or sf is None:
        return False
    return item.held or (not item.deleted and is_moderator(db, user, sf))


def handle_report(db: Session, user: User, report: Report, action: str, reason: str = "") -> None:
    """resolve / dismiss / reopen a report, or delete the reported post (which resolves it)."""
    if not can_handle_report(db, user, report):
        raise ServiceError(_("You can't handle this report."), 403)
    if action == "approve":
        item = report.item
        if item is None or not item.held:
            raise ServiceError(_("That post isn't waiting for approval."))
        approve_held(db, user, item)
        return
    if action == "delete":
        item = report.item
        if item is None:
            raise ServiceError(_("This report isn't about a post."))
        sf = _thread_of(item).subforum
        if not sf.local and not item.held and not is_moderator(db, user, sf):
            raise ServiceError(_("That post is in a subforum on another server; its moderators decide."))
        reason = reason.strip()[:500] or f"Reported: {report.reason[:200]}"
        if isinstance(item, Thread):
            delete_thread(db, user, item, reason)
        else:
            delete_post(db, user, item, reason)
        _close(report, user, "resolved")   # in case it was already deleted
        db.commit()
        return
    if report.kind == "held" and report.item is not None and report.item.held:
        raise ServiceError(_("Approve or reject a post that's waiting for approval."))
    if action in ("resolve", "dismiss"):
        _close(report, user, "resolved" if action == "resolve" else "dismissed")
    elif action == "reopen":
        report.status, report.handled_by_id, report.handled_at = "open", None, None
    else:
        raise ServiceError(_("Unknown action."))
    db.commit()


def _close(report: Report, user: User | None, status: str) -> None:
    if report.status == "open":
        report.status = status
        report.handled_by_id = user.id if user else None
        report.handled_at = utcnow()


def close_reports_about(db: Session, item: Thread | Post, actor: User) -> None:
    """A moderator deleted `item`: its open reports (and, for a thread, its replies' reports) are resolved."""
    q = select(Report).where(Report.status == "open")
    q = q.where(Report.thread_id == item.id) if isinstance(item, Thread) else q.where(_report_filter(item))
    for report in db.scalars(q).all():
        _close(report, actor, "resolved")


# ---- edit history ----------------------------------------------------------------------------


def can_see_history(db: Session, viewer: User | None, item: Thread | Post) -> bool:
    """Earlier versions are shown to everyone if the site allows it (except of deleted posts),
    otherwise to the author and the subforum's moderators."""
    thread = _thread_of(item)
    if viewer is not None and not viewer.is_suspended and (
            is_moderator(db, viewer, thread.subforum) or (viewer.is_admin and viewer.local)):
        return True
    if item.deleted or thread.deleted:
        return False
    return settings.edit_history_public or (viewer is not None and viewer.id == item.author_id)


def revisions_of(db: Session, item: Thread | Post) -> list[Revision]:
    col = Revision.post_id if isinstance(item, Post) else Revision.thread_id
    q = select(Revision).where(col == item.id)
    if isinstance(item, Thread):
        q = q.where(Revision.post_id.is_(None))
    return db.scalars(q.order_by(Revision.replaced_at.desc(), Revision.id.desc())).all()


def revision_counts(db: Session, threads=(), posts=()) -> dict[str, int]:
    """{"t<id>"/"p<id>": number of earlier versions} for the given items that have any."""
    out: dict[str, int] = {}
    tids, pids = [t.id for t in threads], [p.id for p in posts]
    if tids:
        out.update({f"t{i}": n for i, n in db.execute(
            select(Revision.thread_id, func.count()).where(Revision.thread_id.in_(tids), Revision.post_id.is_(None))
            .group_by(Revision.thread_id)).all()})
    if pids:
        out.update({f"p{i}": n for i, n in db.execute(
            select(Revision.post_id, func.count()).where(Revision.post_id.in_(pids)).group_by(Revision.post_id)).all()})
    return out


# ---- bookmarks ---------------------------------------------------------------------------------


def _bookmark_filter(user: User, item: Thread | Post):
    thread = _thread_of(item)
    post_cond = Bookmark.post_id == item.id if isinstance(item, Post) else Bookmark.post_id.is_(None)
    return (Bookmark.user_id == user.id) & (Bookmark.thread_id == thread.id) & post_cond


def set_bookmark(db: Session, user: User, item: Thread | Post, on: bool) -> None:
    if not user.local:
        raise ServiceError(_("Only local users can bookmark."), 403)
    existing = db.scalar(select(Bookmark).where(_bookmark_filter(user, item)))
    if on and existing is None:
        if item.deleted and not (item.held and item.author_id == user.id):
            raise ServiceError(_("That post was deleted."), 404)
        db.add(Bookmark(user_id=user.id, thread_id=_thread_of(item).id,
                        post_id=item.id if isinstance(item, Post) else None))
    elif not on and existing is not None:
        db.delete(existing)
    db.commit()


def bookmarked_keys(db: Session, user: User | None, thread: Thread) -> set[str]:
    """{"op", "p<id>"} for what `user` has bookmarked in `thread`."""
    if user is None:
        return set()
    rows = db.scalars(select(Bookmark.post_id).where(Bookmark.user_id == user.id, Bookmark.thread_id == thread.id))
    return {"op" if pid is None else f"p{pid}" for pid in rows}


def list_bookmarks(db: Session, user: User, offset: int, limit: int) -> tuple[list[Bookmark], int]:
    """Newest first, leaving out what has since been deleted."""
    q = (select(Bookmark).join(Thread, Thread.id == Bookmark.thread_id)
         .outerjoin(Post, Post.id == Bookmark.post_id)
         .where(Bookmark.user_id == user.id, Thread.deleted.is_(False), readable(db, user),
                or_(Bookmark.post_id.is_(None), Post.deleted.is_(False))))
    total = db.scalar(select(func.count()).select_from(q.subquery())) or 0
    return db.scalars(q.order_by(Bookmark.created_at.desc(), Bookmark.id.desc()).offset(offset).limit(limit)).all(), total


# ---- ignoring users ----------------------------------------------------------------------------


def ignored_ids(db: Session, user: User | None) -> set[int]:
    if user is None:
        return set()
    return set(db.scalars(select(UserIgnore.ignored_id).where(UserIgnore.user_id == user.id)))


def ignored_by(user: User | None):
    """A subquery of the ids `user` ignores, for leaving their threads out of lists."""
    return select(UserIgnore.ignored_id).where(UserIgnore.user_id == (user.id if user else -1))


def is_ignoring(db: Session, user: User, other: User) -> bool:
    return db.scalar(select(UserIgnore.id).where(UserIgnore.user_id == user.id,
                                                 UserIgnore.ignored_id == other.id)) is not None


def can_ignore(db: Session, user: User | None, target: User) -> bool:
    """Anyone but yourself and this server's staff (admins and moderators), whose posts you need to see."""
    return (user is not None and user.local and target.id != user.id
            and not (target.local and is_staff(db, target)))


def set_ignored(db: Session, user: User, target: User, on: bool) -> None:
    existing = db.scalar(select(UserIgnore).where(UserIgnore.user_id == user.id, UserIgnore.ignored_id == target.id))
    if on:
        if not can_ignore(db, user, target):
            raise ServiceError(_("You can't ignore yourself or this server's admins and moderators."))
        if existing is None:
            db.add(UserIgnore(user_id=user.id, ignored_id=target.id))
    elif existing is not None:
        db.delete(existing)
    db.commit()


def ignore_list(db: Session, user: User) -> list[UserIgnore]:
    return db.scalars(select(UserIgnore).where(UserIgnore.user_id == user.id)
                      .order_by(UserIgnore.created_at.desc())).all()


# ---- moderator notes about users ------------------------------------------------------------

MAX_NOTE = 2000


def is_staff(db: Session, user: User | None) -> bool:
    """Admins, and anyone who moderates a subforum here: the people who see reports and user notes."""
    return can_review_reports(db, user)


def user_notes(db: Session, viewer: User | None, target: User) -> list[UserNote]:
    if not is_staff(db, viewer):
        return []
    return db.scalars(select(UserNote).where(UserNote.user_id == target.id)
                      .order_by(UserNote.created_at.desc())).all()


def note_counts(db: Session, viewer: User | None, user_ids) -> dict[int, int]:
    ids = [i for i in set(user_ids) if i]
    if not ids or not is_staff(db, viewer):
        return {}
    return dict(db.execute(select(UserNote.user_id, func.count()).where(UserNote.user_id.in_(ids))
                           .group_by(UserNote.user_id)).all())


def add_user_note(db: Session, author: User, target: User, body: str) -> UserNote:
    if not is_staff(db, author):
        raise ServiceError(_("Moderators only."), 403)
    note = UserNote(user_id=target.id, author_id=author.id, body=_clean_text(body, MAX_NOTE, _("Note")))
    db.add(note)
    db.commit()
    return note


def delete_user_note(db: Session, user: User, note: UserNote) -> None:
    if not (is_staff(db, user) and (note.author_id == user.id or user.is_admin)):
        raise ServiceError(_("Only the note's author or an admin can delete it."), 403)
    db.delete(note)
    db.commit()


# ---- moderation ---------------------------------------------------------------------


def set_locked(db: Session, actor: User, thread: Thread, lock: bool) -> None:
    require_moderator(db, actor, thread.subforum, remote_ok=True)
    if thread.locked == lock:
        return
    thread.locked = lock
    modlog(db, "lock" if lock else "unlock", thread.ap_id, actor, thread.subforum)
    db.commit()
    outbound.locked(db, thread, actor, lock)
    db.commit()


def set_pinned(db: Session, actor: User, thread: Thread, pin: bool) -> None:
    require_moderator(db, actor, thread.subforum, remote_ok=True)
    if thread.pinned == pin:
        return
    thread.pinned = pin
    modlog(db, "pin" if pin else "unpin", thread.ap_id, actor, thread.subforum)
    db.commit()
    outbound.pinned(db, thread, actor, pin)
    db.commit()


# ---- deleting subforums (admins) ----------------------------------------------------------


def _group_delete(sf: Subforum, actor: User, reason: str | None) -> dict:
    extra = {"summary": reason} if reason else {}
    return outbound._activity("Delete", actor.ap_id, sf.ap_id, sf, **extra)


def delete_subforum(db: Session, actor: User, sf: Subforum, reason: str = "", permanent: bool = False,
                    confirm_name: str = "") -> None:
    """Delete a local subforum. By default it's hidden with all its threads and can be restored;
    `permanent` also erases its threads, replies, attachments, followers and moderators for good
    (`confirm_name` must be its name). Either way its name stays taken."""
    require_admin(actor)
    if not sf.local:
        raise ServiceError(_("Only this server's own subforums can be deleted here."), 400)
    if permanent and confirm_name.strip().lstrip("!").lower() != sf.name:
        raise ServiceError(_("To delete it permanently, type its name (%(name)s) to confirm.", name=sf.name))
    reason = " ".join((reason or "").split())[:500]
    if not sf.deleted:
        # Its followers' servers drop their copy; sent before closing it, while it still has followers.
        outbound.announce(db, sf, _group_delete(sf, actor, reason or None))
        sf.deleted = True
        modlog(db, "delete_subforum", sf.ap_id, actor, sf, reason)
        db.commit()
    if permanent and not sf.purged:
        _purge_subforum(db, sf)
        modlog(db, "purge_subforum", sf.ap_id, actor, sf, reason)
        db.commit()


def _purge_subforum(db: Session, sf: Subforum) -> None:
    from sqlalchemy import text
    from .models import Attachment, Draft, SubforumLogo, Upload
    from .search import TABLE
    thread_ids = list(db.scalars(select(Thread.id).where(Thread.subforum_id == sf.id)))
    if thread_ids:
        post_ids = select(Post.id).where(Post.thread_id.in_(thread_ids))
        upload_ids = list(db.scalars(select(Attachment.upload_id).where(
            Attachment.upload_id.is_not(None),
            or_(Attachment.thread_id.in_(thread_ids), Attachment.post_id.in_(post_ids)))))
        # Bulk deletes skip the search index's ORM hooks, so clear it directly; replies,
        # attachments, polls, likes, edit history and the rest go with their threads (ON DELETE CASCADE).
        for start in range(0, len(thread_ids), 500):
            chunk = thread_ids[start:start + 500]
            db.execute(text(f"DELETE FROM {TABLE} WHERE thread_id IN ({','.join(map(str, chunk))})"))
        db.execute(delete(Thread).where(Thread.id.in_(thread_ids)))
        if upload_ids:
            still_used = set(db.scalars(select(Attachment.upload_id).where(Attachment.upload_id.in_(upload_ids))))
            db.execute(delete(Upload).where(Upload.id.in_(set(upload_ids) - still_used)))
    for model in (Subscription, SubforumModerator, SubforumBan, SubforumRead, Report, SubforumLogo):
        db.execute(delete(model).where(model.subforum_id == sf.id))
    db.execute(delete(Draft).where(Draft.key == f"thread:{sf.id}"))
    sf.purged, sf.description, sf.category_id = True, "", None
    sf.logo_url = sf.custom_css = None


def restore_subforum(db: Session, actor: User, sf: Subforum) -> None:
    require_admin(actor)
    if not sf.local or not sf.deleted:
        return
    if sf.purged:
        raise ServiceError(_("This subforum was deleted permanently and can't be restored."), 410)
    sf.deleted = False
    modlog(db, "restore_subforum", sf.ap_id, actor, sf)
    db.commit()
    inner = {k: v for k, v in _group_delete(sf, actor, None).items() if k != "@context"}
    outbound.announce(db, sf, outbound._activity("Undo", actor.ap_id, inner, sf))
    db.commit()


def deleted_subforums(db: Session) -> list[Subforum]:
    return list(db.scalars(select(Subforum).where(Subforum.local.is_(True), Subforum.deleted.is_(True))
                           .order_by(Subforum.name)))


def nsfw_choice(user: User | None, thread: Thread) -> tuple[bool | None, str | None]:
    """What `user` may do about `thread`'s NSFW mark: (True = mark it, False = remove it, None =
    nothing), and if they can't remove it, why (to show instead of the button)."""
    if user is None or thread.deleted:
        return None, None
    admin = user.is_admin and user.local
    author = user.id == thread.author_id and thread.local
    if not admin and not author:
        return None, None
    if not thread.nsfw:
        return True, None
    if thread.subforum.nsfw:
        return None, _("Every thread in %(subforum)s is NSFW.", subforum=thread.subforum.title or thread.subforum.name)
    if not admin and thread.nsfw_admin == "on":
        return None, _("An admin marked this thread NSFW; only an admin can remove the mark.")
    return False, None


def set_thread_nsfw(db: Session, actor: User, thread: Thread, nsfw: bool) -> None:
    """Mark a thread NSFW or remove the mark. Its author can do either, unless an admin marked it;
    admins can do either for any thread. A thread in an NSFW subforum always stays NSFW."""
    allowed, why = nsfw_choice(actor, thread)
    if thread.nsfw == nsfw:
        return
    if allowed is None or allowed != nsfw:
        raise ServiceError(why or _("Only the thread's author or an admin can change its NSFW mark."), 403)
    admin = actor.is_admin and actor.local
    thread.nsfw = nsfw
    if admin:
        thread.nsfw_admin = "on" if nsfw else "off"
        modlog(db, "mark_nsfw" if nsfw else "unmark_nsfw", thread.ap_id, actor, thread.subforum)
    else:
        thread.nsfw_admin = None
    db.commit()
    if thread.local and not thread.held:
        # Sent as the author's own edit, which every server accepts; remote threads change only here.
        outbound.thread_updated(db, thread, thread.author)
        db.commit()


def move_targets(db: Session, user: User | None, sf: Subforum) -> list[Subforum]:
    """Local subforums a moderator of `sf` can move its threads to (ones they also moderate)."""
    if user is None or not sf.local or not is_moderator(db, user, sf):
        return []
    q = select(Subforum).where(Subforum.local.is_(True), Subforum.deleted.is_(False), Subforum.id != sf.id)
    if not (user.is_admin and user.local):
        q = q.where(Subforum.id.in_(select(SubforumModerator.subforum_id).where(SubforumModerator.user_id == user.id)))
    return db.scalars(q.order_by(Subforum.name)).all()


def move_thread(db: Session, actor: User, thread: Thread, dest: Subforum, reason: str = "") -> None:
    """Move a thread (with its replies) to another subforum on this server. The actor must moderate
    both. Other servers see the old subforum delete it and the new one announce it."""
    src = thread.subforum
    require_moderator(db, actor, src)
    if not src.local or not dest.local:
        raise ServiceError(_("Threads can only be moved between subforums on this server."))
    require_moderator(db, actor, dest)
    if dest.id == src.id:
        raise ServiceError(_("The thread is already there."))
    if thread.deleted:
        raise ServiceError(_("Deleted threads (and threads waiting for approval) can't be moved."))
    reason = reason.strip()[:500]
    thread.subforum = dest
    thread.tag = None                        # tags belong to a subforum
    db.execute(update(Report).where(Report.thread_id == thread.id).values(subforum_id=dest.id))
    modlog(db, "move_thread", thread.ap_id, actor, src, f"Moved to {dest.name}" + (f": {reason}" if reason else ""))
    modlog(db, "move_thread", thread.ap_id, actor, dest, f"Moved from {src.name}" + (f": {reason}" if reason else ""))
    db.commit()
    outbound.deleted(db, src, thread.ap_id, actor, f"Moved to {dest.ap_id}")
    if thread.local:
        outbound.thread_created(db, thread)
    else:
        outbound.announce_object(db, thread)
    db.commit()


# ---- merging and splitting threads -------------------------------------------------------------
# A reply and an opening post live in different tables, so one that changes place is copied to a new
# row, which takes over its ActivityPub id and everything attached to it (see models.Moved). Other
# servers have no way to represent either operation: they keep showing the threads as they were.


def moved_to(db: Session, item: Thread | Post) -> Thread | Post | None:
    """What a merged thread or split-off reply became (however often it moved), or None if it didn't."""
    from .models import Moved
    found = None
    for _step in range(50):
        col = Moved.from_post_id if isinstance(item, Post) else Moved.from_thread_id
        row = db.scalar(select(Moved).where(col == item.id))
        nxt = (row.to_thread or row.to_post) if row is not None else None
        if nxt is None:
            break
        found = item = nxt
    return found


def split_markers(db: Session, user: User | None, posts) -> dict[int, Thread | None]:
    """{id of a reply that was split off: the thread it started (None if `user` can't read it)}."""
    out = {}
    for p in posts:
        if p.deleted and not p.held:
            dest = moved_to(db, p)
            if dest is not None:
                thread = _thread_of(dest)
                out[p.id] = thread if not thread.deleted and can_read_subforum(db, user, thread.subforum) else None
    return out


def merged_titles(db: Session, posts) -> dict[int, str]:
    """{id of a reply that was a thread's opening post until it was merged: that thread's title}."""
    from .models import Moved
    ids = [p.id for p in posts]
    rows = db.execute(select(Moved.to_post_id, Thread.title).join(Thread, Thread.id == Moved.from_thread_id)
                      .where(Moved.to_post_id.in_(ids))).all() if ids else []
    return {post_id: title for post_id, title in rows}


def _take_over(db: Session, old: Thread | Post, new: Thread | Post) -> None:
    """Give `new` (not yet added) the place of `old`: its ActivityPub id, text and everything attached."""
    from .models import Attachment, Moved, Notification
    for name in ("author_id", "local", "ap_id", "url", "content_html", "source", "source_format", "object_links",
                 "created_at", "updated_at", "preview_id"):
        setattr(new, name, getattr(old, name))
    was_post, is_post = isinstance(old, Post), isinstance(new, Post)
    old.ap_id, old.url, old.deleted = f"{old.ap_id}#moved-{'p' if was_post else 't'}{old.id}", None, True
    db.add(new)
    db.flush()
    thread_id, post_id = _thread_of(new).id, new.id if is_post else None
    # Rows that name one or the other...
    for model in (Attachment, Revision, Like):
        cond = model.post_id == old.id if was_post else and_(model.thread_id == old.id, model.post_id.is_(None))
        db.execute(update(model).where(cond).values(thread_id=None if is_post else new.id, post_id=post_id)
                   .execution_options(synchronize_session=False))
    # ...and rows that name the thread as well as the reply.
    for model in (Bookmark, Notification, Report):
        cond = model.post_id == old.id if was_post else and_(model.thread_id == old.id, model.post_id.is_(None))
        values = {"thread_id": thread_id, "post_id": post_id}
        if model is Report:
            values["subforum_id"] = _thread_of(new).subforum_id
        db.execute(update(model).where(cond).values(**values).execution_options(synchronize_session=False))
    db.add(Moved(from_post_id=old.id if was_post else None, from_thread_id=None if was_post else old.id,
                 to_post_id=post_id, to_thread_id=None if is_post else new.id))
    db.flush()
    # Not through the ORM, which would save the old text as an earlier version of the post.
    db.execute(update(type(old)).where(type(old).id == old.id).values(
        content_html="", source=None, object_links=None, preview_id=None)
        .execution_options(synchronize_session=False))
    db.expire(old)
    db.expire(new, ["attachments"])


def _rehome_replies(db: Session, posts, thread: Thread) -> None:
    """Put replies, and what's attached to them, in another thread."""
    from sqlalchemy import text
    from .models import Notification
    from .search import TABLE
    for p in posts:
        p.thread = thread
    db.flush()
    ids = [p.id for p in posts]
    for start in range(0, len(ids), 500):
        chunk = ids[start:start + 500]
        for model in (Bookmark, Notification, Report):
            values = {"thread_id": thread.id}
            if model is Report:
                values["subforum_id"] = thread.subforum_id
            db.execute(update(model).where(model.post_id.in_(chunk)).values(**values)
                       .execution_options(synchronize_session=False))
        db.execute(text(f"UPDATE {TABLE} SET thread_id = :t WHERE kind = 'p' "
                        f"AND item_id IN ({','.join(map(str, chunk))})"), {"t": thread.id})


def _recount(db: Session, thread: Thread) -> None:
    n, newest = db.execute(select(func.count(), func.max(Post.created_at)).where(
        Post.thread_id == thread.id, Post.deleted.is_(False))).one()
    thread.reply_count = n
    thread.last_activity_at = max(thread.created_at, newest or thread.created_at)


def _change_audience(db: Session, actor: User, src: Subforum, dest: Subforum, items) -> None:
    """Posts that went between a subforum that federates and one kept on this server: other servers
    are told to delete them, or get them for the first time."""
    if federates(src) == federates(dest):
        return
    for item in items:
        if federates(src):
            outbound.deleted(db, src, item.ap_id, actor, None)
        elif not item.local:
            outbound.announce_object(db, item)
        elif isinstance(item, Thread):
            outbound.thread_created(db, item)
        else:
            outbound.post_created(db, item)
    db.commit()


def split_thread(db: Session, actor: User, thread: Thread, post_ids, title: str, dest: Subforum | None = None,
                 and_after: bool = False, reason: str = "") -> Thread:
    """Move replies out of a thread into a new one, in the same subforum or another the actor
    moderates. The earliest becomes its opening post. `and_after`: the earliest chosen reply and
    everything posted after it. Returns the new thread."""
    from .models import ThreadRead, ThreadSubscription
    src = thread.subforum
    dest = dest or src
    require_moderator(db, actor, src)
    if dest.id != src.id:
        require_moderator(db, actor, dest)
    if thread.deleted:
        raise ServiceError(_("Deleted threads (and threads waiting for approval) can't be split."))
    title = _clean_text(title, MAX_TITLE, _("The new thread's title"))
    ids = {int(i) for i in post_ids}
    live = db.scalars(select(Post).where(Post.thread_id == thread.id, Post.deleted.is_(False))
                      .order_by(Post.created_at, Post.id)).all()
    chosen = [p for p in live if p.id in ids]
    if not chosen:
        raise ServiceError(_("Select the replies to split off first (deleted ones stay where they are)."))
    if and_after:
        chosen = live[live.index(chosen[0]):]
    first, rest = chosen[0], chosen[1:]
    going = {p.id for p in chosen}
    for p in db.scalars(select(Post).where(Post.thread_id == thread.id, Post.parent_id.is_not(None))).all():
        if p.parent_id == first.id or (p.parent_id in going) != (p.id in going):
            p.parent = None       # what it answered is in the other thread now, or is the opening post
    new = Thread(subforum=dest, title=title, nsfw=thread.nsfw or dest.nsfw, last_activity_at=first.created_at)
    _take_over(db, first, new)
    _rehome_replies(db, rest, new)
    # Whoever followed or had read the thread keeps following, and has read, what was in it.
    for user_id in db.scalars(select(ThreadSubscription.user_id).where(ThreadSubscription.thread_id == thread.id)).all():
        db.add(ThreadSubscription(user_id=user_id, thread_id=new.id))
    for row in db.scalars(select(ThreadRead).where(ThreadRead.thread_id == thread.id)).all():
        db.add(ThreadRead(user_id=row.user_id, thread_id=new.id, read_at=row.read_at))
    _recount(db, thread)
    _recount(db, new)
    n = len(chosen)
    reason = reason.strip()[:500]
    modlog(db, "split_thread", thread.ap_id, actor, src,
           f"{n} repl{'y' if n == 1 else 'ies'} split off into {urls.thread(new.id)}" + (f": {reason}" if reason else ""))
    if dest.id != src.id:
        modlog(db, "split_thread", new.ap_id, actor, dest,
               f"Split from a thread in {src.name}" + (f": {reason}" if reason else ""))
    db.commit()
    _change_audience(db, actor, src, dest, [new, *rest])
    return new


def merge_thread(db: Session, actor: User, source: Thread, target: Thread, reason: str = "") -> Post:
    """Merge `source` into `target`: its opening post and replies become replies there, in order of
    when they were posted. The actor must moderate both subforums. Returns what its opening post became."""
    from .models import ThreadSubscription
    src, dest = source.subforum, target.subforum
    require_moderator(db, actor, src)
    require_moderator(db, actor, dest)
    if source.id == target.id:
        raise ServiceError(_("A thread can't be merged into itself."))
    if source.deleted or target.deleted:
        raise ServiceError(_("Deleted threads (and threads waiting for approval) can't be merged."))
    if source.poll is not None:
        raise ServiceError(_("“%(title)s” has a poll, which a reply can't have. Merge the other thread into "
                             "it instead.", title=source.title))
    replies = db.scalars(select(Post).where(Post.thread_id == source.id)).all()
    nsfw = source.is_nsfw
    new = Post(thread=target)
    _take_over(db, source, new)
    _rehome_replies(db, replies, target)
    source.pinned, source.reply_count = False, 0
    db.execute(update(Thread).where(Thread.crosspost_of_id == source.id).values(crosspost_of_id=target.id))
    if target.crosspost_of_id == target.id:
        target.crosspost_of_id = None
    if nsfw:
        target.nsfw = True
    following = set(db.scalars(select(ThreadSubscription.user_id).where(ThreadSubscription.thread_id == target.id)))
    for sub in db.scalars(select(ThreadSubscription).where(ThreadSubscription.thread_id == source.id)).all():
        if sub.user_id in following:
            db.delete(sub)
        else:
            sub.thread_id = target.id
    _recount(db, target)
    reason = reason.strip()[:500]
    modlog(db, "merge_thread", new.ap_id, actor, src,
           f"Merged into {urls.thread(target.id)}" + (f": {reason}" if reason else ""))
    if dest.id != src.id:
        modlog(db, "merge_thread", new.ap_id, actor, dest,
               f"Merged from {src.name}" + (f": {reason}" if reason else ""))
    db.commit()
    _change_audience(db, actor, src, dest, [new, *(p for p in replies if not p.deleted)])
    return new


def thread_from_reference(db: Session, user: User, value: str) -> Thread:
    """The thread a moderator typed: its number, or an address of it (or of a reply in it)."""
    value = (value or "").strip()
    base = re.escape(settings.base_url)
    item = None
    if m := re.match(rf"(?:#|{base}/t/|/t/)?(\d{{1,15}})(?![\w.:])", value):
        item = db.get(Thread, int(m.group(1)))
    elif m := re.match(rf"(?:{base})?/p/(\d{{1,15}})(?!\w)", value):
        item = db.get(Post, int(m.group(1)))
    elif value:
        item = (db.scalar(select(Thread).where(or_(Thread.ap_id == value, Thread.url == value)))
                or db.scalar(select(Post).where(or_(Post.ap_id == value, Post.url == value))))
    thread = _thread_of(moved_to(db, item) or item) if item is not None else None
    if thread is None or not can_read_subforum(db, user, thread.subforum):
        raise ServiceError(_("No such thread here: paste its address, or the number at the end of it."), 404)
    return thread


BULK_ACTIONS = {"lock", "unlock", "pin", "unpin", "move", "merge", "delete", "tag", "untag"}
MAX_BULK = 200


def bulk_moderate(db: Session, actor: User, sf: Subforum, thread_ids, action: str, reason: str = "",
                  dest: Subforum | None = None, tag: SubforumTag | None = None) -> tuple[int, list[str]]:
    """Apply one moderation action to several of `sf`'s threads. Each goes through the same
    function as doing it from the thread (so each federates and is logged). Threads that aren't in
    `sf` are skipped. Returns how many were changed and the errors, if any."""
    require_moderator(db, actor, sf)
    if action not in BULK_ACTIONS:
        raise ServiceError(_("Choose what to do with the selected threads."))
    ids = list(dict.fromkeys(int(i) for i in thread_ids))[:MAX_BULK]
    if not ids:
        raise ServiceError(_("Select some threads first."))
    if action == "move":
        if dest is None:
            raise ServiceError(_("Choose where to move them."))
        require_moderator(db, actor, dest)
    if action == "tag" and (tag is None or tag.subforum_id != sf.id):
        raise ServiceError(_("Choose a tag."))
    threads = db.scalars(select(Thread).where(Thread.id.in_(ids), Thread.subforum_id == sf.id)).all()
    done, errors = 0, []
    target = None
    if action == "merge":
        # Into the oldest, or the one with a poll (which can't become a reply).
        threads = sorted((t for t in threads if not t.deleted), key=lambda t: (t.poll is None, t.created_at, t.id))
        if len(threads) < 2:
            raise ServiceError(_("Select at least two threads to merge."))
        target = threads.pop(0)
    for t in threads:
        before = (t.locked, t.pinned, t.deleted, t.subforum_id, t.held, t.tag_id)
        try:
            if action in ("lock", "unlock"):
                set_locked(db, actor, t, action == "lock")
            elif action in ("pin", "unpin"):
                set_pinned(db, actor, t, action == "pin")
            elif action == "move":
                move_thread(db, actor, t, dest, reason)
            elif action == "merge":
                merge_thread(db, actor, t, target, reason)
            elif action in ("tag", "untag"):
                set_thread_tag(db, actor, t, tag if action == "tag" else None)
            else:
                delete_thread(db, actor, t, reason)
        except ServiceError as e:
            db.rollback()
            errors.append(f"“{t.title}”: {e.message}")
            continue
        if (t.locked, t.pinned, t.deleted, t.subforum_id, t.held, t.tag_id) != before:
            done += 1
    return done, errors


POST_BULK_ACTIONS = {"delete", "approve", "ban"}


def bulk_moderate_posts(db: Session, actor: User, thread: Thread, post_ids, action: str, reason: str = "",
                        duration: str = "") -> tuple[int, list[str]]:
    """One moderation action on several of a thread's replies: delete them, approve held ones, or
    ban their authors from the subforum. Each goes through the same function as doing it from the
    reply. Returns how many replies (or, for bans, people) were changed, and the errors."""
    sf = thread.subforum
    require_moderator(db, actor, sf)
    if action not in POST_BULK_ACTIONS:
        raise ServiceError(_("Choose what to do with the selected replies."))
    ids = list(dict.fromkeys(int(i) for i in post_ids))[:MAX_BULK]
    if not ids:
        raise ServiceError(_("Select some replies first."))
    posts = db.scalars(select(Post).where(Post.id.in_(ids), Post.thread_id == thread.id)
                       .order_by(Post.created_at)).all()
    done, errors = 0, []
    if action == "ban":
        authors = list({p.author_id: p.author for p in posts}.values())
        for author in authors:
            try:
                ban_user(db, actor, sf, author, reason, duration=duration)
                done += 1
            except ServiceError as e:
                db.rollback()
                errors.append(f"{author.name}: {e.message}")
        return done, errors
    for p in posts:
        try:
            if action == "approve":
                if not p.held:
                    continue
                approve_held(db, actor, p)
            else:
                if p.deleted:
                    continue
                delete_post(db, actor, p, reason)
            done += 1
        except ServiceError as e:
            db.rollback()
            errors.append(_("The reply by %(name)s: %(problem)s", name=p.author.name, problem=e.message))
    return done, errors


def ban_user(db: Session, actor: User, sf: Subforum, target: User, reason: str = "",
             remove_content: bool = False, duration: str = "", until=None) -> None:
    """Ban `target` from `sf`, until lifted, for one of the DURATIONS or `until` a time. Banning
    someone who is already banned changes the ban's reason and length."""
    require_moderator(db, actor, sf, remote_ok=True)
    if target.id == actor.id:
        raise ServiceError(_("You cannot ban yourself."))
    if is_moderator(db, target, sf):
        raise ServiceError(_("Remove their moderator role first."))
    until = until or until_from(duration)
    ban = db.scalar(select(SubforumBan).where(SubforumBan.subforum_id == sf.id, SubforumBan.user_id == target.id))
    if ban is None:
        ban = SubforumBan(subforum_id=sf.id, user_id=target.id)
        db.add(ban)
    ban.reason, ban.expires_at, ban.created_at = reason or None, until, utcnow()
    db.execute(delete(Subscription).where(Subscription.subforum_id == sf.id, Subscription.user_id == target.id))
    modlog(db, "ban", target.ap_id, actor, sf, _with_until(reason, until))
    db.commit()
    outbound.banned(db, sf, target, actor, True, reason or None, until)
    db.commit()
    if remove_content:
        for item in _posts_by(db, target, Thread.subforum_id == sf.id):
            if sf.local or not item.held:      # only the subforum's own server approves or rejects
                _delete_item(db, actor, item, reason or "banned")


def _posts_by(db: Session, target: User, *where) -> list[Thread | Post]:
    """`target`'s threads, then replies, that aren't deleted or that wait for approval."""
    threads = db.scalars(select(Thread).where(Thread.author_id == target.id, *where,
                                              or_(Thread.deleted.is_(False), Thread.held.is_(True)))).all()
    posts = db.scalars(select(Post).join(Thread, Thread.id == Post.thread_id)
                       .where(Post.author_id == target.id, *where,
                              or_(Post.deleted.is_(False), Post.held.is_(True)))).all()
    return [*threads, *posts]


def _delete_item(db: Session, actor: User, item: Thread | Post, reason: str) -> None:
    (delete_thread if isinstance(item, Thread) else delete_post)(db, actor, item, reason)


def _delete_everything_by(db: Session, admin: User, target: User, reason: str) -> None:
    """Delete all of someone's threads and replies on this server. In our subforums (and those
    elsewhere the admin moderates) that's a moderator's deletion, which other servers are sent. In
    other remote subforums, someone from here has theirs deleted in their own name, as their server
    may; posts by people from elsewhere are only removed from this server."""
    for item in _posts_by(db, target):
        sf = _thread_of(item).subforum
        if item.held or is_moderator(db, admin, sf):
            _delete_item(db, admin, item, reason or "suspended")
        elif target.local:
            _delete_item(db, target, item, "")
            close_reports_about(db, item, admin)
        else:
            set_remote_deleted(db, item, True)
            close_reports_about(db, item, admin)
    db.commit()


def unban_user(db: Session, actor: User, sf: Subforum, target: User) -> None:
    require_moderator(db, actor, sf, remote_ok=True)
    ban = db.scalar(select(SubforumBan).where(SubforumBan.subforum_id == sf.id, SubforumBan.user_id == target.id))
    if ban is None:
        return
    db.delete(ban)
    modlog(db, "unban", target.ap_id, actor, sf)
    db.commit()
    outbound.banned(db, sf, target, actor, False, None)
    db.commit()


def add_moderator(db: Session, actor: User, sf: Subforum, target: User) -> None:
    """Make someone a moderator of a local subforum. Someone on another server moderates from there:
    their server sends us what they do (see inbox._moderate)."""
    require_moderator(db, actor, sf)
    if not target.local and not federates(sf):
        raise ServiceError(_("Only people with an account here can moderate a subforum that isn't public."))
    if target.is_suspended:
        raise ServiceError(_("%(name)s is suspended here.", name=target.name))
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
                      .join(User, User.id == SubforumModerator.user_id)
                      .where(SubforumModerator.subforum_id == sf.id, User.local.is_(True)))
    if target.local and count <= 1 and not (actor.is_admin and actor.local):
        raise ServiceError(_("A subforum needs at least one moderator with an account here."))
    db.delete(row)
    modlog(db, "remove_moderator", target.ap_id, actor, sf)
    db.commit()
    outbound.moderator_changed(db, sf, target, actor, False)
    db.commit()


# ---- subscriptions -----------------------------------------------------------------


def subscribe(db: Session, user: User, sf: Subforum) -> Subscription:
    if sf.deleted:
        raise ServiceError(_("This subforum was deleted."), 410)
    if is_banned(db, user, sf):
        raise ServiceError(_("You are banned from this subforum."), 403)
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


# ---- passwords -----------------------------------------------------------------------------

MIN_PASSWORD = 8
MAX_PASSWORD = 1024  # scrypt is slow on purpose; don't let anyone hash megabytes
RESET_LINK_HOURS = 72


def check_new_password(password: str) -> None:
    if len(password) < MIN_PASSWORD:
        raise ServiceError(_("Password must be at least %(min)s characters.", min=MIN_PASSWORD))
    if len(password) > MAX_PASSWORD:
        raise ServiceError(_("Password can be at most %(max)s characters.", max=MAX_PASSWORD))


def _set_password(db: Session, user: User, password: str) -> None:
    """Store a new password, log out the user's other sessions and cancel unused reset links."""
    check_new_password(password)
    user.password_hash = hash_password(password)
    user.session_version = (user.session_version or 0) + 1
    db.execute(update(PasswordReset).where(PasswordReset.user_id == user.id, PasswordReset.used_at.is_(None))
               .values(used_at=utcnow()))


def change_password(db: Session, user: User, current: str, new: str, confirm: str) -> None:
    if not verify_password(current, user.password_hash):
        raise ServiceError(_("Your current password isn't right."))
    if new != confirm:
        raise ServiceError(_("The two new passwords don't match."))
    _set_password(db, user, new)
    db.commit()


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def create_password_reset(db: Session, user: User, created_by: User | None) -> tuple[str, PasswordReset]:
    """Make a one-time link that lets `user` set a new password, cancelling any earlier unused ones.
    Returns (link, row). The link's token isn't stored, so it can only be shown now.
    `created_by` is the admin making it, or None from the command line."""
    if user.deleted_at is not None:
        raise ServiceError(_("That account was deleted."))
    if created_by is not None:
        require_admin(created_by)
    if not user.local or not user.password_hash:
        raise ServiceError(_("Only local accounts have passwords to reset."))
    now = utcnow()
    db.execute(update(PasswordReset).where(PasswordReset.user_id == user.id, PasswordReset.used_at.is_(None))
               .values(used_at=now))
    token = secrets.token_urlsafe(32)
    reset = PasswordReset(user_id=user.id, token_hash=_token_hash(token),
                          created_by_id=created_by.id if created_by else None,
                          created_at=now, expires_at=now + timedelta(hours=RESET_LINK_HOURS))
    db.add(reset)
    db.commit()
    logging.getLogger("fedibbs").info("password reset link for %s made by %s", user.username,
                                      created_by.username if created_by else "the command line")
    return urls.password_reset(token), reset


def find_password_reset(db: Session, token: str) -> PasswordReset | None:
    """The reset link for `token` if it can still be used (not used, not expired, account usable)."""
    if not token or len(token) > 100:
        return None
    reset = db.scalar(select(PasswordReset).where(PasswordReset.token_hash == _token_hash(token)))
    if reset is None or reset.used_at is not None or reset.expires_at <= utcnow():
        return None
    if not reset.user.local or not reset.user.password_hash:
        return None
    return reset


def use_password_reset(db: Session, token: str, new: str, confirm: str) -> User:
    reset = find_password_reset(db, token)
    if reset is None:
        raise ServiceError(_("This password reset link has expired or was already used. Ask an admin for a new one."),
                           status=404)
    if new != confirm:
        raise ServiceError(_("The two passwords don't match."))
    user = reset.user
    _set_password(db, user, new)  # also marks this link used
    db.commit()
    return user


def set_suspended(db: Session, admin: User, target: User, suspended: bool, reason: str = "",
                  duration: str = "", remove_content: bool = False) -> None:
    """Suspend someone from the whole site, or lift it. With `remove_content`, all their threads and
    replies are deleted too."""
    require_admin(admin)
    if target.id == admin.id:
        raise ServiceError(_("You cannot suspend yourself."))
    if target.deleted_at is not None:
        raise ServiceError(_("That account was deleted."))
    until = until_from(duration) if suspended else None
    target.suspended, target.suspended_until = suspended, until
    remove_content = remove_content and suspended
    note = f"{reason.strip()} (with their posts)".strip() if remove_content else reason
    modlog(db, "suspend" if suspended else "unsuspend", target.ap_id, admin, None, _with_until(note, until))
    db.commit()
    if remove_content:
        _delete_everything_by(db, admin, target, reason)


def set_silenced(db: Session, admin: User, target: User, silenced: bool, reason: str = "",
                 duration: str = "") -> None:
    """Silence a local user: they can still log in and read, but can't post or send messages."""
    require_admin(admin)
    if target.id == admin.id:
        raise ServiceError(_("You cannot silence yourself."))
    if not target.local:
        raise ServiceError(_("Only local users can be silenced; suspend a remote user instead."))
    until = until_from(duration) if silenced else None
    target.silenced, target.silenced_until = silenced, until
    modlog(db, "silence" if silenced else "unsilence", target.ap_id, admin, None, _with_until(reason, until))
    db.commit()


def set_admin(db: Session, admin: User, target: User, is_admin: bool) -> None:
    require_admin(admin)
    if not target.local:
        raise ServiceError(_("Only local users can be admins."))
    if target.id == admin.id and not is_admin:
        raise ServiceError(_("You cannot remove your own admin role."))
    if target.deleted_at is not None and is_admin:
        raise ServiceError(_("That account was deleted."))
    target.is_admin = is_admin
    modlog(db, "add_admin" if is_admin else "remove_admin", target.ap_id, admin)
    db.commit()


def block_domain(db: Session, admin: User, domain: str, reason: str = "", severity: str = "block") -> None:
    """Block a server (no contact at all), or hold its posts: they're stored but wait in the reports
    queue until a moderator approves them. Calling it again changes the severity."""
    require_admin(admin)
    if severity not in ("block", "hold"):
        raise ServiceError(_("Unknown kind of block."))
    domain = domain.strip().lower().removeprefix("https://").removeprefix("http://").strip("/")
    if not domain or domain == settings.domain.lower():
        raise ServiceError(_("Invalid domain."))
    row = db.scalar(select(InstanceBlock).where(InstanceBlock.domain == domain))
    if row is None:
        db.add(InstanceBlock(domain=domain, reason=reason or None, severity=severity))
    elif row.severity != severity or (reason and reason != row.reason):
        row.severity, row.reason = severity, reason or row.reason
    else:
        db.commit()
        return
    modlog(db, "block_domain" if severity == "block" else "hold_domain", domain, admin, None, reason)
    if severity == "hold":
        db.commit()
        return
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
        raise ServiceError(_("Only local users have uploaded avatars."), 403)
    for old in db.scalars(select(Avatar).where(Avatar.user_id == user.id)).all():
        db.delete(old)
    user.avatar_url = None
    if png is not None:
        avatar = Avatar(user_id=user.id, data=png)
        db.add(avatar)
        db.flush()
        # A new id per upload, so the URL can be cached forever.
        user.avatar_url = f"/avatars/{avatar.id}.png"
    outbound.profile_updated(db, user)
    db.commit()


# ---- mentions & notifications ---------------------------------------------------


def mention_lookup(db: Session):
    """For rendering: "name" / "name@domain" -> that user's profile URL (ActivityPub id), if known.

    Remote users are only matched if this server has already seen them; nothing is fetched.
    """
    cache: dict[str, str | None] = {}
    own = settings.domain.lower()

    def lookup(handle: str) -> str | None:
        key = handle.lower()
        if key not in cache:
            name, _, domain = key.partition("@")
            q = select(User).where(func.lower(User.username) == name)
            if not domain or domain == own:
                q = q.where(User.local.is_(True))
            else:
                q = q.where(User.local.is_(False), func.lower(User.domain) == domain)
            user = db.scalar(q.limit(1))
            cache[key] = user.ap_id if user is not None and not user.is_suspended else None
        return cache[key]

    return lookup


def _quoted_local_user(db: Session, name: str, item_is_local: bool) -> User | None:
    """The local user named in a quote header, if any.

    On our own posts "alice" means our alice; on remote posts only "alice@<our domain>" does.
    """
    name, _, domain = name.strip().lower().partition("@")
    if domain:
        if domain != settings.domain.lower():
            return None
    elif not item_is_local:
        return None
    return db.scalar(select(User).where(User.local.is_(True), User.username == name))


def notify_for(db: Session, item: Thread | Post, *, new: bool) -> int:
    """Create notifications for `item` (local or remote, just created or edited).

    quote > mention > reply: each user gets at most one notification per post, and
    never a second one when the post is edited. Thread subscribers are only told about
    new replies. Returns how many notifications were added (caller commits).
    """
    from .content import mentioned_urls, quoted_names
    from .models import Notification, ThreadSubscription

    if item.deleted:
        return 0
    thread = item if isinstance(item, Thread) else item.thread
    post = item if isinstance(item, Post) else None
    kinds: dict[int, str] = {}

    for name in quoted_names(item.content_html):
        user = _quoted_local_user(db, name, item.local)
        if user is not None:
            kinds.setdefault(user.id, "quote")
    urls_ = mentioned_urls(item.content_html)
    if urls_:
        for user in db.scalars(select(User).where(User.local.is_(True), User.ap_id.in_(urls_))):
            kinds.setdefault(user.id, "mention")
    if new and post is not None:
        for uid in db.scalars(select(ThreadSubscription.user_id).where(ThreadSubscription.thread_id == thread.id)):
            kinds.setdefault(uid, "reply")

    kinds.pop(item.author_id, None)
    if kinds:   # people who ignore the author aren't told
        for uid in db.scalars(select(UserIgnore.user_id).where(UserIgnore.ignored_id == item.author_id,
                                                                UserIgnore.user_id.in_(list(kinds)))):
            kinds.pop(uid, None)
    if not kinds:
        return 0
    same_item = Notification.post_id == post.id if post is not None else Notification.post_id.is_(None)
    already = set(db.scalars(select(Notification.user_id).where(Notification.thread_id == thread.id, same_item)))
    added = 0
    for uid, kind in kinds.items():
        if uid in already:
            continue
        db.add(Notification(user_id=uid, kind=kind, actor_id=item.author_id, thread_id=thread.id,
                            post_id=post.id if post is not None else None))
        added += 1
    return added


def is_subscribed(db: Session, user: User | None, thread: Thread) -> bool:
    from .models import ThreadSubscription
    if user is None:
        return False
    return db.scalar(select(ThreadSubscription.id).where(
        ThreadSubscription.thread_id == thread.id, ThreadSubscription.user_id == user.id)) is not None


def set_thread_subscription(db: Session, user: User, thread: Thread, on: bool) -> None:
    from .models import ThreadSubscription
    if not user.local:
        raise ServiceError(_("Only local users can subscribe to threads."), 403)
    existing = db.scalar(select(ThreadSubscription).where(
        ThreadSubscription.thread_id == thread.id, ThreadSubscription.user_id == user.id))
    if on and existing is None:
        db.add(ThreadSubscription(thread_id=thread.id, user_id=user.id))
    elif not on and existing is not None:
        db.delete(existing)
    db.commit()


def _visible_notifications(user: User, db: Session | None = None):
    """Notifications for `user` whose thread/post still exist (deleted content is hidden), plus
    notices that a post of theirs was rejected."""
    from .models import Notification
    return (select(Notification)
            .join(Thread, Thread.id == Notification.thread_id)
            .outerjoin(Post, Post.id == Notification.post_id)
            .where(Notification.user_id == user.id,
                   *([readable(db, user)] if db is not None else []),
                   or_(Notification.kind == "rejected",
                       Thread.deleted.is_(False) & or_(Notification.post_id.is_(None), Post.deleted.is_(False)))))


def unread_count(db: Session, user: User) -> int:
    from .models import Notification
    q = _visible_notifications(user, db).where(Notification.read.is_(False))
    return db.scalar(select(func.count()).select_from(q.subquery())) or 0


def list_notifications(db: Session, user: User, offset: int, limit: int):
    from .models import Notification
    q = _visible_notifications(user, db).order_by(Notification.created_at.desc(), Notification.id.desc())
    total = db.scalar(select(func.count()).select_from(q.subquery())) or 0
    return db.scalars(q.offset(offset).limit(limit)).all(), total


def mark_all_read(db: Session, user: User) -> None:
    from .models import Notification
    db.execute(update(Notification).where(Notification.user_id == user.id, Notification.read.is_(False))
               .values(read=True))
    db.commit()


MAX_BIO = 5000


def bio_text(user: User) -> str:
    """The Markdown to edit a local user's bio with. Bios saved before the source was kept
    are turned back into Markdown from their HTML."""
    return user.bio_source or html_to_markdown(user.bio)


def update_profile(db: Session, user: User, display_name: str, bio: str) -> None:
    if not user.local:
        raise ServiceError(_("Only local users can edit their profile."), 403)
    user.display_name = display_name.strip()[:255] or None
    bio = bio.replace("\r\n", "\n").strip()[:MAX_BIO]
    if bio != bio_text(user):   # an untouched bio stays exactly as it was
        user.bio_source = bio or None
        user.bio = render_markdown(bio) if bio else None
    outbound.profile_updated(db, user)
    db.commit()


# ---- signatures ---------------------------------------------------------------------

def set_signature(db: Session, user: User, source: str, fmt: str = "markdown") -> None:
    """Save (or with blank text, clear) the signature shown under a local user's posts.
    The length limit is `signature_max_length` in the config; 0 turns signatures off."""
    if not user.local:
        raise ServiceError(_("Only local users have signatures."), 403)
    source = (source or "").replace("\r\n", "\n").strip()
    limit = settings.signature_max_length
    if source and limit == 0:
        raise ServiceError(_("Signatures are turned off on this server."), 403)
    if len(source) > limit:
        raise ServiceError(_("Signatures can be at most %(limit)s characters (yours is %(length)s).", limit=limit, length=len(source)))
    fmt = normalize_format(fmt)
    if source:
        user.signature_source = source
        user.signature_format = None if fmt == "markdown" else fmt
        user.signature_html = render(source, fmt, mention_lookup(db))
    else:
        user.signature_source = user.signature_format = user.signature_html = None
    outbound.profile_updated(db, user)
    db.commit()


# ---- profile activity -----------------------------------------------------------------


def user_activity(db: Session, user: User, offset: int, limit: int,
                  hide_nsfw: bool = False, viewer: User | None = None) -> tuple[list[Thread | Post], int]:
    """A user's threads and replies together, newest first, leaving out deleted ones
    (and replies in deleted threads), and with `hide_nsfw` those in NSFW subforums.
    Returns (one page of items, total count)."""
    from sqlalchemy import literal, union_all

    extra = [in_live_subforum(), readable(db, viewer), *([not_nsfw()] if hide_nsfw else [])]
    threads = (select(literal("t").label("kind"), Thread.id.label("id"), Thread.created_at.label("at"))
               .where(Thread.author_id == user.id, Thread.deleted.is_(False), *extra))
    posts = (select(literal("p").label("kind"), Post.id.label("id"), Post.created_at.label("at"))
             .join(Thread, Thread.id == Post.thread_id)
             .where(Post.author_id == user.id, Post.deleted.is_(False), Thread.deleted.is_(False), *extra))
    both = union_all(threads, posts).subquery()
    total = db.scalar(select(func.count()).select_from(both)) or 0
    rows = db.execute(select(both.c.kind, both.c.id)
                      .order_by(both.c.at.desc(), both.c.kind, both.c.id.desc())
                      .offset(offset).limit(limit)).all()
    t_ids = [i for k, i in rows if k == "t"]
    p_ids = [i for k, i in rows if k == "p"]
    by_key: dict[tuple[str, int], Thread | Post] = {}
    if t_ids:
        by_key.update((("t", t.id), t) for t in db.scalars(select(Thread).where(Thread.id.in_(t_ids))))
    if p_ids:
        by_key.update((("p", p.id), p) for p in db.scalars(select(Post).where(Post.id.in_(p_ids))))
    return [by_key[(k, i)] for k, i in rows if (k, i) in by_key], total


def post_counts(db: Session, user_ids) -> dict[int, int]:
    """Visible threads plus replies for each user, counted the same way as on their profile."""
    from sqlalchemy import union_all

    ids = list(set(user_ids))
    if not ids:
        return {}
    threads = (select(Thread.author_id.label("uid"), func.count().label("n"))
               .where(Thread.author_id.in_(ids), Thread.deleted.is_(False)).group_by(Thread.author_id))
    posts = (select(Post.author_id.label("uid"), func.count().label("n"))
             .join(Thread, Thread.id == Post.thread_id)
             .where(Post.author_id.in_(ids), Post.deleted.is_(False), Thread.deleted.is_(False))
             .group_by(Post.author_id))
    both = union_all(threads, posts).subquery()
    totals = {uid: 0 for uid in ids}
    for uid, n in db.execute(select(both.c.uid, func.sum(both.c.n)).group_by(both.c.uid)).all():
        totals[uid] = int(n or 0)
    return totals


# ---- deleting an account ----------------------------------------------------------------------


def delete_account(db: Session, user: User, password: str, confirm: str, remove_content: bool) -> None:
    """A local user deletes their own account. Everything personal goes: profile, avatar, signature,
    password, addresses, drafts, bookmarks, follows and notifications. With
    `remove_content` their threads, replies and private messages are deleted too; otherwise they stay,
    under their name. Other servers are sent `Delete` of the account (with `removeData` saying which).
    The name stays taken, as other servers remember it."""
    from .models import (Avatar, Bookmark, Draft, Message, Notification, PasswordReset,
                         SubforumModerator, SubforumRead, Subscription, ThreadRead, ThreadSubscription, Upload,
                         UserIgnore)
    if not user.local or user.deleted_at is not None:
        raise ServiceError(_("That account can't be deleted here."), 403)
    if not verify_password(password or "", user.password_hash):
        raise ServiceError(_("That's not your password."), 403)
    if (confirm or "").strip().lower() != user.username:
        raise ServiceError(_("Type your username, %(name)s, to confirm.", name=user.username))
    if user.is_admin:
        others = db.scalar(select(func.count()).select_from(User).where(
            User.local.is_(True), User.is_admin.is_(True), User.id != user.id, User.deleted_at.is_(None))) or 0
        if not others:
            raise ServiceError(_("You're this server's only admin: make someone else an admin first."))

    # Leave remote subforums properly.
    for sub in db.scalars(select(Subscription).where(Subscription.user_id == user.id)).all():
        if not sub.subforum.local:
            outbound.unfollow(db, user, sub.subforum, sub.follow_ap_id)
    if remove_content:
        db.execute(update(Thread).where(Thread.author_id == user.id).values(deleted=True))
        db.execute(update(Post).where(Post.author_id == user.id).values(deleted=True))
        recount_replies(db, Thread.id.in_(select(Post.thread_id).where(Post.author_id == user.id)))
        db.execute(update(Message).where(Message.sender_id == user.id)
                   .values(deleted=True, content_html="", source=None))
        db.execute(delete(Upload).where(Upload.user_id == user.id))
    for model, column in ((Subscription, Subscription.user_id), (ThreadSubscription, ThreadSubscription.user_id),
                          (Draft, Draft.user_id), (Bookmark, Bookmark.user_id), (Notification, Notification.user_id),
                          (PasswordReset, PasswordReset.user_id), (SubforumModerator, SubforumModerator.user_id),
                          (ThreadRead, ThreadRead.user_id), (SubforumRead, SubforumRead.user_id),
                          (UserIgnore, UserIgnore.user_id), (UserIgnore, UserIgnore.ignored_id),
                          (Avatar, Avatar.user_id)):
        db.execute(delete(model).where(column == user.id))
    user.display_name = user.bio = user.bio_source = user.avatar_url = None
    user.signature_source = user.signature_format = user.signature_html = None
    user.password_hash = None
    user.registration_ip = user.last_ip = None
    user.is_admin = False
    user.session_version = (user.session_version or 0) + 1     # logs out every session
    user.suspended, user.suspended_until = True, None
    user.deleted_at = utcnow()
    modlog(db, "account_deleted", user.ap_id, user, reason="with their posts" if remove_content else None)
    db.commit()
    outbound.account_deleted(db, user, remove_content)
    db.commit()


# ---- bans by network address ---------------------------------------------------------------


def _network(text: str):
    import ipaddress
    try:
        return ipaddress.ip_network((text or "").strip(), strict=False)
    except ValueError:
        raise ServiceError(_("That isn't an IP address or range (like 203.0.113.7 or 203.0.113.0/24).")) from None


def ip_ban_for(db: Session, address: str | None):
    """The ban covering `address` that's still in force, if there is one."""
    import ipaddress
    from .models import IPBan
    try:
        ip = ipaddress.ip_address((address or "").strip())
    except ValueError:
        return None
    for ban in db.scalars(select(IPBan)):
        if not ban.active:
            continue
        try:
            if ip in ipaddress.ip_network(ban.network, strict=False):
                return ban
        except (ValueError, TypeError):
            continue
    return None


def ban_ip(db: Session, admin: User, network: str, reason: str = "", duration: str = "",
           own_address: str | None = None):
    import ipaddress
    from .models import IPBan
    if not (admin.local and admin.is_admin):
        raise ServiceError(_("Admins only."), 403)
    net = _network(network)
    if net.num_addresses > (2 ** 16 if net.version == 4 else 2 ** 80):
        raise ServiceError(_("That range is too wide (at most /16 for IPv4 and /48 for IPv6)."))
    try:
        if own_address and ipaddress.ip_address(own_address) in net:
            raise ServiceError(_("That would ban your own address."))
    except ValueError:
        pass
    reason = _clean_text(reason, 255, _("Reason"), required=False)
    ban = db.scalar(select(IPBan).where(IPBan.network == str(net)))
    if ban is None:
        ban = IPBan(network=str(net))
        db.add(ban)
    ban.reason, ban.created_by_id, ban.created_at, ban.expires_at = reason or None, admin.id, utcnow(), until_from(duration)
    modlog(db, "ip_ban", str(net), admin, reason=" ".join(filter(None, [reason, _until_text(ban.expires_at)])))
    db.commit()
    return ban


def unban_ip(db: Session, admin: User, ban_id: int) -> None:
    from .models import IPBan
    if not (admin.local and admin.is_admin):
        raise ServiceError(_("Admins only."), 403)
    ban = db.get(IPBan, ban_id)
    if ban is not None:
        modlog(db, "ip_unban", ban.network, admin)
        db.delete(ban)
        db.commit()


def ip_bans(db: Session):
    from .models import IPBan
    return db.scalars(select(IPBan).order_by(IPBan.created_at.desc())).all()


def note_address(db: Session, user: User, address: str | None, registering: bool = False) -> None:
    """Remember the address a local user signed up from or last used."""
    if not address or address == "unknown" or not user.local:
        return
    address = address[:45]
    if registering and not user.registration_ip:
        user.registration_ip = address
    if user.last_ip != address:
        user.last_ip = address
        db.commit()


# ---- private messages -----------------------------------------------------------------
#
# A conversation has two or more members, local or remote. Each member has a place in it:
# messages up to `last_read_id` are read, those up to `cleared_id` they deleted from their view.
# Messages to remote members go out as ActivityPub (see outbound.message_sent).

MAX_MESSAGE = 20_000
MAX_PARTICIPANTS = 20   # including the sender


def message_path(conv, user: User) -> str:
    """Where `user` reads a conversation: /messages/<handle> for two people, else /messages/c/<id>."""
    others = conv.others(user)
    if len(others) == 1:
        other = others[0]
        return f"/messages/{other.username if other.local else other.handle}"
    return f"/messages/c/{conv.id}"


def check_can_message(sender: User, recipients, db: Session | None = None) -> None:
    """Refuse (ServiceError) if `sender` can't start or write in a conversation with `recipients`
    (one user or several)."""
    recipients = [recipients] if isinstance(recipients, User) else list(recipients)
    if not sender.local:
        raise ServiceError(_("Only local users can send messages."), 403)
    if sender.is_suspended:
        raise ServiceError(_("Your account is suspended."), 403)
    _check_not_silenced(sender)
    if not recipients:
        raise ServiceError(_("Choose who to send it to."))
    if len(recipients) + 1 > MAX_PARTICIPANTS:
        raise ServiceError(_("A conversation can have up to %(max)s people.", max=MAX_PARTICIPANTS))
    for r in recipients:
        if r.id == sender.id:
            if len(recipients) == 1:
                raise ServiceError(_("You can't send a message to yourself."))
            continue
        if r.is_suspended:
            raise ServiceError(_("%(name)s's account is suspended.", name=r.username))
        if not r.local:
            if not r.delivery_inbox:
                raise ServiceError(_("Messages can't be delivered to %(name)s.", name=r.handle))
            if r.chat_messages and len(recipients) > 1:
                raise ServiceError(_("%(name)s is on a server (like Lemmy) where private messages are one to "
                                     "one: message them on their own.", name=r.handle))
        if db is not None and is_ignoring(db, r, sender):
            raise ServiceError(_("%(name)s isn't accepting messages from you.", name=r.username), 403)


def find_conversation(db: Session, people) -> "Conversation | None":
    """The conversation whose members are exactly `people` (the most recent, if more than one)."""
    from .models import Conversation, ConversationMember
    ids = sorted({u.id for u in people})
    if not ids:
        return None
    candidates = select(ConversationMember.conversation_id).where(ConversationMember.user_id == ids[0])
    for conv in db.scalars(select(Conversation).where(Conversation.id.in_(candidates))
                           .order_by(Conversation.last_message_at.desc())):
        if sorted(m.user_id for m in conv.members) == ids:
            return conv
    return None


def start_conversation(db: Session, people, ap_id: str | None = None):
    from .models import Conversation, ConversationMember
    conv = Conversation(ap_id=ap_id)
    conv.members = [ConversationMember(user_id=u.id, user=u) for u in {u.id: u for u in people}.values()]
    db.add(conv)
    db.flush()
    return conv


def _add_message(db: Session, conv, sender: User, html: str, **fields):
    from .models import Message
    msg = Message(conversation_id=conv.id, sender_id=sender.id, content_html=html, **fields)
    db.add(msg)
    db.flush()
    if msg.ap_id is None:
        msg.ap_id = urls.message(msg.id)
    conv.last_message_at = max(conv.last_message_at or msg.created_at, msg.created_at or utcnow())
    member = conv.member(sender)
    if member is not None:
        member.last_read_id = max(member.last_read_id or 0, msg.id)
    return msg


def send_message(db: Session, sender: User, to, body: str, fmt: str = "markdown"):
    """Send a message. `to` is a conversation `sender` is in, or the people to send it to (an existing
    conversation with exactly them is reused)."""
    from .models import Conversation
    if isinstance(to, Conversation):
        conv, recipients = to, to.others(sender)
        if conv.member(sender) is None:
            raise ServiceError(_("You're not in that conversation."), 403)
    else:
        recipients = [to] if isinstance(to, User) else list({u.id: u for u in to}.values())
        conv = None
    check_can_message(sender, recipients, db)
    body = _clean_text(body, MAX_MESSAGE, _("Message"))
    if not is_staff(db, sender):
        _check_blocked(body)
    fmt = normalize_format(fmt)
    if conv is None:
        people = [sender, *recipients]
        conv = find_conversation(db, people) or start_conversation(db, people)
    msg = _add_message(db, conv, sender, render(body, fmt, mention_lookup(db)), source=body,
                       source_format=None if fmt == "markdown" else fmt, created_at=utcnow())
    sender.post_format = fmt
    db.commit()
    outbound.message_sent(db, msg)
    db.commit()
    return msg


def list_conversations(db: Session, user: User) -> list[dict]:
    """`user`'s conversations with something left to show, most recent first:
    {"conv": Conversation, "others": [User], "last": Message, "unread": int, "path": str}."""
    from sqlalchemy import case
    from .models import Conversation, ConversationMember, Message
    rows = db.execute(
        select(ConversationMember.conversation_id, func.max(Message.id),
               func.sum(case(((Message.sender_id != user.id) & (Message.id > ConversationMember.last_read_id)
                              & Message.deleted.is_(False), 1), else_=0)))
        .join(Message, (Message.conversation_id == ConversationMember.conversation_id)
              & (Message.id > ConversationMember.cleared_id))
        .where(ConversationMember.user_id == user.id)
        .group_by(ConversationMember.conversation_id).order_by(func.max(Message.id).desc())
    ).all()
    if not rows:
        return []
    convs = {c.id: c for c in db.scalars(select(Conversation).where(Conversation.id.in_([r[0] for r in rows])))}
    msgs = {m.id: m for m in db.scalars(select(Message).where(Message.id.in_([r[1] for r in rows])))}
    return [{"conv": convs[c], "others": convs[c].others(user), "last": msgs[m], "unread": int(n or 0),
             "path": message_path(convs[c], user)} for c, m, n in rows]


def conversation_messages(db: Session, user: User, conv, offset: int, limit: int):
    """The messages `user` can see in `conv`, oldest first, as (page, total)."""
    from .models import Message
    member = conv.member(user)
    q = select(Message).where(Message.conversation_id == conv.id, Message.id > (member.cleared_id if member else 0))
    total = db.scalar(select(func.count()).select_from(q.subquery())) or 0
    items = db.scalars(q.order_by(Message.created_at, Message.id).offset(offset).limit(limit)).all()
    return items, total


def mark_conversation_read(db: Session, user: User, conv) -> None:
    from .models import Message
    member = conv.member(user)
    last = db.scalar(select(func.max(Message.id)).where(Message.conversation_id == conv.id)) or 0
    if member is not None and member.last_read_id < last:
        member.last_read_id = last
        db.commit()


def read_by_all(conv, user: User, msg) -> bool | None:
    """Whether everyone else has read `msg`; None when some of them are on other servers (we can't know)."""
    others = [m for m in conv.members if m.user_id != user.id]
    if any(not m.user.local for m in others):
        return None
    return all(m.last_read_id >= msg.id for m in others)


def delete_conversation(db: Session, user: User, conv) -> None:
    """Hide a conversation's messages so far from `user`'s view only; the others keep theirs.
    New messages bring it back."""
    from .models import Message
    member = conv.member(user)
    if member is None:
        return
    last = db.scalar(select(func.max(Message.id)).where(Message.conversation_id == conv.id)) or 0
    member.cleared_id = member.last_read_id = max(member.last_read_id, last)
    db.commit()


def unread_message_count(db: Session, user: User) -> int:
    from .models import ConversationMember, Message
    return db.scalar(
        select(func.count()).select_from(Message)
        .join(ConversationMember, ConversationMember.conversation_id == Message.conversation_id)
        .where(ConversationMember.user_id == user.id, Message.sender_id != user.id, Message.deleted.is_(False),
               Message.id > ConversationMember.last_read_id, Message.id > ConversationMember.cleared_id)) or 0


def receive_message(db: Session, sender: User, recipients: list[User], html: str, *, ap_id: str,
                    published, source: str | None = None, reply_to: str | None = None,
                    context: str | None = None):
    """Store a private message from another server. `recipients` are everyone it's addressed to,
    local and remote. Returns the message, or None if nobody here takes it."""
    from .models import Conversation, Message
    local = [u for u in recipients if u.local and u.id != sender.id and not u.is_suspended
             and not is_ignoring(db, u, sender)]
    if not local or sender.is_suspended:
        return None
    if filters.first_match(settings.blocked_words, html):
        logging.getLogger("fedibbs").info("Dropped a private message from %s: it contains a filtered word",
                                          sender.handle)
        return None
    people = {u.id: u for u in [sender, *recipients] if not (u.local and u not in local)}
    conv = None
    if reply_to:
        parent = db.scalar(select(Message).where(Message.ap_id == reply_to))
        if parent is not None and parent.conversation.member(sender) is not None:
            conv = parent.conversation
    if conv is None and context:
        found = db.scalar(select(Conversation).where(Conversation.ap_id == context))
        if found is not None and found.member(sender) is not None:
            conv = found
    if conv is None:
        conv = find_conversation(db, people.values())
    if conv is None:
        taken = context and db.scalar(select(Conversation.id).where(Conversation.ap_id == context))
        conv = start_conversation(db, people.values(), ap_id=context if context and not taken else None)
    else:
        from .models import ConversationMember
        have = {m.user_id for m in conv.members}
        for u in people.values():
            if u.id not in have and len(conv.members) < MAX_PARTICIPANTS:
                conv.members.append(ConversationMember(user_id=u.id, user=u))
        db.flush()
    return _add_message(db, conv, sender, html, ap_id=ap_id, source=source, created_at=published)


# ---- drafts ---------------------------------------------------------------------------

MAX_DRAFTS = 100


def draft_key(kind: str, target_id: int) -> str:
    assert kind in ("thread", "reply", "message", "conversation")
    return f"{kind}:{target_id}"


def get_draft(db: Session, user: User, key: str):
    from .models import Draft
    return db.scalar(select(Draft).where(Draft.user_id == user.id, Draft.key == key))


def save_draft(db: Session, user: User, key: str, body: str, fmt: str = "markdown", title: str | None = None):
    """Save (replacing any earlier one) the draft for `key`. Blank drafts are just discarded."""
    from .models import Draft
    body = (body or "").replace("\r\n", "\n")
    title = (title or "").strip() or None
    if not body.strip() and not title:
        delete_draft(db, user, key)
        raise ServiceError(_("There's nothing to save yet."))
    if len(body) > MAX_BODY:
        raise ServiceError(_("Drafts can be at most %(max)s characters.", max=MAX_BODY))
    draft = get_draft(db, user, key)
    if draft is None:
        count = db.scalar(select(func.count()).select_from(Draft).where(Draft.user_id == user.id))
        if count >= MAX_DRAFTS:
            raise ServiceError(_("You already have %(max)s saved drafts. Post or discard some first.", max=MAX_DRAFTS))
        draft = Draft(user_id=user.id, key=key)
        db.add(draft)
    draft.body = body
    draft.title = title[:MAX_TITLE] if title else None
    draft.format = normalize_format(fmt)
    draft.updated_at = utcnow()
    db.commit()
    return draft


def delete_draft(db: Session, user: User, key: str) -> None:
    from .models import Draft
    db.execute(delete(Draft).where(Draft.user_id == user.id, Draft.key == key))
    db.commit()


def list_drafts(db: Session, user: User) -> list:
    from .models import Draft
    return db.scalars(select(Draft).where(Draft.user_id == user.id).order_by(Draft.updated_at.desc())).all()


def draft_count(db: Session, user: User) -> int:
    from .models import Draft
    return db.scalar(select(func.count()).select_from(Draft).where(Draft.user_id == user.id)) or 0


# ---- thread lists ----------------------------------------------------------------------------


def last_replies(db: Session, threads) -> dict[int, Post]:
    """The newest visible reply in each of `threads`, keyed by thread id (threads with none are left out)."""
    ids = [t.id for t in threads]
    if not ids:
        return {}
    rank = func.row_number().over(partition_by=Post.thread_id,
                                  order_by=(Post.created_at.desc(), Post.id.desc())).label("rank")
    newest = (select(Post.id, rank)
              .where(Post.thread_id.in_(ids), Post.deleted.is_(False))
              .subquery())
    posts = db.scalars(select(Post).join(newest, newest.c.id == Post.id).where(newest.c.rank == 1)).all()
    return {p.thread_id: p for p in posts}


# ---- likes -----------------------------------------------------------------------------------


def _like_filter(item: Thread | Post):
    return Like.thread_id == item.id if isinstance(item, Thread) else Like.post_id == item.id


def _thread_of(item: Thread | Post) -> Thread:
    return item if isinstance(item, Thread) else item.thread


def check_can_like(db: Session, user: User, item: Thread | Post) -> None:
    thread = _thread_of(item)
    if user.is_suspended:
        raise ServiceError(_("Your account is suspended."), 403)
    if item.deleted or thread.deleted:
        raise ServiceError(_("That post was deleted."), 404)
    if item.author_id == user.id:
        raise ServiceError(_("You can't like your own posts."), 400)
    if is_banned(db, user, thread.subforum):
        raise ServiceError(_("You are banned from this subforum."), 403)


def find_like(db: Session, user: User, item: Thread | Post) -> Like | None:
    return db.scalar(select(Like).where(Like.user_id == user.id, _like_filter(item)))


def record_like(db: Session, user: User, item: Thread | Post, ap_id: str | None = None) -> Like | None:
    """Store a like (no checks, no federation). Returns None if `user` already liked `item`."""
    if find_like(db, user, item) is not None:
        return None
    like = Like(user_id=user.id, thread_id=item.id if isinstance(item, Thread) else None,
                post_id=item.id if isinstance(item, Post) else None)
    if ap_id:
        like.ap_id = ap_id
    db.add(like)
    db.flush()
    return like


def like(db: Session, user: User, item: Thread | Post) -> None:
    """A local user likes someone else's post (idempotent)."""
    check_can_like(db, user, item)
    row = record_like(db, user, item)
    if row is None:
        db.commit()
        return
    row.ap_id = urls.activity("like")
    db.flush()
    outbound.liked(db, user, item, row.ap_id, True)
    db.commit()


def unlike(db: Session, user: User, item: Thread | Post) -> None:
    row = find_like(db, user, item)
    if row is None:
        return
    like_id = row.ap_id
    db.delete(row)
    db.flush()
    outbound.liked(db, user, item, like_id, False)
    db.commit()


def like_summary(db: Session, viewer: User | None, threads=(), posts=()) -> tuple[dict[str, list[str]], set[str]]:
    """Who liked each of these items, and which of them `viewer` liked.

    Keys are "t<id>" for a thread's opening post and "p<id>" for replies; values are likers' names.
    """
    t_ids = [t.id for t in threads]
    p_ids = [p.id for p in posts]
    conds = []
    if t_ids:
        conds.append(Like.thread_id.in_(t_ids))
    if p_ids:
        conds.append(Like.post_id.in_(p_ids))
    if not conds:
        return {}, set()
    likers: dict[str, list[str]] = {}
    mine: set[str] = set()
    rows = db.execute(select(Like, User).join(User, User.id == Like.user_id)
                      .where(or_(*conds)).order_by(Like.created_at, Like.id)).all()
    for row, liker in rows:
        key = f"t{row.thread_id}" if row.thread_id else f"p{row.post_id}"
        likers.setdefault(key, []).append(liker.name)
        if viewer is not None and liker.id == viewer.id:
            mine.add(key)
    return likers, mine


def likes_received(db: Session, user_ids) -> dict[int, int]:
    """Likes on each user's visible threads and replies, as far as this server knows."""
    ids = list(set(user_ids))
    if not ids:
        return {}
    on_threads = (select(Thread.author_id.label("uid"), func.count(Like.id).label("n"))
                  .join(Like, Like.thread_id == Thread.id)
                  .where(Thread.author_id.in_(ids), Thread.deleted.is_(False)).group_by(Thread.author_id))
    on_posts = (select(Post.author_id.label("uid"), func.count(Like.id).label("n"))
                .join(Like, Like.post_id == Post.id)
                .where(Post.author_id.in_(ids), Post.deleted.is_(False)).group_by(Post.author_id))
    both = on_threads.union_all(on_posts).subquery()
    totals = {uid: 0 for uid in ids}
    for uid, n in db.execute(select(both.c.uid, func.sum(both.c.n)).group_by(both.c.uid)).all():
        totals[uid] = int(n or 0)
    return totals


# ---- categories on the front page ----------------------------------------------------
# Admins group this server's subforums under headings. Only the front page uses them; nothing
# federates. Subforums without a category come last, under "Other" (or with no heading at all
# when there are no categories).

MAX_CATEGORY_NAME = 100


def categories(db: Session) -> list[Category]:
    return list(db.scalars(select(Category).order_by(Category.position, Category.id)))


def _category_name(name: str) -> str:
    name = " ".join(name.split())
    if not name:
        raise ServiceError(_("Give the category a name."))
    if len(name) > MAX_CATEGORY_NAME:
        raise ServiceError(_("Category names can be up to %(max)s characters.", max=MAX_CATEGORY_NAME))
    return name


def create_category(db: Session, admin: User, name: str) -> Category:
    require_admin(admin)
    last = db.scalar(select(func.max(Category.position))) or 0
    cat = Category(name=_category_name(name), position=last + 1)
    db.add(cat)
    db.commit()
    return cat


def rename_category(db: Session, admin: User, cat: Category, name: str) -> None:
    require_admin(admin)
    cat.name = _category_name(name)
    db.commit()


def delete_category(db: Session, admin: User, cat: Category) -> None:
    """Delete a heading. Its subforums move to the uncategorized group (they aren't deleted)."""
    require_admin(admin)
    end = _next_position(db, None)
    for i, sf in enumerate(_group(db, cat.id)):
        sf.category = None
        sf.position = end + i
    db.execute(update(Subforum).where(Subforum.category_id == cat.id).values(category_id=None))
    db.delete(cat)
    db.commit()


def _swap(items: list, item, direction: str) -> None:
    """Renumber `items` 1..n in their current order, then swap `item` with its neighbour."""
    i = items.index(item)
    j = i - 1 if direction == "up" else i + 1
    if 0 <= j < len(items):
        items[i], items[j] = items[j], items[i]
    for n, it in enumerate(items, 1):
        it.position = n


def move_category(db: Session, admin: User, cat: Category, direction: str) -> None:
    require_admin(admin)
    _swap(categories(db), cat, direction)
    db.commit()


def _siblings_cond(category_id: int | None, parent_id: int | None):
    """Subforums ordered together: those inside `parent_id`, or the top-level ones in a category."""
    if parent_id is not None:
        return Subforum.parent_id == parent_id
    return and_(Subforum.parent_id.is_(None),
                Subforum.category_id.is_(None) if category_id is None else Subforum.category_id == category_id)


def _group(db: Session, category_id: int | None, parent_id: int | None = None) -> list[Subforum]:
    return list(db.scalars(select(Subforum).where(Subforum.local.is_(True), _siblings_cond(category_id, parent_id))
                           .order_by(Subforum.position, Subforum.name)))


def _next_position(db: Session, category_id: int | None, parent_id: int | None = None) -> int:
    return (db.scalar(select(func.max(Subforum.position)).where(
        Subforum.local.is_(True), _siblings_cond(category_id, parent_id))) or 0) + 1


def set_subforum_category(db: Session, admin: User, sf: Subforum, cat: Category | None) -> None:
    """Put a local subforum under `cat` (None = uncategorized), at the end of that group."""
    require_admin(admin)
    if not sf.local:
        raise ServiceError(_("Only this server's subforums go on the front page."))
    if (cat.id if cat else None) == sf.category_id and sf.parent_id is None:
        return
    sf.position = _next_position(db, cat.id if cat else None)
    sf.category = cat
    sf.parent_id = None              # a category is for the front page: take it out of its parent
    db.commit()


def move_subforum(db: Session, admin: User, sf: Subforum, direction: str) -> None:
    """Move a local subforum up or down within its category."""
    require_admin(admin)
    if not sf.local:
        raise ServiceError(_("Only this server's subforums go on the front page."))
    _swap(_group(db, sf.category_id, sf.parent_id), sf, direction)
    db.commit()


def front_page_groups(db: Session, viewer: User | None = None) -> list[tuple[Category | None, list[Subforum]]]:
    """This server's subforums grouped for the front page: each category in order (empty ones
    left out), then the uncategorized ones (category None)."""
    local = db.scalars(select(Subforum).where(Subforum.local.is_(True), Subforum.deleted.is_(False))
                       .order_by(Subforum.position, Subforum.name)).all()
    by_cat: dict[int | None, list[Subforum]] = {}
    hidden = hidden_subforum_ids(db, viewer)
    for sf in local:
        if live_parent(sf) is None and sf.id not in hidden:   # ones inside another are shown there instead
            by_cat.setdefault(sf.category_id, []).append(sf)
    groups = [(cat, by_cat[cat.id]) for cat in categories(db) if cat.id in by_cat]
    if None in by_cat:
        groups.append((None, by_cat[None]))
    return groups


# ---- remote subforums on the front page -------------------------------------------------------


def set_on_front_page(db: Session, admin: User, sf: Subforum, on: bool) -> None:
    """Show (or stop showing) a remote subforum on the front page. Showing it also follows it from
    the admin's account, if nobody here does yet, so its new threads keep arriving."""
    require_admin(admin)
    if sf.local:
        raise ServiceError(_("This server's own subforums are always on the front page."))
    if on and sf.deleted:
        raise ServiceError(_("This subforum was deleted."))
    sf.on_front_page = on
    db.commit()
    if on and not db.scalar(select(Subscription.id).where(Subscription.subforum_id == sf.id)):
        subscribe(db, admin, sf)


def front_page_remote(db: Session, show_nsfw: bool) -> list[Subforum]:
    q = select(Subforum).where(Subforum.on_front_page.is_(True), Subforum.local.is_(False),
                               Subforum.deleted.is_(False))
    if not show_nsfw:
        q = q.where(Subforum.nsfw.is_(False))
    return list(db.scalars(q.order_by(func.lower(Subforum.title), Subforum.name)))


# ---- user groups -----------------------------------------------------------------------------
# Admins put local users in named groups. A group can show as a badge on its members' posts, and
# subforums can be limited to groups: who starts threads ("post"), who replies ("reply"), and, for
# subforums that aren't public, who reads them ("read"). Moderators and admins are never limited.

MAX_GROUP_NAME = 40
GROUP_RULE_KINDS = ("post", "reply", "read")


def user_groups(db: Session) -> list[UserGroup]:
    return list(db.scalars(select(UserGroup).order_by(UserGroup.position, UserGroup.id)))


def _group_name(db: Session, name: str, group: UserGroup | None = None) -> str:
    name = " ".join(name.split())
    if not name:
        raise ServiceError(_("Give the group a name."))
    if len(name) > MAX_GROUP_NAME:
        raise ServiceError(_("Group names can be up to %(max)s characters.", max=MAX_GROUP_NAME))
    if any(g.name.lower() == name.lower() and g is not group for g in user_groups(db)):
        raise ServiceError(_("There's already a group called %(name)s.", name=name))
    return name


def create_group(db: Session, admin: User, name: str, colour: str = "grey", show_badge: bool = True) -> UserGroup:
    require_admin(admin)
    g = UserGroup(name=_group_name(db, name), colour=colour if colour in TAG_COLOURS else "grey",
                  show_badge=show_badge, position=(db.scalar(select(func.max(UserGroup.position))) or 0) + 1)
    db.add(g)
    db.commit()
    return g


def update_group(db: Session, admin: User, group: UserGroup, name: str, colour: str, show_badge: bool) -> None:
    require_admin(admin)
    group.name = _group_name(db, name, group)
    group.colour = colour if colour in TAG_COLOURS else group.colour
    group.show_badge = show_badge
    db.commit()


def delete_group(db: Session, admin: User, group: UserGroup) -> None:
    """Delete a group. Subforum rules naming it lose it; a rule left with no groups lifts its limit,
    except reading, which then falls back to moderators only (a private forum never opens up)."""
    require_admin(admin)
    db.execute(delete(UserGroupMember).where(UserGroupMember.group_id == group.id))
    db.execute(delete(SubforumGroupRule).where(SubforumGroupRule.group_id == group.id))
    db.delete(group)
    db.commit()


def move_group(db: Session, admin: User, group: UserGroup, direction: str) -> None:
    require_admin(admin)
    _swap(user_groups(db), group, direction)
    db.commit()


def group_members(db: Session, group: UserGroup) -> list[User]:
    return list(db.scalars(select(User).join(UserGroupMember, UserGroupMember.user_id == User.id)
                           .where(UserGroupMember.group_id == group.id).order_by(User.username)))


def add_group_members(db: Session, admin: User, group: UserGroup, names: str) -> tuple[list[User], list[str]]:
    """Add the local users named in `names` (separated by spaces or commas). Returns who was added
    and the names that aren't local users."""
    require_admin(admin)
    added, unknown = [], []
    for raw in names.replace(",", " ").split():
        name = raw.strip().lstrip("@").split("@")[0].lower()
        u = db.scalar(select(User).where(User.local.is_(True), User.username == name,
                                         User.deleted_at.is_(None)))
        if u is None:
            unknown.append(raw)
            continue
        if db.scalar(select(UserGroupMember.id).where(UserGroupMember.group_id == group.id,
                                                      UserGroupMember.user_id == u.id)) is None:
            db.add(UserGroupMember(group_id=group.id, user_id=u.id))
            added.append(u)
    db.commit()
    return added, unknown


def remove_group_member(db: Session, admin: User, group: UserGroup, member: User) -> None:
    require_admin(admin)
    db.execute(delete(UserGroupMember).where(UserGroupMember.group_id == group.id,
                                             UserGroupMember.user_id == member.id))
    db.commit()


def group_ids_of(db: Session, user: User | None) -> set[int]:
    if user is None or not user.local:
        return set()
    return set(db.scalars(select(UserGroupMember.group_id).where(UserGroupMember.user_id == user.id)))


def rule_groups(db: Session, sf: Subforum, kind: str) -> list[UserGroup]:
    return list(db.scalars(select(UserGroup).join(SubforumGroupRule, SubforumGroupRule.group_id == UserGroup.id)
                           .where(SubforumGroupRule.subforum_id == sf.id, SubforumGroupRule.kind == kind)
                           .order_by(UserGroup.position, UserGroup.id)))


def set_rule_groups(db: Session, actor: User, sf: Subforum, kind: str, group_ids) -> None:
    """Limit `kind` ("post", "reply"; "read" is set with the subforum's visibility) to these groups."""
    require_moderator(db, actor, sf)
    if kind not in GROUP_RULE_KINDS:
        raise ServiceError(_("Unknown rule."))
    wanted = {g.id for g in user_groups(db) if g.id in {int(i) for i in group_ids}}
    db.execute(delete(SubforumGroupRule).where(SubforumGroupRule.subforum_id == sf.id,
                                               SubforumGroupRule.kind == kind))
    for gid in wanted:
        db.add(SubforumGroupRule(subforum_id=sf.id, group_id=gid, kind=kind))
    db.commit()


def _check_group_rule(db: Session, user: User, sf: Subforum, kind: str) -> None:
    groups = rule_groups(db, sf, kind) if sf.local else []
    if not groups or is_moderator(db, user, sf):
        return
    if group_ids_of(db, user) & {g.id for g in groups}:
        return
    names = ", ".join(g.name for g in groups)
    raise ServiceError(_("Only members of %(names)s can start threads here.", names=names) if kind == "post"
                       else _("Only members of %(names)s can reply here.", names=names), 403)


# ---- who can read a subforum ------------------------------------------------------------------
# Only public subforums federate. The others stay on this server and say who can read them; a
# subforum inside another can be read only by those who can read every subforum it's inside.

VISIBILITIES = {
    "public": N_("Public: anyone can read it, and it federates with other servers"),
    "local": N_("This server only: anyone can read it here, but it isn't sent to other servers"),
    "members": N_("Members only: logged-in members of this server"),
    "groups": N_("Some groups only: members of the groups you choose"),
}


class _Reader:
    """What decides what one person can read, looked up once."""

    def __init__(self, db: Session, user: User | None):
        self.user = user if user is not None and user.local and not user.is_suspended else None
        self.admin = bool(self.user and self.user.is_admin)
        self.mod_ids = set(db.scalars(select(SubforumModerator.subforum_id)
                                      .where(SubforumModerator.user_id == self.user.id))) if self.user else set()
        self.group_ids = group_ids_of(db, self.user)
        self._db = db
        self._read_rules: dict[int, set[int]] | None = None

    def read_rules(self) -> dict[int, set[int]]:
        if self._read_rules is None:
            self._read_rules = {}
            for sid, gid in self._db.execute(select(SubforumGroupRule.subforum_id, SubforumGroupRule.group_id)
                                             .where(SubforumGroupRule.kind == "read")):
                self._read_rules.setdefault(sid, set()).add(gid)
        return self._read_rules

    def one(self, sf: Subforum) -> bool:
        """This subforum alone (not what it's inside)."""
        if not sf.local or sf.visibility in ("public", "local") or self.admin or sf.id in self.mod_ids:
            return True
        if sf.visibility == "members":
            return self.user is not None
        return bool(self.group_ids & self.read_rules().get(sf.id, set()))

    def can(self, sf: Subforum) -> bool:
        return self.one(sf) and all(self.one(p) for p in subforum_trail(sf))


def can_read_subforum(db: Session, user: User | None, sf: Subforum | None) -> bool:
    return sf is None or _Reader(db, user).can(sf)


def federates(sf: Subforum) -> bool:
    """Whether the subforum, and what's in it, goes to other servers."""
    if not sf.local:
        return True
    return sf.visibility == "public" and all(p.visibility == "public" for p in subforum_trail(sf))


def hidden_subforum_ids(db: Session, user: User | None) -> set[int]:
    """Ids of the local subforums this person can't read (empty when every subforum is public)."""
    if db.scalar(select(Subforum.id).where(Subforum.local.is_(True), Subforum.visibility != "public").limit(1)) is None:
        return set()
    reader = _Reader(db, user)
    if reader.admin:
        return set()
    return {sf.id for sf in db.scalars(select(Subforum).where(Subforum.local.is_(True))) if not reader.can(sf)}


def private_subforum_ids(db: Session) -> set[int]:
    """Ids of the local subforums that don't federate."""
    if db.scalar(select(Subforum.id).where(Subforum.local.is_(True), Subforum.visibility != "public").limit(1)) is None:
        return set()
    return {sf.id for sf in db.scalars(select(Subforum).where(Subforum.local.is_(True))) if not federates(sf)}


def set_visibility(db: Session, admin: User, sf: Subforum, visibility: str, read_group_ids=()) -> None:
    """Admins: who can read a local subforum (and the groups, for "groups")."""
    require_admin(admin)
    if not sf.local:
        raise ServiceError(_("Only this server's subforums can be made private."))
    if visibility not in VISIBILITIES:
        raise ServiceError(_("Choose who can read it."))
    wanted = {g.id for g in user_groups(db) if g.id in {int(i) for i in read_group_ids}}
    if visibility == "groups" and not wanted:
        raise ServiceError(_("Choose at least one group that can read it."))
    sf.visibility = visibility
    db.execute(delete(SubforumGroupRule).where(SubforumGroupRule.subforum_id == sf.id,
                                               SubforumGroupRule.kind == "read"))
    if visibility == "groups":
        for gid in wanted:
            db.add(SubforumGroupRule(subforum_id=sf.id, group_id=gid, kind="read"))
    db.commit()


# ---- thread tags -----------------------------------------------------------------------------
# A subforum's moderators offer a short list of tags; each thread can carry one, shown before its
# title and usable as a filter. Only this server sees them (other servers get the plain title).

TAG_COLOURS = {"grey": N_("Grey"), "blue": N_("Blue"), "green": N_("Green"), "amber": N_("Amber"), "red": N_("Red"),
               "purple": N_("Purple"), "teal": N_("Teal"), "pink": N_("Pink")}
MAX_TAGS = 20
MAX_OPEN_TAGS = 100      # when members add tags too
MAX_TAG_NAME = 32


def subforum_tags(db: Session, sf: Subforum) -> list[SubforumTag]:
    return list(db.scalars(select(SubforumTag).where(SubforumTag.subforum_id == sf.id)
                           .order_by(SubforumTag.position, SubforumTag.id)))


def _tag_name(db: Session, sf: Subforum, name: str, tag: SubforumTag | None = None) -> str:
    name = " ".join(name.split())
    if not name:
        raise ServiceError(_("Give the tag a name."))
    if len(name) > MAX_TAG_NAME:
        raise ServiceError(_("Tags can be up to %(max)s characters.", max=MAX_TAG_NAME))
    if any(t.name.lower() == name.lower() and t is not tag for t in subforum_tags(db, sf)):
        raise ServiceError(_("There's already a tag called %(name)s.", name=name))
    return name


def _tag_limit(sf: Subforum) -> int:
    return MAX_OPEN_TAGS if sf.open_tags else MAX_TAGS


def tag_choices(db: Session, user: User | None, sf: Subforum, current_id: int | None = None) -> list[SubforumTag]:
    """The tags `user` can pick here: all of them for moderators, else those that aren't
    moderators-only (plus the thread's current one, so it shows as chosen)."""
    tags = subforum_tags(db, sf)
    if user is not None and is_moderator(db, user, sf):
        return tags
    return [t for t in tags if not t.mod_only or t.id == current_id]


def add_tag(db: Session, actor: User, sf: Subforum, name: str, colour: str = "grey",
            mod_only: bool = False) -> SubforumTag:
    require_moderator(db, actor, sf)
    tags = subforum_tags(db, sf)
    if len(tags) >= _tag_limit(sf):
        raise ServiceError(_("A subforum can have up to %(max)s tags.", max=_tag_limit(sf)))
    tag = SubforumTag(subforum_id=sf.id, name=_tag_name(db, sf, name),
                      colour=colour if colour in TAG_COLOURS else "grey", mod_only=mod_only,
                      position=(max((t.position for t in tags), default=0) + 1))
    db.add(tag)
    db.commit()
    return tag


def update_tag(db: Session, actor: User, tag: SubforumTag, name: str, colour: str, mod_only: bool = False) -> None:
    sf = db.get(Subforum, tag.subforum_id)
    require_moderator(db, actor, sf)
    tag.name = _tag_name(db, sf, name, tag)
    tag.colour = colour if colour in TAG_COLOURS else tag.colour
    tag.mod_only = mod_only
    db.commit()


def delete_tag(db: Session, actor: User, tag: SubforumTag) -> None:
    """Delete a tag; its threads keep their titles and just lose the tag."""
    require_moderator(db, actor, db.get(Subforum, tag.subforum_id))
    db.execute(update(Thread).where(Thread.tag_id == tag.id).values(tag_id=None))
    db.delete(tag)
    db.commit()


def move_tag(db: Session, actor: User, tag: SubforumTag, direction: str) -> None:
    sf = db.get(Subforum, tag.subforum_id)
    require_moderator(db, actor, sf)
    _swap(subforum_tags(db, sf), tag, direction)
    db.commit()


def set_open_tags(db: Session, actor: User, sf: Subforum, on: bool) -> None:
    """Whether people posting here can add tags of their own, or only pick the moderators'."""
    require_moderator(db, actor, sf)
    sf.open_tags = on
    db.commit()


def tag_by_name(db: Session, actor: User, sf: Subforum, name: str) -> SubforumTag | None:
    """The tag someone typed: one of the subforum's (any capitals), or, where members can add
    tags, a new one added to its list (not saved until the thread is). Empty: no tag."""
    name = " ".join(name.split())
    if not name:
        return None
    for t in subforum_tags(db, sf):
        if t.name.lower() == name.lower():
            return t
    if not sf.local or not (sf.open_tags or is_moderator(db, actor, sf)):
        raise ServiceError(_("There's no tag called %(name)s here: choose one of the subforum's tags.", name=name))
    if actor.is_suspended or actor.is_silenced:
        raise ServiceError(_("You can't add tags."), 403)
    tags = subforum_tags(db, sf)
    if len(tags) >= _tag_limit(sf):
        raise ServiceError(_("This subforum has its full %(max)s tags: choose one of them.", max=_tag_limit(sf)))
    tag = SubforumTag(subforum_id=sf.id, name=_tag_name(db, sf, name), colour="grey",
                      position=max((t.position for t in tags), default=0) + 1)
    db.add(tag)
    db.flush()
    return tag


def set_require_tag(db: Session, actor: User, sf: Subforum, on: bool) -> None:
    require_moderator(db, actor, sf)
    if on and not subforum_tags(db, sf) and not sf.open_tags:
        raise ServiceError(_("Add some tags first."))
    sf.require_tag = on
    db.commit()


def _check_tag_choice(db: Session, actor: User, sf: Subforum, tag: SubforumTag | None) -> None:
    if tag is not None and tag.subforum_id != sf.id:
        raise ServiceError(_("That tag belongs to another subforum."))
    if tag is not None and tag.mod_only and not is_moderator(db, actor, sf):
        raise ServiceError(_("Only moderators can tag threads %(name)s.", name=tag.name), 403)
    if tag is None and sf.require_tag and sf.local and not is_moderator(db, actor, sf) \
            and (sf.open_tags or subforum_tags(db, sf)):
        raise ServiceError(_("Choose a tag for your thread."))


def can_tag(db: Session, user: User | None, thread: Thread) -> bool:
    """Whether `user` may change the thread's tag: its moderators, or its local author."""
    if user is None or not thread.subforum.local or thread.deleted:
        return False
    return is_moderator(db, user, thread.subforum) or (thread.author_id == user.id and not user.is_suspended)


def set_thread_tag(db: Session, actor: User, thread: Thread, tag: SubforumTag | None) -> None:
    if not can_tag(db, actor, thread):
        raise ServiceError(_("Only the thread's author and moderators can change its tag."), 403)
    if thread.tag is not None and thread.tag.mod_only and (tag is None or tag.id != thread.tag_id) \
            and not is_moderator(db, actor, thread.subforum):
        raise ServiceError(_("Only moderators can change the %(name)s tag.", name=thread.tag.name), 403)
    _check_tag_choice(db, actor, thread.subforum, tag)
    thread.tag = tag                         # the object too, not just tag_id: sessions keep it after commit
    db.commit()


# ---- subforums inside subforums -------------------------------------------------------------
# Only this server sees the nesting (to other servers each is a community of its own). A subforum
# whose parent is deleted shows on the front page until the parent is restored.

MAX_NESTING = 4          # levels below a front-page subforum


def live_parent(sf: Subforum) -> Subforum | None:
    p = sf.parent
    return p if p is not None and p.local and not p.deleted and p.id != sf.id else None


def subforum_trail(sf: Subforum) -> list[Subforum]:
    """The subforums `sf` sits inside, outermost first (for breadcrumbs)."""
    trail, seen, p = [], {sf.id}, live_parent(sf)
    while p is not None and p.id not in seen:
        trail.append(p)
        seen.add(p.id)
        p = live_parent(p)
    return trail[::-1]


def child_subforums(db: Session, parent_ids, viewer: User | None = None,
                    everything: bool = False) -> dict[int, list[Subforum]]:
    """{parent id: the live local subforums directly inside it, in order}: those `viewer` can read,
    or with `everything`, all of them (for admin pages)."""
    ids = list(parent_ids)
    if not ids:
        return {}
    hidden = set() if everything else hidden_subforum_ids(db, viewer)
    ids = [i for i in ids if i not in hidden]
    out: dict[int, list[Subforum]] = {}
    for sf in db.scalars(select(Subforum).where(Subforum.parent_id.in_(ids), Subforum.local.is_(True),
                                                Subforum.deleted.is_(False))
                         .order_by(Subforum.position, Subforum.name)):
        if sf.id not in hidden:
            out.setdefault(sf.parent_id, []).append(sf)
    return out


def _descendant_ids(db: Session, sf: Subforum) -> tuple[set[int], int]:
    """Ids of every subforum inside `sf` (at any depth), and how many levels deep they go."""
    found, frontier, depth = set(), {sf.id}, 0
    while frontier:
        frontier = set(db.scalars(select(Subforum.id).where(Subforum.parent_id.in_(frontier)))) - found - {sf.id}
        if frontier:
            found |= frontier
            depth += 1
    return found, depth


def _check_parent(db: Session, actor: User, parent: Subforum, sf: Subforum | None) -> None:
    if not parent.local or parent.deleted:
        raise ServiceError(_("Subforums can only go inside this server's (undeleted) subforums."))
    if not is_moderator(db, actor, parent):
        raise ServiceError(_("You can only put subforums inside ones you moderate, and you don't moderate "
                             "%(name)s.", name=parent.title or parent.name), 403)
    below = 0
    if sf is not None:
        inside, below = _descendant_ids(db, sf)
        if parent.id == sf.id or parent.id in inside:
            raise ServiceError(_("A subforum can't go inside itself or one of its own subforums."))
    if len(subforum_trail(parent)) + 1 + below > MAX_NESTING:
        raise ServiceError(_("Subforums can be nested at most %(max)s levels deep.", max=MAX_NESTING))


def set_subforum_parent(db: Session, actor: User, sf: Subforum, parent: Subforum | None) -> None:
    """Put a local subforum inside `parent`, or (None) back on the front page under its category.
    The actor must moderate the subforum and where it goes (or, to take it out, where it was)."""
    require_moderator(db, actor, sf)
    if (parent.id if parent else None) == sf.parent_id:
        return
    if live_parent(sf) is not None and not is_moderator(db, actor, sf.parent):
        raise ServiceError(_("Only the moderators of the subforum it's inside can move it out."), 403)
    if parent is not None:
        _check_parent(db, actor, parent, sf)
    sf.parent_id = parent.id if parent else None
    sf.position = _next_position(db, sf.category_id, sf.parent_id)
    db.commit()


def parent_choices(db: Session, user: User | None, sf: Subforum | None = None) -> list[tuple[Subforum, int]]:
    """Subforums `user` may put `sf` (or a new one) inside, as (subforum, depth) in front-page order:
    ones they moderate, not `sf` or anything inside it, and not too deep."""
    if user is None:
        return []
    local = db.scalars(select(Subforum).where(Subforum.local.is_(True), Subforum.deleted.is_(False))
                       .order_by(Subforum.position, Subforum.name)).all()
    exclude, below = (set(), 0) if sf is None else _descendant_ids(db, sf)
    if sf is not None:
        exclude.add(sf.id)
    kids: dict[int | None, list[Subforum]] = {}
    for s in local:
        kids.setdefault(live_parent(s).id if live_parent(s) else None, []).append(s)
    cat_order = {c.id: i for i, c in enumerate(categories(db))}
    out: list[tuple[Subforum, int]] = []

    def walk(items, depth):
        for s in items:
            if s.id in exclude:
                continue
            if depth + 1 + below <= MAX_NESTING and is_moderator(db, user, s):
                out.append((s, depth))
            walk(kids.get(s.id, []), depth + 1)
    walk(sorted(kids.get(None, []), key=lambda s: (s.category_id is None, cat_order.get(s.category_id, 0),
                                                   s.position, s.name)), 0)
    return out


# ---- polls --------------------------------------------------------------------------------
# A poll belongs to a thread (its title is the question). Local users can change their vote until
# the poll closes. On a remote poll a vote is final, as on Mastodon: it's sent to the poll's
# server as a Note named after the option.

MAX_POLL_OPTIONS = 10
MAX_POLL_OPTION = 200
POLL_DURATIONS = {
    "": (N_("Never"), None),
    "1d": (N_("1 day"), timedelta(days=1)),
    "3d": (N_("3 days"), timedelta(days=3)),
    "1w": (N_("1 week"), timedelta(weeks=1)),
    "2w": (N_("2 weeks"), timedelta(weeks=2)),
    "30d": (N_("30 days"), timedelta(days=30)),
}


class PollSpec:
    """A poll as typed into the new-thread form: one option per line."""

    def __init__(self, options_text: str, multiple: bool = False, duration: str = ""):
        seen, self.options = set(), []
        for line in (options_text or "").splitlines():
            name = " ".join(line.split())
            if name and name.casefold() not in seen:
                seen.add(name.casefold())
                self.options.append(name)
        self.multiple = multiple
        self.duration = duration

    @property
    def empty(self) -> bool:
        return not self.options

    def check(self) -> None:
        if len(self.options) < 2:
            raise ServiceError(_("A poll needs at least two different options, one per line."))
        if len(self.options) > MAX_POLL_OPTIONS:
            raise ServiceError(_("A poll can have up to %(max)s options.", max=MAX_POLL_OPTIONS))
        if any(len(o) > MAX_POLL_OPTION for o in self.options):
            raise ServiceError(_("Poll options can be up to %(max)s characters.", max=MAX_POLL_OPTION))
        if self.duration not in POLL_DURATIONS:
            raise ServiceError(_("Choose when the poll closes."))

    def build(self, now) -> Poll:
        length = POLL_DURATIONS[self.duration][1]
        return Poll(multiple=self.multiple, closes_at=now + length if length else None,
                    options=[PollOption(position=i, name=name) for i, name in enumerate(self.options)])


def recount_poll(db: Session, poll: Poll) -> None:
    """Counts of a local poll, from its votes."""
    db.flush()
    counts = dict(db.execute(select(PollVote.option_id, func.count()).where(PollVote.poll_id == poll.id)
                             .group_by(PollVote.option_id)).all())
    for opt in poll.options:
        opt.votes = counts.get(opt.id, 0)
    poll.voters_count = db.scalar(select(func.count(func.distinct(PollVote.user_id)))
                                  .where(PollVote.poll_id == poll.id)) or 0


def my_poll_votes(db: Session, user: User | None, poll: Poll | None) -> set[int]:
    if user is None or poll is None:
        return set()
    return set(db.scalars(select(PollVote.option_id).where(PollVote.poll_id == poll.id,
                                                          PollVote.user_id == user.id)))


def check_can_vote(db: Session, user: User, thread: Thread) -> Poll:
    poll = thread.poll
    if poll is None:
        raise ServiceError(_("This thread has no poll."), 404)
    if user.is_suspended:
        raise ServiceError(_("Your account is suspended."), 403)
    if thread.deleted:
        raise ServiceError(_("That thread was deleted."), 404)
    if poll.closed:
        raise ServiceError(_("This poll has closed."))
    if is_banned(db, user, thread.subforum):
        raise ServiceError(_("You are banned from this subforum."), 403)
    return poll


def vote(db: Session, user: User, thread: Thread, option_ids: list[int]) -> None:
    """A local user votes (or, on a local poll, changes their vote)."""
    poll = check_can_vote(db, user, thread)
    by_id = {o.id: o for o in poll.options}
    chosen = [by_id[i] for i in dict.fromkeys(option_ids) if i in by_id]
    if not chosen:
        raise ServiceError(_("Choose an option first."))
    if len(chosen) > 1 and not poll.multiple:
        raise ServiceError(_("This poll allows only one choice."))
    mine = db.scalars(select(PollVote).where(PollVote.poll_id == poll.id, PollVote.user_id == user.id)).all()
    if thread.local:
        for v in mine:
            db.delete(v)
        db.flush()
        for opt in chosen:
            db.add(PollVote(poll_id=poll.id, option_id=opt.id, user_id=user.id))
        recount_poll(db, poll)
        db.commit()
        return
    if mine:
        raise ServiceError(_("You've already voted. Votes on polls from other servers can't be changed."))
    votes = []
    for opt in chosen:
        v = PollVote(poll_id=poll.id, option_id=opt.id, user_id=user.id, ap_id=urls.activity("vote"))
        db.add(v)
        votes.append((v, opt))
        opt.votes += 1          # until the poll's server reports the new count
    poll.voters_count += 1
    db.flush()
    outbound.poll_voted(db, user, thread, [(v.ap_id, opt.name) for v, opt in votes])
    db.commit()


def remove_vote(db: Session, user: User, thread: Thread) -> None:
    poll = check_can_vote(db, user, thread)
    if not thread.local:
        raise ServiceError(_("Votes on polls from other servers can't be taken back."))
    db.execute(delete(PollVote).where(PollVote.poll_id == poll.id, PollVote.user_id == user.id))
    recount_poll(db, poll)
    db.commit()


def record_remote_vote(db: Session, voter: User, thread: Thread, name: str, ap_id: str | None) -> bool:
    """A vote from another server on one of our polls (a Note named after the option).
    Returns False if it doesn't count: closed poll, unknown option, or a second choice on a
    single-choice poll."""
    poll = thread.poll
    if poll is None or not thread.local or poll.closed or thread.deleted or voter.is_suspended:
        return False
    if is_banned(db, voter, thread.subforum):
        return False
    opt = next((o for o in poll.options if o.name == name.strip()), None)
    if opt is None:
        return False
    mine = my_poll_votes(db, voter, poll)
    if opt.id in mine or (mine and not poll.multiple):
        return False
    db.add(PollVote(poll_id=poll.id, option_id=opt.id, user_id=voter.id, ap_id=ap_id))
    recount_poll(db, poll)
    return True
