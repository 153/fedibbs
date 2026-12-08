"""HTML pages. Actor/object URLs also serve ActivityPub JSON via content negotiation."""

from __future__ import annotations

import math

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.responses import HTMLResponse, PlainTextResponse, RedirectResponse, Response
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from .. import services
from ..ap import routes as ap_views
from ..ap import wants_activitypub
from ..ap.delivery import worker
from ..ap.fetch import FetchError, get_actor, resolve_handle_or_url
from ..ap.inbox import start_backfill
from ..config import settings
from ..db import get_db
from ..models import (
    Avatar,
    Delivery,
    InstanceBlock,
    Notification,
    ModLogEntry,
    Post,
    Subforum,
    SubforumBan,
    SubforumModerator,
    Subscription,
    Thread,
    User,
)
from ..security import verify_password
from ..services import ServiceError
from .deps import current_user, flash, render, require_user, sf_path, user_path, verify_csrf

router = APIRouter()

THREADS_PER_PAGE = 10   # threads per page of a subforum
POSTS_PER_PAGE = 10     # posts per page of a thread; the opening post counts as the first one
PROFILE_PER_PAGE = 10   # posts per page of a user's profile
MESSAGES_PER_PAGE = 20  # messages per page of a conversation


def _pages(total: int, per_page: int) -> int:
    return max(1, math.ceil(total / per_page))


def _thread_page_of(reply_index: int) -> int:
    """Page of a thread showing the reply at 0-based `reply_index` (the opening post is post 0)."""
    return (reply_index + 1) // POSTS_PER_PAGE + 1


def redirect(url: str) -> RedirectResponse:
    return RedirectResponse(url, status_code=303)


def _split_handle(handle: str) -> tuple[str, str | None]:
    if "@" in handle:
        name, domain = handle.split("@", 1)
        return name.lower(), domain.lower()
    return handle.lower(), None


def get_subforum_or_404(db: Session, handle: str) -> Subforum:
    name, domain = _split_handle(handle)
    q = select(Subforum).where(Subforum.name == name)
    q = q.where(Subforum.local.is_(True)) if domain is None or domain == settings.domain.lower() \
        else q.where(Subforum.domain == domain, Subforum.local.is_(False))
    sf = db.scalar(q)
    if sf is None:
        raise HTTPException(404, "No such subforum.")
    return sf


def get_user_or_404(db: Session, handle: str) -> User:
    name, domain = _split_handle(handle)
    q = select(User).where(User.username == name)
    q = q.where(User.local.is_(True)) if domain is None or domain == settings.domain.lower() \
        else q.where(User.domain == domain, User.local.is_(False))
    u = db.scalar(q)
    if u is None:
        raise HTTPException(404, "No such user.")
    return u


def get_thread_or_404(db: Session, thread_id: int) -> Thread:
    t = db.get(Thread, thread_id)
    if t is None:
        raise HTTPException(404, "No such thread.")
    return t


def get_post_or_404(db: Session, post_id: int) -> Post:
    p = db.get(Post, post_id)
    if p is None:
        raise HTTPException(404, "No such post.")
    return p


def _try(request: Request, fn, *args, **kwargs) -> bool:
    try:
        fn(*args, **kwargs)
        return True
    except ServiceError as e:
        flash(request, e.message, "error")
        return False


# ---- home & discovery -----------------------------------------------------------------


@router.get("/")
def index(request: Request, db: Session = Depends(get_db), user: User | None = Depends(current_user)):
    counts = dict(db.execute(
        select(Thread.subforum_id, func.count()).where(Thread.deleted.is_(False)).group_by(Thread.subforum_id)
    ).all())
    local = db.scalars(select(Subforum).where(Subforum.local.is_(True)).order_by(Subforum.name)).all()
    subscribed_ids: set[int] = set()
    remote = []
    if user:
        subs = db.scalars(select(Subscription).where(Subscription.user_id == user.id)).all()
        subscribed_ids = {s.subforum_id for s in subs}
        remote = [s.subforum for s in subs if not s.subforum.local]
    # Only this server's own subforums; followed remote subforums have their own pages.
    recent = db.scalars(
        select(Thread).join(Subforum, Subforum.id == Thread.subforum_id)
        .where(Thread.deleted.is_(False), Subforum.local.is_(True))
        .order_by(Thread.last_activity_at.desc()).limit(15)
    ).all()
    return render(request, "index.html", user, local=local, remote=remote, counts=counts,
                  subscribed_ids=subscribed_ids, recent=recent)


@router.get("/search")
def search(request: Request, q: str = "", db: Session = Depends(get_db),
           user: User | None = Depends(current_user)):
    q = q.strip()
    results_sf, results_threads, error = [], [], None
    if q:
        if "@" in q or q.startswith(("http://", "https://")):
            if user is None:
                error = "Log in to look up remote subforums and users."
            else:
                try:
                    actor = resolve_handle_or_url(db, q)
                    db.commit()
                    if isinstance(actor, Subforum):
                        return redirect(sf_path(actor))
                    return redirect(user_path(actor))
                except FetchError as e:
                    db.rollback()
                    error = f"Could not resolve {q}: {e}"
        else:
            like = f"%{q}%"
            results_sf = db.scalars(select(Subforum).where(or_(Subforum.name.like(like), Subforum.title.like(like)))
                                    .limit(20)).all()
            results_threads = db.scalars(select(Thread).where(Thread.deleted.is_(False), Thread.title.like(like))
                                         .order_by(Thread.last_activity_at.desc()).limit(30)).all()
    return render(request, "search.html", user, q=q, results_sf=results_sf,
                  results_threads=results_threads, error=error)


