"""HTML pages. Actor/object URLs also serve ActivityPub JSON via content negotiation."""

from __future__ import annotations

import math

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import HTMLResponse, RedirectResponse, Response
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

THREADS_PER_PAGE = 30
POSTS_PER_PAGE = 50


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
    recent = db.scalars(
        select(Thread).where(Thread.deleted.is_(False)).order_by(Thread.last_activity_at.desc()).limit(15)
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


@router.get("/register")
def register_form(request: Request, user: User | None = Depends(current_user)):
    return render(request, "auth.html", user, mode="register")


@router.post("/register", dependencies=[Depends(verify_csrf)])
def register(request: Request, username: str = Form(...), password: str = Form(...),
             display_name: str = Form(""), db: Session = Depends(get_db)):
    if not settings.open_signups:
        raise HTTPException(403, "Registration is closed.")
    try:
        new = services.register(db, username, password, display_name)
    except ServiceError as e:
        flash(request, e.message, "error")
        return render(request, "auth.html", None, mode="register", status_code=400, username=username)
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
    pages = max(1, math.ceil(total / THREADS_PER_PAGE))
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
    return render(request, "thread_new.html", user, sf=sf)


@router.post("/f/{handle}/new", dependencies=[Depends(verify_csrf)])
def new_thread(request: Request, handle: str, title: str = Form(""), body: str = Form(""),
               db: Session = Depends(get_db), user: User = Depends(require_user)):
    sf = get_subforum_or_404(db, handle)
    try:
        thread = services.create_thread(db, user, sf, title, body)
    except ServiceError as e:
        flash(request, e.message, "error")
        return render(request, "thread_new.html", user, sf=sf, title=title, body=body, status_code=e.status)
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
def thread_page(request: Request, thread_id: int, page: int = 1, db: Session = Depends(get_db),
                user: User | None = Depends(current_user)):
    thread = get_thread_or_404(db, thread_id)
    if wants_activitypub(request.headers.get("accept")):
        return ap_views.thread_json(thread)
    sf = thread.subforum
    is_mod = services.is_moderator(db, user, sf)
    if thread.deleted and not is_mod:
        raise HTTPException(410, "This thread was deleted.")
    base = select(Post).where(Post.thread_id == thread.id)
    total = db.scalar(select(func.count()).select_from(base.subquery()))
    pages = max(1, math.ceil(total / POSTS_PER_PAGE))
    page = min(max(1, page), pages)
    posts = db.scalars(base.order_by(Post.created_at, Post.id)
                       .offset((page - 1) * POSTS_PER_PAGE).limit(POSTS_PER_PAGE)).all()
    can_reply = False
    reply_block = None
    if user:
        try:
            services.check_can_reply(db, user, thread)
            can_reply = True
        except ServiceError as e:
            reply_block = e.message
    return render(request, "thread.html", user, thread=thread, sf=sf, posts=posts, page=page, pages=pages,
                  is_mod=is_mod, can_reply=can_reply, reply_block=reply_block)


@router.post("/t/{thread_id}/reply", dependencies=[Depends(verify_csrf)])
def reply(request: Request, thread_id: int, body: str = Form(""), parent_id: int | None = Form(None),
          db: Session = Depends(get_db), user: User = Depends(require_user)):
    thread = get_thread_or_404(db, thread_id)
    parent = db.get(Post, parent_id) if parent_id else None
    try:
        post = services.create_reply(db, user, thread, body, parent)
    except ServiceError as e:
        flash(request, e.message, "error")
        return redirect(f"/t/{thread.id}")
    total = db.scalar(select(func.count()).select_from(Post).where(Post.thread_id == thread.id))
    last_page = max(1, math.ceil(total / POSTS_PER_PAGE))
    return redirect(f"/t/{thread.id}?page={last_page}#p{post.id}")


@router.get("/t/{thread_id}/edit")
def edit_thread_form(request: Request, thread_id: int, db: Session = Depends(get_db),
                     user: User = Depends(require_user)):
    thread = get_thread_or_404(db, thread_id)
    if thread.author_id != user.id:
        raise HTTPException(403)
    return render(request, "edit.html", user, kind="thread", item=thread, action=f"/t/{thread.id}/edit")


@router.post("/t/{thread_id}/edit", dependencies=[Depends(verify_csrf)])
def edit_thread(request: Request, thread_id: int, title: str = Form(""), body: str = Form(""),
                db: Session = Depends(get_db), user: User = Depends(require_user)):
    thread = get_thread_or_404(db, thread_id)
    _try(request, services.edit_thread, db, user, thread, title, body)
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
    page = index // POSTS_PER_PAGE + 1
    return redirect(f"/t/{post.thread_id}?page={page}#p{post.id}")


@router.get("/p/{post_id}/edit")
def edit_post_form(request: Request, post_id: int, db: Session = Depends(get_db),
                   user: User = Depends(require_user)):
    post = get_post_or_404(db, post_id)
    if post.author_id != user.id:
        raise HTTPException(403)
    return render(request, "edit.html", user, kind="post", item=post, action=f"/p/{post.id}/edit")


@router.post("/p/{post_id}/edit", dependencies=[Depends(verify_csrf)])
def edit_post(request: Request, post_id: int, body: str = Form(""), db: Session = Depends(get_db),
              user: User = Depends(require_user)):
    post = get_post_or_404(db, post_id)
    _try(request, services.edit_post, db, user, post, body)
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
def user_page(request: Request, handle: str, db: Session = Depends(get_db),
              user: User | None = Depends(current_user)):
    if wants_activitypub(request.headers.get("accept")) and "@" not in handle:
        return ap_views.user_json(db, handle.lower())
    profile = get_user_or_404(db, handle)
    threads = db.scalars(select(Thread).where(Thread.author_id == profile.id, Thread.deleted.is_(False))
                         .order_by(Thread.created_at.desc()).limit(20)).all()
    posts = db.scalars(select(Post).where(Post.author_id == profile.id, Post.deleted.is_(False))
                       .order_by(Post.created_at.desc()).limit(20)).all()
    return render(request, "user.html", user, profile=profile, threads=threads, posts=posts)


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


# ---- live preview ---------------------------------------------------------------------------


@router.post("/preview", dependencies=[Depends(verify_csrf)])
def preview(body: str = Form(""), user: User = Depends(require_user)):
    """Render a draft exactly as it will appear once posted (same Markdown + sanitizer)."""
    from ..content import render_markdown
    html = render_markdown(body[:services.MAX_BODY]) if body.strip() else ""
    return HTMLResponse(html, headers={"Cache-Control": "no-store"})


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