# ---- auth ------------------------------------------------------------------------------


def _register_page(request: Request, user: User | None, status_code: int = 200, **ctx):
    """The sign-up form, with a fresh captcha (when enabled) tied to this visitor's session."""
    captcha_id = None
    if settings.captcha:
        from .. import captcha
        captcha_id = captcha.new_challenge()
        request.session["captcha"] = captcha_id
    return render(request, "auth.html", user, mode="register", captcha_id=captcha_id,
                  status_code=status_code, **ctx)


@router.get("/register")
def register_form(request: Request, user: User | None = Depends(current_user)):
    return _register_page(request, user)


@router.get("/captcha/{captcha_id}.png")
def captcha_image(captcha_id: str):
    from .. import captcha
    png = captcha.image_png(captcha_id)
    if png is None:
        raise HTTPException(404, "That captcha has expired. Reload the sign-up page.")
    return Response(png, media_type="image/png", headers={"Cache-Control": "no-store"})


@router.post("/register", dependencies=[Depends(verify_csrf)])
def register(request: Request, username: str = Form(...), password: str = Form(...),
             display_name: str = Form(""), captcha_answer: str = Form("", alias="captcha"),
             db: Session = Depends(get_db)):
    if not settings.open_signups:
        raise HTTPException(403, "Registration is closed.")
    if settings.captcha:
        from .. import captcha
        # Each challenge can be tried once: a wrong answer gets a new image.
        if not captcha.check(request.session.pop("captcha", None), captcha_answer):
            flash(request, "The characters didn't match the image. Please try the new one.", "error")
            return _register_page(request, None, status_code=400, username=username, display_name=display_name)
    try:
        new = services.register(db, username, password, display_name)
    except ServiceError as e:
        flash(request, e.message, "error")
        return _register_page(request, None, status_code=400, username=username, display_name=display_name)
    request.session["uid"] = new.id
    flash(request, f"Welcome, {new.username}!" + (" You are the instance admin." if new.is_admin else ""))
    return redirect("/")


@router.get("/login")
def login_form(request: Request, user: User | None = Depends(current_user)):
    return render(request, "auth.html", user, mode="login")


@router.post("/login", dependencies=[Depends(verify_csrf)])
def login(request: Request, username: str = Form(...), password: str = Form(...), next: str = Form("/"),
          db: Session = Depends(get_db)):
    u = db.scalar(select(User).where(User.local.is_(True), User.username == username.strip().lower()))
    if u is None or not verify_password(password, u.password_hash):
        flash(request, "Wrong username or password.", "error")
        return render(request, "auth.html", None, mode="login", status_code=400, username=username)
    if u.is_suspended:
        flash(request, "This account is suspended.", "error")
        return render(request, "auth.html", None, mode="login", status_code=403)
    request.session.clear()
    request.session["uid"] = u.id
    safe_next = next if next.startswith("/") and not next.startswith("//") and "\\" not in next else "/"
    return redirect(safe_next)


@router.post("/logout", dependencies=[Depends(verify_csrf)])
def logout(request: Request):
    request.session.clear()
    return redirect("/")


# ---- subforums ------------------------------------------------------------------------


@router.get("/new-subforum")
def new_subforum_form(request: Request, user: User = Depends(require_user)):
    return render(request, "subforum_new.html", user)


@router.post("/new-subforum", dependencies=[Depends(verify_csrf)])
def new_subforum(request: Request, name: str = Form(...), title: str = Form(""), description: str = Form(""),
                 restricted: bool = Form(False), db: Session = Depends(get_db),
                 user: User = Depends(require_user)):
    try:
        sf = services.create_subforum(db, user, name, title, description, restricted)
    except ServiceError as e:
        flash(request, e.message, "error")
        return render(request, "subforum_new.html", user, status_code=400,
                      form={"name": name, "title": title, "description": description})
    return redirect(sf_path(sf))


@router.get("/f/{handle}")
def subforum_page(request: Request, handle: str, page: int = 1, db: Session = Depends(get_db),
                  user: User | None = Depends(current_user)):
    if wants_activitypub(request.headers.get("accept")) and "@" not in handle:
        return ap_views.subforum_json(db, handle.lower())
    sf = get_subforum_or_404(db, handle)
    base = select(Thread).where(Thread.subforum_id == sf.id, Thread.deleted.is_(False))
    total = db.scalar(select(func.count()).select_from(base.subquery()))
    pages = _pages(total, THREADS_PER_PAGE)
    page = min(max(1, page), pages)
    threads = db.scalars(base.order_by(Thread.pinned.desc(), Thread.last_activity_at.desc())
                         .offset((page - 1) * THREADS_PER_PAGE).limit(THREADS_PER_PAGE)).all()
    sub = None
    if user:
        sub = db.scalar(select(Subscription).where(Subscription.subforum_id == sf.id,
                                                   Subscription.user_id == user.id))
    mods = db.scalars(select(User).join(SubforumModerator, SubforumModerator.user_id == User.id)
                      .where(SubforumModerator.subforum_id == sf.id)).all()
    followers = db.scalar(select(func.count()).select_from(Subscription)
                          .where(Subscription.subforum_id == sf.id, Subscription.accepted.is_(True)))
    return render(request, "subforum.html", user, sf=sf, threads=threads, page=page, pages=pages, sub=sub,
                  mods=mods, followers=followers, is_mod=services.is_moderator(db, user, sf),
                  banned=bool(user and services.is_banned(db, user, sf)))


# ---- Atom feeds ------------------------------------------------------------------------------


def _feed_response(request: Request, body: bytes) -> Response:
    """Atom with an ETag, so feed readers polling an unchanged feed get a tiny 304."""
    import hashlib
    etag = '"' + hashlib.sha256(body).hexdigest()[:32] + '"'
    headers = {"ETag": etag, "Cache-Control": "public, max-age=300"}
    if etag in [t.strip() for t in request.headers.get("if-none-match", "").split(",")]:
        return Response(status_code=304, headers=headers)
    return Response(body, media_type="application/atom+xml; charset=utf-8", headers=headers)


@router.get("/f/{handle}/feed.atom")
def subforum_feed(request: Request, handle: str, db: Session = Depends(get_db)):
    from .. import feeds
    sf = get_subforum_or_404(db, handle)
    threads = db.scalars(select(Thread).where(Thread.subforum_id == sf.id, Thread.deleted.is_(False))
                         .order_by(Thread.created_at.desc()).limit(feeds.FEED_THREADS)).all()
    return _feed_response(request, feeds.subforum_feed(sf, threads, sf_path(sf)))


@router.get("/t/{thread_id}/feed.atom")
def thread_feed(request: Request, thread_id: int, db: Session = Depends(get_db)):
    from .. import feeds
    thread = get_thread_or_404(db, thread_id)
    if thread.deleted:
        raise HTTPException(410, "This thread was deleted.")
    posts = db.scalars(select(Post).where(Post.thread_id == thread.id, Post.deleted.is_(False))
                       .order_by(Post.created_at.desc(), Post.id.desc()).limit(feeds.FEED_POSTS)).all()
    return _feed_response(request, feeds.thread_feed(thread, posts))


@router.post("/f/{handle}/subscribe", dependencies=[Depends(verify_csrf)])
def subscribe(request: Request, handle: str, db: Session = Depends(get_db), user: User = Depends(require_user)):
    sf = get_subforum_or_404(db, handle)
    if _try(request, services.subscribe, db, user, sf):
        flash(request, "Subscribed." if sf.local else "Follow request sent to the remote subforum.")
    return redirect(sf_path(sf))


@router.post("/f/{handle}/unsubscribe", dependencies=[Depends(verify_csrf)])
def unsubscribe(request: Request, handle: str, db: Session = Depends(get_db), user: User = Depends(require_user)):
    sf = get_subforum_or_404(db, handle)
    services.unsubscribe(db, user, sf)
    flash(request, "Unsubscribed.")
    return redirect(sf_path(sf))


@router.post("/f/{handle}/refresh", dependencies=[Depends(verify_csrf)])
def refresh_remote(request: Request, handle: str, db: Session = Depends(get_db),
                   user: User = Depends(require_user)):
    sf = get_subforum_or_404(db, handle)
    if not sf.local:
        try:
            get_actor(db, sf.ap_id, refresh=True)
            db.commit()
        except FetchError as e:
            flash(request, f"Refresh failed: {e}", "error")
        start_backfill(sf.id)
        flash(request, "Fetching recent threads from the remote instance…")
    return redirect(sf_path(sf))


@router.get("/f/{handle}/new")
def new_thread_form(request: Request, handle: str, db: Session = Depends(get_db),
                    user: User = Depends(require_user)):
    sf = get_subforum_or_404(db, handle)
    return render(request, "thread_new.html", user, sf=sf, fmt=user.post_format or "markdown")


@router.post("/f/{handle}/new", dependencies=[Depends(verify_csrf)])
def new_thread(request: Request, handle: str, title: str = Form(""), body: str = Form(""),
               fmt: str = Form("markdown", alias="format"), subscribe: bool = Form(False), db: Session = Depends(get_db), user: User = Depends(require_user)):
    sf = get_subforum_or_404(db, handle)
    try:
        thread = services.create_thread(db, user, sf, title, body, fmt)
    except ServiceError as e:
        flash(request, e.message, "error")
        return render(request, "thread_new.html", user, sf=sf, title=title, body=body, fmt=fmt,
                      subscribe=subscribe, status_code=e.status)
    if subscribe:
        services.set_thread_subscription(db, user, thread, True)
    return redirect(f"/t/{thread.id}")


# ---- moderation panel ---------------------------------------------------------------------


@router.get("/f/{handle}/mod")
def mod_panel(request: Request, handle: str, db: Session = Depends(get_db), user: User = Depends(require_user)):
    sf = get_subforum_or_404(db, handle)
    if not services.is_moderator(db, user, sf) or not sf.local:
        raise HTTPException(403, "Moderators only.")
    mods = db.scalars(select(SubforumModerator).where(SubforumModerator.subforum_id == sf.id)).all()
    bans = db.scalars(select(SubforumBan).where(SubforumBan.subforum_id == sf.id)
                      .order_by(SubforumBan.created_at.desc())).all()
    log = db.scalars(select(ModLogEntry).where(ModLogEntry.subforum_id == sf.id)
                     .order_by(ModLogEntry.created_at.desc()).limit(50)).all()
    return render(request, "mod_panel.html", user, sf=sf, mods=mods, bans=bans, log=log)


def _resolve_target_user(db: Session, handle: str) -> User:
    handle = handle.strip().lstrip("@")
    if not handle:
        raise ServiceError("Enter a user handle.")
    if "@" not in handle or handle.split("@", 1)[1].lower() == settings.domain.lower():
        u = db.scalar(select(User).where(User.local.is_(True), User.username == handle.split("@")[0].lower()))
        if u is None:
            raise ServiceError(f"No local user named {handle}.")
        return u
    try:
        actor = resolve_handle_or_url(db, handle)
    except FetchError as e:
        raise ServiceError(f"Could not find {handle}: {e}")
    if not isinstance(actor, User):
        raise ServiceError(f"{handle} is not a user.")
    db.commit()
    return actor


@router.post("/f/{handle}/mod/settings", dependencies=[Depends(verify_csrf)])
def mod_settings(request: Request, handle: str, title: str = Form(...), description: str = Form(""),
                 restricted: bool = Form(False), db: Session = Depends(get_db), user: User = Depends(require_user)):
    sf = get_subforum_or_404(db, handle)
    if _try(request, services.update_subforum, db, user, sf, title, description, restricted):
        flash(request, "Settings saved.")
    return redirect(f"{sf_path(sf)}/mod")


@router.post("/f/{handle}/mod/moderators", dependencies=[Depends(verify_csrf)])
def mod_moderators(request: Request, handle: str, target: str = Form(...), action: str = Form("add"),
                   db: Session = Depends(get_db), user: User = Depends(require_user)):
    sf = get_subforum_or_404(db, handle)
    try:
        t = _resolve_target_user(db, target)
        if action == "remove":
            services.remove_moderator(db, user, sf, t)
        else:
            services.add_moderator(db, user, sf, t)
        flash(request, "Moderators updated.")
    except ServiceError as e:
        flash(request, e.message, "error")
    return redirect(f"{sf_path(sf)}/mod")


@router.post("/f/{handle}/mod/ban", dependencies=[Depends(verify_csrf)])
def mod_ban(request: Request, handle: str, target: str = Form(...), reason: str = Form(""),
            remove_content: bool = Form(False), action: str = Form("ban"),
            db: Session = Depends(get_db), user: User = Depends(require_user)):
    sf = get_subforum_or_404(db, handle)
    try:
        t = _resolve_target_user(db, target)
        if action == "unban":
            services.unban_user(db, user, sf, t)
            flash(request, f"Unbanned {t.handle}.")
        else:
            services.ban_user(db, user, sf, t, reason, remove_content)
            flash(request, f"Banned {t.handle}.")
    except ServiceError as e:
        flash(request, e.message, "error")
    return redirect(request.headers.get("referer") or f"{sf_path(sf)}/mod")


# ---- threads & posts ----------------------------------------------------------------------


@router.get("/t/{thread_id}")
def thread_page(request: Request, thread_id: int, page: int = 1, quote: str = "",
                db: Session = Depends(get_db), user: User | None = Depends(current_user)):
    thread = get_thread_or_404(db, thread_id)
    if wants_activitypub(request.headers.get("accept")):
        return ap_views.thread_json(thread)
    sf = thread.subforum
    is_mod = services.is_moderator(db, user, sf)
    if thread.deleted and not is_mod:
        raise HTTPException(410, "This thread was deleted.")
    base = select(Post).where(Post.thread_id == thread.id)
    total = db.scalar(select(func.count()).select_from(base.subquery()))
    pages = _pages(total + 1, POSTS_PER_PAGE)
    page = min(max(1, page), pages)
    # Page 1 is the opening post plus the first replies; later pages are replies only.
    first = 0 if page == 1 else (page - 1) * POSTS_PER_PAGE - 1
    count = POSTS_PER_PAGE - 1 if page == 1 else POSTS_PER_PAGE
    posts = db.scalars(base.order_by(Post.created_at, Post.id).offset(first).limit(count)).all()
    can_reply = False
    reply_block = None
    if user:
        try:
            services.check_can_reply(db, user, thread)
            can_reply = True
        except ServiceError as e:
            reply_block = e.message
    fmt = (user.post_format if user else None) or "markdown"
    quote_text = _quote_text(db, thread, quote, fmt) if can_reply and quote else ""
    return render(request, "thread.html", user, thread=thread, sf=sf, posts=posts, page=page, pages=pages,
                  is_mod=is_mod, can_reply=can_reply, reply_block=reply_block, fmt=fmt, quote_text=quote_text,
                  subscribed=services.is_subscribed(db, user, thread))


@router.get("/t/{thread_id}/quote")
def quote_source(thread_id: int, which: str = "", fmt: str = Query("markdown", alias="format"),
                 db: Session = Depends(get_db), user: User = Depends(require_user)):
    """Quote text for the reply box; used by the Quote buttons to add quotes without leaving the page."""
    from ..content import normalize_format
    thread = get_thread_or_404(db, thread_id)
    text = _quote_text(db, thread, which, normalize_format(fmt))
    if not text:
        raise HTTPException(404, "Nothing to quote.")
    return PlainTextResponse(text, headers={"Cache-Control": "no-store"})


def _quote_text(db: Session, thread: Thread, which: str, fmt: str) -> str:
    """Reply-box text quoting the opening post ("op") or a post id in this thread."""
    from ..content import html_to_text, quote_for_reply
    if which == "op":
        item = thread
    elif which.isdigit():
        item = db.get(Post, int(which))
        if item is None or item.thread_id != thread.id:
            return ""
    else:
        return ""
    if item.deleted:
        return ""
    # Reuse the author's own source when it's in the same syntax; otherwise quote the plain text.
    if item.source is not None and (item.source_format or "markdown") == fmt:
        body = item.source
    else:
        body = html_to_text(item.content_html)
    author = item.author
    return quote_for_reply(author.username if author.local else author.handle, body, fmt)


@router.post("/t/{thread_id}/reply", dependencies=[Depends(verify_csrf)])
def reply(request: Request, thread_id: int, body: str = Form(""), parent_id: int | None = Form(None),
          fmt: str = Form("markdown", alias="format"), subscribe: bool = Form(False), db: Session = Depends(get_db), user: User = Depends(require_user)):
    thread = get_thread_or_404(db, thread_id)
    parent = db.get(Post, parent_id) if parent_id else None
    try:
        post = services.create_reply(db, user, thread, body, parent, fmt)
    except ServiceError as e:
        flash(request, e.message, "error")
        return redirect(f"/t/{thread.id}")
    # The box starts out showing the current state, so leaving it alone changes nothing.
    services.set_thread_subscription(db, user, thread, subscribe)
    total = db.scalar(select(func.count()).select_from(Post).where(Post.thread_id == thread.id))
    return redirect(f"/t/{thread.id}?page={_thread_page_of(total - 1)}#p{post.id}")


@router.get("/t/{thread_id}/edit")
def edit_thread_form(request: Request, thread_id: int, db: Session = Depends(get_db),
                     user: User = Depends(require_user)):
    thread = get_thread_or_404(db, thread_id)
    if thread.author_id != user.id:
        raise HTTPException(403)
    return render(request, "edit.html", user, kind="thread", item=thread, action=f"/t/{thread.id}/edit")


@router.post("/t/{thread_id}/edit", dependencies=[Depends(verify_csrf)])
def edit_thread(request: Request, thread_id: int, title: str = Form(""), body: str = Form(""),
                fmt: str = Form("markdown", alias="format"), db: Session = Depends(get_db), user: User = Depends(require_user)):
    thread = get_thread_or_404(db, thread_id)
    _try(request, services.edit_thread, db, user, thread, title, body, fmt)
    return redirect(f"/t/{thread.id}")


@router.post("/t/{thread_id}/subscribe", dependencies=[Depends(verify_csrf)])
def subscribe_thread(request: Request, thread_id: int, on: bool = Form(True), db: Session = Depends(get_db),
                     user: User = Depends(require_user)):
    thread = get_thread_or_404(db, thread_id)
    if _try(request, services.set_thread_subscription, db, user, thread, on):
        flash(request, "You'll be notified of new replies." if on else "Unsubscribed from this thread.")
    return redirect(f"/t/{thread.id}")


@router.post("/t/{thread_id}/delete", dependencies=[Depends(verify_csrf)])
def delete_thread(request: Request, thread_id: int, reason: str = Form(""), db: Session = Depends(get_db),
                  user: User = Depends(require_user)):
    thread = get_thread_or_404(db, thread_id)
    if _try(request, services.delete_thread, db, user, thread, reason):
        flash(request, "Thread deleted.")
        return redirect(sf_path(thread.subforum))
    return redirect(f"/t/{thread.id}")


@router.post("/t/{thread_id}/lock", dependencies=[Depends(verify_csrf)])
def lock_thread(request: Request, thread_id: int, lock: bool = Form(True), db: Session = Depends(get_db),
                user: User = Depends(require_user)):
    thread = get_thread_or_404(db, thread_id)
    _try(request, services.set_locked, db, user, thread, lock)
    return redirect(f"/t/{thread.id}")


@router.post("/t/{thread_id}/pin", dependencies=[Depends(verify_csrf)])
def pin_thread(request: Request, thread_id: int, pin: bool = Form(True), db: Session = Depends(get_db),
               user: User = Depends(require_user)):
    thread = get_thread_or_404(db, thread_id)
    _try(request, services.set_pinned, db, user, thread, pin)
    return redirect(f"/t/{thread.id}")


@router.get("/p/{post_id}")
def post_page(request: Request, post_id: int, db: Session = Depends(get_db)):
    post = get_post_or_404(db, post_id)
    if wants_activitypub(request.headers.get("accept")):
        return ap_views.post_json(post)
    index = db.scalar(select(func.count()).select_from(Post).where(
        Post.thread_id == post.thread_id,
        or_(Post.created_at < post.created_at, (Post.created_at == post.created_at) & (Post.id < post.id))))
    page = _thread_page_of(index)
    return redirect(f"/t/{post.thread_id}?page={page}#p{post.id}")


@router.get("/p/{post_id}/edit")
def edit_post_form(request: Request, post_id: int, db: Session = Depends(get_db),
                   user: User = Depends(require_user)):
    post = get_post_or_404(db, post_id)
    if post.author_id != user.id:
        raise HTTPException(403)
    return render(request, "edit.html", user, kind="post", item=post, action=f"/p/{post.id}/edit")


@router.post("/p/{post_id}/edit", dependencies=[Depends(verify_csrf)])
def edit_post(request: Request, post_id: int, body: str = Form(""), fmt: str = Form("markdown", alias="format"), db: Session = Depends(get_db),
              user: User = Depends(require_user)):
    post = get_post_or_404(db, post_id)
    _try(request, services.edit_post, db, user, post, body, fmt)
    return redirect(f"/p/{post.id}")


@router.post("/p/{post_id}/delete", dependencies=[Depends(verify_csrf)])
def delete_post(request: Request, post_id: int, reason: str = Form(""), db: Session = Depends(get_db),
                user: User = Depends(require_user)):
    post = get_post_or_404(db, post_id)
    if _try(request, services.delete_post, db, user, post, reason):
        flash(request, "Post deleted.")
    return redirect(f"/t/{post.thread_id}")


# ---- users -----------------------------------------------------------------------------------


@router.get("/u/{handle}")
def user_page(request: Request, handle: str, page: int = 1, db: Session = Depends(get_db),
              user: User | None = Depends(current_user)):
    if wants_activitypub(request.headers.get("accept")) and "@" not in handle:
        return ap_views.user_json(db, handle.lower())
    profile = get_user_or_404(db, handle)
    page = max(1, page)
    items, total = services.user_activity(db, profile, (page - 1) * PROFILE_PER_PAGE, PROFILE_PER_PAGE)
    pages = _pages(total, PROFILE_PER_PAGE)
    if page > pages:
        return redirect(f"{user_path(profile)}?page={pages}")
    thread_count = db.scalar(select(func.count()).select_from(Thread)
                             .where(Thread.author_id == profile.id, Thread.deleted.is_(False)))
    can_message = False
    if user is not None:
        try:
            services.check_can_message(user, profile)
            can_message = True
        except ServiceError:
            pass
    return render(request, "user.html", user, profile=profile, items=items, total=total, page=page,
                  pages=pages, thread_count=thread_count, can_message=can_message)


@router.get("/settings")
def settings_form(request: Request, user: User = Depends(require_user)):
    return render(request, "settings.html", user)


@router.post("/settings", dependencies=[Depends(verify_csrf)])
def save_settings(request: Request, display_name: str = Form(""), bio: str = Form(""),
                  db: Session = Depends(get_db), user: User = Depends(require_user)):
    from ..content import render_markdown
    user.display_name = display_name.strip()[:255] or None
    user.bio = render_markdown(bio.strip()[:5000]) if bio.strip() else None
    db.commit()
    flash(request, "Profile saved.")
    return redirect(user_path(user))


@router.post("/settings/signature", dependencies=[Depends(verify_csrf)])
def save_signature(request: Request, body: str = Form(""), fmt: str = Form("markdown", alias="format"),
                   db: Session = Depends(get_db), user: User = Depends(require_user)):
    if _try(request, services.set_signature, db, user, body, fmt):
        flash(request, "Signature saved." if user.signature_html else "Signature removed.")
        return redirect("/settings")
    return render(request, "settings.html", user, signature_draft=body, signature_fmt=fmt, status_code=400)


@router.post("/settings/display", dependencies=[Depends(verify_csrf)])
def save_display_settings(request: Request, time_format: str = Form("relative"), db: Session = Depends(get_db),
                          user: User = Depends(require_user)):
    user.time_format = "absolute" if time_format == "absolute" else None
    db.commit()
    flash(request, "Display settings saved.")
    return redirect("/settings")


@router.post("/settings/avatar", dependencies=[Depends(verify_csrf)])
def save_avatar(request: Request, avatar: UploadFile | None = File(None), action: str = Form("upload"),
                db: Session = Depends(get_db), user: User = Depends(require_user)):
    from ..avatars import MAX_UPLOAD_BYTES, process_avatar
    if action == "remove":
        services.set_avatar(db, user, None)
        flash(request, "Avatar removed.")
        return redirect("/settings")
    raw = avatar.file.read(MAX_UPLOAD_BYTES + 1) if avatar is not None else b""
    if _try(request, lambda: services.set_avatar(db, user, process_avatar(raw))):
        flash(request, "Avatar updated.")
    return redirect("/settings")


@router.get("/avatars/{avatar_id}.png")
def avatar_image(avatar_id: int, db: Session = Depends(get_db)):
    avatar = db.get(Avatar, avatar_id)
    if avatar is None:
        raise HTTPException(404, "No such avatar.")
    return Response(avatar.data, media_type="image/png",
                    headers={"Cache-Control": "public, max-age=31536000, immutable"})


# ---- notifications --------------------------------------------------------------------------

NOTIFICATIONS_PER_PAGE = 50


@router.get("/notifications")
def notifications_page(request: Request, page: int = 1, db: Session = Depends(get_db),
                       user: User = Depends(require_user)):
    page = max(1, page)
    items, total = services.list_notifications(db, user, (page - 1) * NOTIFICATIONS_PER_PAGE,
                                               NOTIFICATIONS_PER_PAGE)
    pages = max(1, math.ceil(total / NOTIFICATIONS_PER_PAGE))
    return render(request, "notifications.html", user, items=items, page=page, pages=pages)


@router.post("/notifications/read-all", dependencies=[Depends(verify_csrf)])
def notifications_read_all(request: Request, db: Session = Depends(get_db), user: User = Depends(require_user)):
    services.mark_all_read(db, user)
    flash(request, "All notifications marked as read.")
    return redirect("/notifications")


@router.get("/notifications/{notification_id}")
def notification_open(notification_id: int, db: Session = Depends(get_db), user: User = Depends(require_user)):
    """Mark one notification read and go to the post it's about."""
    n = db.get(Notification, notification_id)
    if n is None or n.user_id != user.id:
        raise HTTPException(404, "No such notification.")
    n.read = True
    db.commit()
    return redirect(f"/p/{n.post_id}" if n.post_id else f"/t/{n.thread_id}#op")


# ---- private messages ------------------------------------------------------------------------


@router.get("/messages")
def messages_page(request: Request, to: str = "", db: Session = Depends(get_db), user: User = Depends(require_user)):
    if to.strip():
        return redirect(f"/messages/{to.strip().lstrip('@')}")
    return render(request, "messages.html", user, conversations=services.list_conversations(db, user))


def _local_user_or_404(db: Session, handle: str) -> User:
    other = get_user_or_404(db, handle)
    if not other.local:
        raise HTTPException(404, "Private messages only work between users on this server for now.")
    return other


@router.get("/messages/{handle}")
def conversation_page(request: Request, handle: str, page: int = 0, db: Session = Depends(get_db),
                      user: User = Depends(require_user)):
    other = _local_user_or_404(db, handle)
    if other.id == user.id:
        return redirect("/messages")
    _, total = services.conversation(db, user, other, 0, 0)
    pages = _pages(total, MESSAGES_PER_PAGE)
    page = pages if page < 1 else min(page, pages)   # newest messages (the last page) by default
    items, _ = services.conversation(db, user, other, (page - 1) * MESSAGES_PER_PAGE, MESSAGES_PER_PAGE)
    services.mark_conversation_read(db, user, other)
    block = None
    try:
        services.check_can_message(user, other)
    except ServiceError as e:
        block = e.message
    return render(request, "conversation.html", user, other=other, items=items, page=page, pages=pages,
                  block=block, fmt=user.post_format or "markdown")


@router.post("/messages/{handle}", dependencies=[Depends(verify_csrf)])
def send_message(request: Request, handle: str, body: str = Form(""), fmt: str = Form("markdown", alias="format"),
                 db: Session = Depends(get_db), user: User = Depends(require_user)):
    other = _local_user_or_404(db, handle)
    try:
        msg = services.send_message(db, user, other, body, fmt)
    except ServiceError as e:
        flash(request, e.message, "error")
        return redirect(f"/messages/{other.username}#compose")
    return redirect(f"/messages/{other.username}#m{msg.id}")


@router.post("/messages/{handle}/delete", dependencies=[Depends(verify_csrf)])
def delete_conversation(request: Request, handle: str, db: Session = Depends(get_db),
                        user: User = Depends(require_user)):
    other = _local_user_or_404(db, handle)
    services.delete_conversation(db, user, other)
    flash(request, f"Conversation with {other.username} deleted from your messages.")
    return redirect("/messages")


# ---- live preview ---------------------------------------------------------------------------


@router.post("/preview", dependencies=[Depends(verify_csrf)])
def preview(body: str = Form(""), fmt: str = Form("markdown", alias="format"), db: Session = Depends(get_db),
            user: User = Depends(require_user)):
    """Render a draft exactly as it will appear once posted (same renderer + sanitizer)."""
    from ..content import render as render_source
    return HTMLResponse(render_source(body[:services.MAX_BODY], fmt, services.mention_lookup(db)), headers={"Cache-Control": "no-store"})


# Examples on the formatting guide; each is rendered by the real renderer so the guide can't drift.
MARKDOWN_EXAMPLES = [
    ("Bold, italic", "**bold** and *italic*"),
    ("Strikethrough", "~~no longer true~~"),
    ("Spoiler (inline)", "The killer is ||the butler||."),
    ("Spoiler (block)", "::: spoiler Ending\nThey all **lived** happily ever after.\n:::"),
    ("Link", "[fedibbs](https://example.com)"),
    ("Image", "![a picture](/static/sample.svg)"),
    ("Mention someone", "Thanks @alice! (or @bob@other.server)"),
    ("Quote someone", "> @alice\n> I think we should meet on Friday."),
    ("Plain quote", "> Just a quote, no name."),
    ("Inline code", "Run `pip install -e .` first."),
    ("Code block", "```\nprint(\"hello\")\n```"),
    ("List", "- apples\n- pears\n\n1. first\n2. second"),
    ("Heading", "## A heading"),
    ("Table", "Name | Posts\n--- | ---\nalice | 12\nbob | 3"),
    ("Line break", "Lines you break\nstay broken."),
]
BBCODE_EXAMPLES = [
    ("Bold, italic, underline", "[b]bold[/b], [i]italic[/i] and [u]underlined[/u]"),
    ("Strikethrough", "[s]no longer true[/s]"),
    ("Spoiler", "[spoiler]The killer is the butler.[/spoiler]"),
    ("Spoiler with title", "[spoiler=Ending]They all lived happily ever after.[/spoiler]"),
    ("Link", "[url=https://example.com]fedibbs[/url] or [url]https://example.com[/url]"),
    ("Image", "[img]/static/sample.svg[/img]"),
    ("Mention someone", "Thanks @alice! (or @bob@other.server)"),
    ("Quote someone", "[quote=alice]I think we should meet on Friday.[/quote]"),
    ("Plain quote", "[quote]Just a quote, no name.[/quote]"),
    ("Code", "[code]print(\"hello\")[/code]"),
    ("List", "[list]\n[*]apples\n[*]pears\n[/list]"),
    ("Numbered list", "[list=1]\n[*]first\n[*]second\n[/list]"),
]


@router.get("/help/formatting")
def formatting_help(request: Request, user: User | None = Depends(current_user)):
    from ..content import render as render_source

    def example_profile(handle: str) -> str:   # pretend every name exists, to show what a mention looks like
        return "/u/" + handle

    sections = [
        ("markdown", "Markdown", [(lbl, src, render_source(src, "markdown", example_profile))
                                  for lbl, src in MARKDOWN_EXAMPLES]),
        ("bbcode", "BBCode", [(lbl, src, render_source(src, "bbcode", example_profile))
                              for lbl, src in BBCODE_EXAMPLES]),
    ]
    return render(request, "formatting_help.html", user, sections=sections)


# ---- moderation log & admin -----------------------------------------------------------------


@router.get("/modlog")
def modlog_page(request: Request, db: Session = Depends(get_db), user: User | None = Depends(current_user)):
    entries = db.scalars(select(ModLogEntry).order_by(ModLogEntry.created_at.desc()).limit(200)).all()
    return render(request, "modlog.html", user, entries=entries)


@router.get("/admin")
def admin_page(request: Request, q: str = "", db: Session = Depends(get_db), user: User = Depends(require_user)):
    if not user.is_admin:
        raise HTTPException(403, "Admins only.")
    users_q = select(User).order_by(User.local.desc(), User.created_at.desc()).limit(100)
    if q:
        users_q = users_q.where(or_(User.username.like(f"%{q}%"), User.domain.like(f"%{q}%")))
    users = db.scalars(users_q).all()
    blocks = db.scalars(select(InstanceBlock).order_by(InstanceBlock.domain)).all()
    delivery_stats = dict(db.execute(select(Delivery.status, func.count()).group_by(Delivery.status)).all())
    failed = db.scalars(select(Delivery).where(Delivery.status != "done")
                        .order_by(Delivery.id.desc()).limit(20)).all()
    return render(request, "admin.html", user, users=users, blocks=blocks, q=q,
                  delivery_stats=delivery_stats, failed=failed)


@router.post("/admin/users/{user_id}", dependencies=[Depends(verify_csrf)])
def admin_user_action(request: Request, user_id: int, action: str = Form(...), reason: str = Form(""),
                      db: Session = Depends(get_db), user: User = Depends(require_user)):
    target = db.get(User, user_id)
    if target is None:
        raise HTTPException(404)
    fn = {
        "suspend": lambda: services.set_suspended(db, user, target, True, reason),
        "unsuspend": lambda: services.set_suspended(db, user, target, False, reason),
        "make_admin": lambda: services.set_admin(db, user, target, True),
        "remove_admin": lambda: services.set_admin(db, user, target, False),
    }.get(action)
    if fn is None:
        raise HTTPException(400)
    if _try(request, fn):
        flash(request, f"{action.replace('_', ' ').capitalize()}: {target.handle}")
    return redirect("/admin")


@router.post("/admin/blocks", dependencies=[Depends(verify_csrf)])
def admin_blocks(request: Request, domain: str = Form(...), reason: str = Form(""), action: str = Form("block"),
                 db: Session = Depends(get_db), user: User = Depends(require_user)):
    if action == "unblock":
        ok = _try(request, services.unblock_domain, db, user, domain)
    else:
        ok = _try(request, services.block_domain, db, user, domain, reason)
    if ok:
        flash(request, f"{action.capitalize()}ed {domain}.")
    return redirect("/admin")


@router.post("/admin/deliveries/retry", dependencies=[Depends(verify_csrf)])
def admin_retry(request: Request, db: Session = Depends(get_db), user: User = Depends(require_user)):
    services.require_admin(user)
    from sqlalchemy import update
    from ..models import utcnow
    db.execute(update(Delivery).where(Delivery.status == "failed")
               .values(status="pending", attempts=0, next_attempt_at=utcnow()))
    db.commit()
    worker.wake()
    flash(request, "Requeued failed deliveries.")
    return redirect("/admin")
