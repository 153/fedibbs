"""HTML pages. Actor/object URLs also serve ActivityPub JSON via content negotiation."""

from __future__ import annotations

import math
import re
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse, Response
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from .. import i18n, services, themes, urls
from ..i18n import N_, _, ngettext
from ..ap import comments
from ..ap import routes as ap_views
from ..ap import wants_activitypub
from ..ap.delivery import worker
from ..ap.fetch import FetchError, get_actor, resolve_handle_or_url
from ..ap import inbox as poll_inbox
from ..ap.inbox import backfill_running, find_held, resolve_reference, start_backfill
from ..config import settings
from ..db import get_db
from ..models import (
    Category,
    UserGroup,
    UserGroupMember,
    SubforumGroupRule,
    SubforumTag,
    SubforumLogo,
    Avatar,
    Delivery,
    InstanceBlock,
    Notification,
    ModLogEntry,
    Post,
    Report,
    UserNote,
    Subforum,
    SubforumBan,
    SubforumModerator,
    Subscription,
    Thread,
    User,
)
from ..security import verify_password
from ..services import ServiceError
from .deps import (ACCENT_COOKIE, THEME_COOKIE, LoginRequired, current_user, flash, log_in, render, require_user, sf_path, show_nsfw, user_path,
                   verify_csrf)

router = APIRouter()

# Page sizes come from the config (threads_per_page, posts_per_page, ...).
# In a thread, the opening post counts as the first post of page 1.


def _pages(total: int, per_page: int) -> int:
    return max(1, math.ceil(total / per_page))


def _thread_page_of(reply_index: int) -> int:
    """Page of a thread showing the reply at 0-based `reply_index` (the opening post is post 0)."""
    return (reply_index + 1) // settings.posts_per_page + 1


def redirect(url: str) -> RedirectResponse:
    return RedirectResponse(url, status_code=303)


def _split_handle(handle: str) -> tuple[str, str | None]:
    if "@" in handle:
        name, domain = handle.split("@", 1)
        return name.lower(), domain.lower()
    return handle.lower(), None


def _read_check(db: Session, viewer: User | None, sf: Subforum, ask_login: bool = True) -> None:
    """Refuse a subforum (and what's in it) to someone who can't read it. A guest where members
    can read is sent to log in (or, with `ask_login` off, as for feeds, refused)."""
    if services.can_read_subforum(db, viewer, sf):
        return
    if viewer is None and all(p.visibility in ("public", "local", "members")
                              for p in [sf, *services.subforum_trail(sf)]):
        if ask_login:
            raise LoginRequired()
        raise HTTPException(403, _("Log in to read this subforum."))
    raise HTTPException(404, _("No such subforum."))


def get_subforum_or_404(db: Session, handle: str, viewer: User | None, ask_login: bool = True) -> Subforum:
    # Names here are lower case; elsewhere they may not be (Lemmy's "Gardening"), so match any case.
    name, domain = _split_handle(handle)
    q = select(Subforum).where(func.lower(Subforum.name) == name)
    q = q.where(Subforum.local.is_(True)) if domain is None or domain == settings.domain.lower() \
        else q.where(Subforum.domain == domain, Subforum.local.is_(False))
    sf = db.scalar(q)
    if sf is None:
        raise HTTPException(404, _("No such subforum."))
    _read_check(db, viewer, sf, ask_login)
    return sf


def _remote_handle(handle: str) -> tuple[str, str] | None:
    name, domain = _split_handle(handle)
    return (name, domain) if domain and domain != settings.domain.lower() else None


def _look_up_instead(request: Request, handle: str, user: User | None, prefix: str, what: str) -> Response:
    """For /f/name@server or /u/name@server we haven't fetched yet: look it up through search
    (which fetches it and comes back here), or ask a guest to log in, as search does."""
    if user is None:
        raise HTTPException(404, _("This forum hasn't been fetched to this server yet. Log in to look up "
                                   "forums on other servers.") if what == "forum" else
                            _("This user hasn't been fetched to this server yet. Log in to look up "
                              "users on other servers."))
    return redirect("/search?" + urlencode({"q": prefix + handle}))


def _subforum_or_look_up(request: Request, db: Session, handle: str, user: User | None):
    try:
        return get_subforum_or_404(db, handle, user)
    except HTTPException:
        if _remote_handle(handle) is None:
            raise
        return _look_up_instead(request, handle, user, "!", "forum")


def _user_or_look_up(request: Request, db: Session, handle: str, user: User | None):
    try:
        return get_user_or_404(db, handle)
    except HTTPException:
        if _remote_handle(handle) is None:
            raise
        return _look_up_instead(request, handle, user, "@", "user")


def get_user_or_404(db: Session, handle: str) -> User:
    name, domain = _split_handle(handle)
    q = select(User).where(func.lower(User.username) == name)
    q = q.where(User.local.is_(True)) if domain is None or domain == settings.domain.lower() \
        else q.where(User.domain == domain, User.local.is_(False))
    u = db.scalar(q)
    if u is None:
        raise HTTPException(404, _("No such user."))
    return u


def get_thread_or_404(db: Session, thread_id: int, viewer: User | None, ask_login: bool = True) -> Thread:
    t = db.get(Thread, thread_id)
    if t is None:
        raise HTTPException(404, _("No such thread."))
    _read_check(db, viewer, t.subforum, ask_login)
    return t


def get_post_or_404(db: Session, post_id: int, viewer: User | None) -> Post:
    p = db.get(Post, post_id)
    if p is None:
        raise HTTPException(404, _("No such post."))
    _read_check(db, viewer, p.thread.subforum)
    return p


def _read_attachments(uploads: list[UploadFile] | None) -> list:
    """The checked files from a form's attachment field (empty entries skipped)."""
    from ..uploads import UploadError, process_upload
    chosen = [u for u in uploads or () if u is not None and u.filename]
    if len(chosen) > settings.max_attachments:
        n = settings.max_attachments
        raise ServiceError(ngettext("A post can have up to %(num)s attachment.",
                                    "A post can have up to %(num)s attachments.", n))
    files = []
    for upload in chosen:
        raw = upload.file.read(settings.upload_max_bytes + 1)
        try:
            files.append(process_upload(upload.filename, raw))
        except UploadError as e:
            raise ServiceError(f"{upload.filename}: {e}" if len(chosen) > 1 else str(e)) from None
    return files


def _chose_file(uploads: list[UploadFile] | None) -> bool:
    return any(u is not None and u.filename for u in uploads or ())


def _draft_context(db: Session, user: User, key: str, load: bool, discard_to: str) -> dict:
    """Template values for a compose form: the saved draft (if any), and whether to fill the form with it."""
    draft = services.get_draft(db, user, key)
    return {"draft": draft, "draft_loaded": bool(draft and load), "draft_key": key, "draft_next": discard_to}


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
    if wants_activitypub(request.headers.get("accept")):
        return ap_views.get_site_actor()
    counts = dict(db.execute(
        select(Thread.subforum_id, func.count()).where(Thread.deleted.is_(False)).group_by(Thread.subforum_id)
    ).all())
    groups = services.front_page_groups(db, user)
    local = [sf for _, sfs in groups for sf in sfs]
    featured_remote = services.front_page_remote(db, show_nsfw(request, user))
    children = services.child_subforums(db, [sf.id for sf in local], user)
    if not show_nsfw(request, user):
        children = {k: [c for c in v if not c.nsfw] for k, v in children.items()}
    subscribed_ids: set[int] = set()
    remote = []
    if user:
        subs = db.scalars(select(Subscription).where(Subscription.user_id == user.id)).all()
        subscribed_ids = {s.subforum_id for s in subs}
        remote = [s.subforum for s in subs if not s.subforum.local]
    # Only this server's own subforums; followed remote subforums have their own pages.
    recent = db.scalars(
        select(Thread).join(Subforum, Subforum.id == Thread.subforum_id)
        .where(Thread.deleted.is_(False), Subforum.local.is_(True), Subforum.deleted.is_(False),
               Thread.author_id.not_in(services.ignored_by(user)), services.readable(db, user),
               *([] if show_nsfw(request, user) else [Subforum.nsfw.is_(False), Thread.nsfw.is_(False)]))
        .order_by(Thread.last_activity_at.desc()).limit(15)
    ).all()
    featured_ids = {sf.id for sf in featured_remote}
    remote = [sf for sf in remote if sf.id not in featured_ids]      # shown once, in the featured table
    return render(request, "index.html", user, groups=groups, local=local, remote=remote, counts=counts, children=children,
                  featured_remote=featured_remote,
                  subscribed_ids=subscribed_ids, recent=recent, unread=_unread_map(db, user, recent),
                  last_replies=services.last_replies(db, recent),
                  unread_sf=services.subforums_with_unread(
                      db, user, [sf.id for sf in (*local, *remote, *featured_remote,
                                                  *(c for v in children.values() for c in v))]))


SEARCH_PER_PAGE = 20


@router.get("/search")
def search(request: Request, q: str = "", f: str = "", by: str = "", sort: str = "relevance", page: int = 1,
           db: Session = Depends(get_db), user: User | None = Depends(current_user)):
    from .. import search as fts
    q = q.strip()
    results_sf, hits, total, error = [], [], 0, None
    sf_filter = author = None
    if q and not any(ch.isspace() for ch in q) and ("@" in q or q.startswith(("http://", "https://"))):
        guest_remote = user is None and not urls.is_local(q)
        held = find_held(db, q) if guest_remote and q.startswith(("http://", "https://")) else None
        if guest_remote and held is None:
            error = _("Log in to look up remote subforums, users and threads.")
        else:
            try:
                found = held or resolve_reference(db, q)
                db.commit()
            except FetchError as e:
                db.rollback()
                error = _("Could not resolve %(address)s: %(problem)s", address=q, problem=e)
            else:
                if isinstance(found, Subforum):
                    return redirect(sf_path(found))
                if isinstance(found, User):
                    return redirect(user_path(found))
                thread = found if isinstance(found, Thread) else found.thread
                if found.deleted or thread.deleted:
                    error = _("%(address)s was deleted or is waiting for a moderator's approval.", address=q)
                else:
                    return redirect(f"/t/{found.id}" if isinstance(found, Thread) else f"/p/{found.id}")
    elif q:
        sort = "new" if sort == "new" else "relevance"
        if f:
            try:
                sf_filter = get_subforum_or_404(db, f.strip().lstrip("!"), user)
            except HTTPException:
                error = _("No subforum %(name)s here.", name=f)
        if by and error is None:
            name, domain = _split_handle(by.strip().lstrip("@"))
            uq = select(User).where(func.lower(User.username) == name)
            uq = uq.where(User.local.is_(True)) if domain is None or domain == settings.domain.lower()                 else uq.where(User.domain == domain)
            author = db.scalar(uq)
            if author is None:
                error = _("No user %(name)s known here.", name=by)
        if error is None:
            if page == 1 and sf_filter is None and author is None:
                like = f"%{q}%"
                hidden_sf = services.hidden_subforum_ids(db, user)
                results_sf = db.scalars(select(Subforum).where(or_(Subforum.name.like(like), Subforum.title.like(like)),
                                                               Subforum.deleted.is_(False), Subforum.id.not_in(hidden_sf),
                                                               *([] if show_nsfw(request, user) else [Subforum.nsfw.is_(False)]))
                                        .limit(20)).all()
            page = max(1, page)
            hits, total = fts.search(db, q, subforum_id=sf_filter.id if sf_filter else None,
                                     author_id=author.id if author else None, sort=sort,
                                     ignoring=user.id if user else None, hide_nsfw=not show_nsfw(request, user),
                                     hidden_subforums=services.hidden_subforum_ids(db, user),
                                     offset=(page - 1) * SEARCH_PER_PAGE, limit=SEARCH_PER_PAGE)
    params = {"q": q, "f": f, "by": by, "sort": sort if sort == "new" else ""}
    base = "/search?" + urlencode({k: v for k, v in params.items() if v})
    return render(request, "search.html", user, q=q, f=f, by=by, sort=sort, results_sf=results_sf, hits=hits,
                  total=total, page=page, pages=_pages(total, SEARCH_PER_PAGE), base=base, error=error,
                  unread=_unread_map(db, user, [h.thread for h in hits]))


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
        raise HTTPException(404, _("That captcha has expired. Reload the sign-up page."))
    return Response(png, media_type="image/png", headers={"Cache-Control": "no-store"})


@router.post("/register", dependencies=[Depends(verify_csrf)])
def register(request: Request, username: str = Form(...), password: str = Form(...),
             display_name: str = Form(""), captcha_answer: str = Form("", alias="captcha"),
             wants_nsfw: bool = Form(False, alias="show_nsfw"), db: Session = Depends(get_db)):
    if not settings.open_signups:
        raise HTTPException(403, _("Registration is closed."))
    if settings.captcha:
        from .. import captcha
        # Each challenge can be tried once: a wrong answer gets a new image.
        if not captcha.check(request.session.pop("captcha", None), captcha_answer):
            flash(request, _("The characters didn't match the image. Please try the new one."), "error")
            return _register_page(request, None, status_code=400, username=username, display_name=display_name)
    try:
        new = services.register(db, username, password, display_name)
    except ServiceError as e:
        flash(request, e.message, "error")
        return _register_page(request, None, status_code=400, username=username, display_name=display_name)
    if wants_nsfw:
        new.show_nsfw = True
        db.commit()
    services.note_address(db, new, _client_address(request), registering=True)
    log_in(request, new)
    flash(request, _("Welcome, %(name)s!", name=new.username) + (" " + _("You are the instance admin.") if new.is_admin else ""))
    return redirect("/")


@router.get("/login")
def login_form(request: Request, user: User | None = Depends(current_user)):
    return render(request, "auth.html", user, mode="login")


def _client_address(request: Request) -> str:
    return request.client.host if request.client else "unknown"


@router.post("/login", dependencies=[Depends(verify_csrf)])
def login(request: Request, username: str = Form(...), password: str = Form(...), next: str = Form("/"),
          db: Session = Depends(get_db)):
    from ..ratelimit import account_failures, address_failures, wait_message
    name = username.strip().lower()[:64]
    address = _client_address(request)
    account_key, address_key = (address, name), (address,)
    wait = max(account_failures.retry_after(account_key), address_failures.retry_after(address_key))
    if wait:
        flash(request, wait_message(wait), "error")
        response = render(request, "auth.html", None, mode="login", status_code=429, username=username)
        response.headers["Retry-After"] = str(wait)
        return response
    u = db.scalar(select(User).where(User.local.is_(True), User.username == name))
    if u is None or not verify_password(password, u.password_hash):
        account_failures.fail(account_key)
        address_failures.fail(address_key)
        flash(request, _("Wrong username or password."), "error")
        return render(request, "auth.html", None, mode="login", status_code=400, username=username)
    account_failures.clear(account_key)
    if u.is_suspended:
        flash(request, _("This account is suspended."), "error")
        return render(request, "auth.html", None, mode="login", status_code=403)
    services.note_address(db, u, address)
    log_in(request, u)
    safe_next = next if next.startswith("/") and not next.startswith("//") and "\\" not in next else "/"
    return redirect(safe_next)


@router.post("/logout", dependencies=[Depends(verify_csrf)])
def logout(request: Request):
    request.session.clear()
    return redirect("/")


# ---- subforums ------------------------------------------------------------------------


@router.get("/new-subforum")
def new_subforum_form(request: Request, parent: int | None = None, db: Session = Depends(get_db),
                      user: User = Depends(require_user)):
    return render(request, "subforum_new.html", user, parents=services.parent_choices(db, user),
                  visibilities=services.VISIBILITIES, all_groups=services.user_groups(db),
                  form={"parent_id": parent} if parent else None)


@router.post("/new-subforum", dependencies=[Depends(verify_csrf)])
def new_subforum(request: Request, name: str = Form(...), title: str = Form(""), description: str = Form(""),
                 restricted: bool = Form(False), nsfw: bool = Form(False), parent_id: str = Form(""),
                 visibility: str = Form("public"), read_group_id: list[int] = Form([]),
                 db: Session = Depends(get_db), user: User = Depends(require_user)):
    parent = db.get(Subforum, int(parent_id)) if parent_id.isdigit() else None
    try:
        if parent_id and parent is None:
            raise ServiceError(_("That subforum no longer exists."))
        if visibility != "public":
            services.require_admin(user)
            if visibility not in services.VISIBILITIES:
                raise ServiceError(_("Choose who can read it."))
            if visibility == "groups" and not read_group_id:
                raise ServiceError(_("Choose at least one group that can read it."))
        sf = services.create_subforum(db, user, name, title, description, restricted, nsfw, parent=parent)
        if visibility != "public":
            services.set_visibility(db, user, sf, visibility, read_group_id)
    except ServiceError as e:
        db.rollback()
        flash(request, e.message, "error")
        return render(request, "subforum_new.html", user, status_code=400, parents=services.parent_choices(db, user),
                      visibilities=services.VISIBILITIES, all_groups=services.user_groups(db),
                      form={"name": name, "title": title, "description": description, "visibility": visibility,
                            "read_groups": set(read_group_id),
                            "restricted": restricted, "nsfw": nsfw, "parent_id": parent.id if parent else None})
    return redirect(sf_path(sf))


def _unread_map(db: Session, user: User | None, threads) -> dict[int, bool]:
    """{thread id: unread?} for a logged-in user; empty (no read/unread styling) otherwise."""
    if user is None:
        return {}
    ids = services.unread_thread_ids(db, user, threads)
    return {t.id: t.id in ids for t in threads}


@router.get("/unread")
def unread_page(request: Request, page: int = 1, db: Session = Depends(get_db), user: User = Depends(require_user)):
    _, total = services.unread_threads(db, user, 0, 0)
    pages = _pages(total, settings.threads_per_page)
    page = min(max(1, page), pages)
    threads, _ = services.unread_threads(db, user, (page - 1) * settings.threads_per_page, settings.threads_per_page)
    return render(request, "unread.html", user, threads=threads, total=total, page=page, pages=pages,
                  last_replies=services.last_replies(db, threads), unread={t.id: True for t in threads})


@router.post("/unread/mark-read", dependencies=[Depends(verify_csrf)])
def mark_everything_read(request: Request, db: Session = Depends(get_db), user: User = Depends(require_user)):
    services.mark_everything_read(db, user)
    flash(request, _("Marked everything read."))
    return redirect("/unread")


@router.post("/f/{handle}/mark-read", dependencies=[Depends(verify_csrf)])
def mark_subforum_read(request: Request, handle: str, db: Session = Depends(get_db),
                       user: User = Depends(require_user)):
    sf = get_subforum_or_404(db, handle, user)
    services.mark_subforum_read(db, user, sf)
    flash(request, _("Marked all threads in %(name)s read.", name=sf.title or sf.name))
    return redirect(sf_path(sf))


@router.get("/f/{handle}")
def subforum_page(request: Request, handle: str, page: int = 1, tag: str = "", db: Session = Depends(get_db),
                  user: User | None = Depends(current_user)):
    if wants_activitypub(request.headers.get("accept")) and "@" not in handle:
        return ap_views.subforum_json(db, handle.lower())
    sf = _subforum_or_look_up(request, db, handle, user)
    if isinstance(sf, Response):
        return sf
    if sf.deleted and not _is_admin(user):
        raise HTTPException(410, _("This subforum was deleted."))
    is_mod = services.is_moderator(db, user, sf)
    if sf.nsfw and not show_nsfw(request, user) and not is_mod:
        return render(request, "nsfw_gate.html", user, sf=sf)
    base = select(Thread).where(Thread.subforum_id == sf.id, Thread.deleted.is_(False),
                                Thread.author_id.not_in(services.ignored_by(user)))
    tags = services.subforum_tags(db, sf) if sf.local else []
    active_tag = next((t for t in tags if str(t.id) == tag), None)
    if active_tag is not None:
        base = base.where(Thread.tag_id == active_tag.id)
    hidden_nsfw = 0
    if not show_nsfw(request, user) and not is_mod:
        hidden_nsfw = db.scalar(select(func.count()).select_from(base.where(Thread.nsfw.is_(True)).subquery()))
        base = base.where(Thread.nsfw.is_(False))
    total = db.scalar(select(func.count()).select_from(base.subquery()))
    pages = _pages(total, settings.threads_per_page)
    page = min(max(1, page), pages)
    threads = db.scalars(base.order_by(Thread.pinned.desc(), Thread.last_activity_at.desc())
                         .offset((page - 1) * settings.threads_per_page).limit(settings.threads_per_page)).all()
    sub = None
    if user:
        sub = db.scalar(select(Subscription).where(Subscription.subforum_id == sf.id,
                                                   Subscription.user_id == user.id))
    mods = db.scalars(select(User).join(SubforumModerator, SubforumModerator.user_id == User.id)
                      .where(SubforumModerator.subforum_id == sf.id)).all()
    followers = db.scalar(select(func.count()).select_from(Subscription)
                          .where(Subscription.subforum_id == sf.id, Subscription.accepted.is_(True)))
    children = services.child_subforums(db, [sf.id], user).get(sf.id, []) if sf.local else []
    if not show_nsfw(request, user):
        children = [c for c in children if not c.nsfw]
    child_counts = dict(db.execute(
        select(Thread.subforum_id, func.count()).where(Thread.deleted.is_(False),
                                                       Thread.subforum_id.in_([c.id for c in children]))
        .group_by(Thread.subforum_id)).all()) if children else {}
    grandchildren = services.child_subforums(db, [c.id for c in children], user)
    return render(request, "subforum.html", user, sf=sf, css_from=sf, threads=threads, page=page, pages=pages, sub=sub,
                  children=children, child_counts=child_counts, grandchildren=grandchildren,
                  bulk=is_mod and sf.local and not sf.deleted, bulk_open=request.query_params.get("select") == "1",
                  tags=tags, active_tag=active_tag,
                  move_targets=services.move_targets(db, user, sf) if is_mod and sf.local else [],
                  unread_children=services.subforums_with_unread(db, user, [c.id for c in children]),
                  last_replies=services.last_replies(db, threads),
                  unread=_unread_map(db, user, threads),
                  mods=mods, followers=followers, is_mod=is_mod, hidden_nsfw=hidden_nsfw,
                  banned=bool(user and services.is_banned(db, user, sf)),
                  refresh_wait=_refresh_wait(request, user, sf),
                  fetching=not sf.local and backfill_running(sf.id),
                  listed_server=None if sf.local else _listed_server(db, sf.domain, user))


# ---- Atom feeds ------------------------------------------------------------------------------


def _feed_response(request: Request, body: bytes) -> Response:
    """Atom with an ETag, so feed readers polling an unchanged feed get a tiny 304."""
    import hashlib
    etag = '"' + hashlib.sha256(body).hexdigest()[:32] + '"'
    headers = {"ETag": etag, "Cache-Control": "public, max-age=300"}
    if etag in [t.strip() for t in request.headers.get("if-none-match", "").split(",")]:
        return Response(status_code=304, headers=headers)
    return Response(body, media_type="application/atom+xml; charset=utf-8", headers=headers)


def _is_admin(user: User | None) -> bool:
    return user is not None and user.local and user.is_admin and not user.is_suspended


def _nsfw_feed_check(request: Request, db: Session, nsfw: bool) -> bool:
    """Whether NSFW content may go in this feed. NSFW subforums' and threads' feeds only go to
    browsers logged in (or opted in) to see NSFW content; feed readers don't send the login cookie,
    so they get nothing. Returns True if the reader may see NSFW threads."""
    allowed = show_nsfw(request, current_user(request, db))
    if nsfw and not allowed:
        raise HTTPException(404, _("This is marked NSFW, so it has no public feed."))
    return allowed


@router.get("/f/{handle}/feed.atom")
def subforum_feed(request: Request, handle: str, db: Session = Depends(get_db)):
    from .. import feeds
    sf = get_subforum_or_404(db, handle, None, ask_login=False)    # feed readers don't log in
    if sf.deleted:
        raise HTTPException(410, _("This subforum was deleted."))
    nsfw_ok = _nsfw_feed_check(request, db, sf.nsfw)
    threads = db.scalars(select(Thread).where(Thread.subforum_id == sf.id, Thread.deleted.is_(False),
                                              *([] if nsfw_ok else [Thread.nsfw.is_(False)]))
                         .order_by(Thread.created_at.desc()).limit(feeds.FEED_THREADS)).all()
    return _feed_response(request, feeds.subforum_feed(sf, threads, sf_path(sf)))


@router.get("/t/{thread_id}/feed.atom")
def thread_feed(request: Request, thread_id: int, db: Session = Depends(get_db)):
    from .. import feeds
    thread = get_thread_or_404(db, thread_id, None, ask_login=False)   # feed readers don't log in
    if thread.deleted:
        raise HTTPException(410, _("This thread was deleted."))
    if thread.subforum.deleted:
        raise HTTPException(410, _("This subforum was deleted."))
    _nsfw_feed_check(request, db, thread.is_nsfw)
    posts = db.scalars(select(Post).where(Post.thread_id == thread.id, Post.deleted.is_(False))
                       .order_by(Post.created_at.desc(), Post.id.desc()).limit(feeds.FEED_POSTS)).all()
    return _feed_response(request, feeds.thread_feed(thread, posts))


@router.post("/f/{handle}/subscribe", dependencies=[Depends(verify_csrf)])
def subscribe(request: Request, handle: str, db: Session = Depends(get_db), user: User = Depends(require_user)):
    sf = get_subforum_or_404(db, handle, user)
    if _try(request, services.subscribe, db, user, sf):
        flash(request, _("Subscribed.") if sf.local else _("Follow request sent to the remote subforum."))
    return redirect(sf_path(sf))


@router.post("/f/{handle}/unsubscribe", dependencies=[Depends(verify_csrf)])
def unsubscribe(request: Request, handle: str, db: Session = Depends(get_db), user: User = Depends(require_user)):
    sf = get_subforum_or_404(db, handle, user)
    services.unsubscribe(db, user, sf)
    flash(request, _("Unsubscribed."))
    return redirect(sf_path(sf))


def _listed_server(db: Session, domain: str, user: User | None):
    from .discover import listed_server
    return listed_server(db, domain, user)


def _refresh_wait(request: Request, user: User | None, sf: Subforum) -> int:
    """Seconds before this reader may refresh this remote forum again. Site admins never wait."""
    from ..ratelimit import refresh_wait
    if sf.local or (user and user.is_admin):
        return 0
    return refresh_wait(sf.id, user.id if user else None, _client_address(request))


@router.post("/f/{handle}/refresh", dependencies=[Depends(verify_csrf)])
def refresh_remote(request: Request, handle: str, db: Session = Depends(get_db),
                   user: User | None = Depends(current_user)):
    from ..ratelimit import note_refresh, wait_text
    sf = get_subforum_or_404(db, handle, user)
    if not sf.local and not sf.deleted:
        address = _client_address(request)
        wait = _refresh_wait(request, user, sf)
        if wait:
            flash(request, _("This forum was refreshed recently. Try again in %(wait)s.", wait=wait_text(wait)), "error")
            return redirect(sf_path(sf))
        note_refresh(sf.id, user.id if user else None, address)
        try:
            get_actor(db, sf.ap_id, refresh=True)
            db.commit()
        except FetchError as e:
            flash(request, _("Refresh failed: %(problem)s", problem=e), "error")
        start_backfill(sf.id)       # the page shows that it's running, and updates when it's done
    return redirect(sf_path(sf))


@router.get("/f/{handle}/refresh-status")
def refresh_status(handle: str, db: Session = Depends(get_db)):
    """Whether this remote forum's recent threads are still being fetched (the page asks until done)."""
    sf = get_subforum_or_404(db, handle, None, ask_login=False)
    running = not sf.local and backfill_running(sf.id)
    return JSONResponse({"running": running}, headers={"Cache-Control": "no-store"})


def _crosspost_source(db: Session, user: User, thread_id: int) -> Thread | None:
    if not thread_id:
        return None
    thread = get_thread_or_404(db, thread_id, user)
    services.check_can_crosspost(db, user, thread)
    return thread


@router.get("/t/{thread_id}/crosspost")
def crosspost_form(request: Request, thread_id: int, to: int = 0, db: Session = Depends(get_db),
                   user: User = Depends(require_user)):
    """Choose where to crosspost a thread; then the usual form for a new thread there, filled in."""
    thread = _crosspost_source(db, user, thread_id)
    if thread is None:
        raise HTTPException(404, _("No such thread."))
    targets = services.crosspost_targets(db, user, thread)
    chosen = next((sf for sf in targets if sf.id == to), None)
    if chosen is not None:
        return redirect(f"{sf_path(chosen)}/new?crosspost={thread.id}")
    return render(request, "crosspost.html", user, thread=thread, sf=thread.subforum, targets=targets,
                  already=services.crossposts(db, user, thread))


@router.get("/f/{handle}/new")
def new_thread_form(request: Request, handle: str, draft: bool = False, crosspost: int = 0,
                    db: Session = Depends(get_db), user: User = Depends(require_user)):
    """`crosspost`: a thread to start from, whose page then links to the new one."""
    sf = get_subforum_or_404(db, handle, user)
    ctx = _draft_context(db, user, services.draft_key("thread", sf.id), draft, f"{sf_path(sf)}/new")
    fmt = user.post_format or "markdown"
    source = _crosspost_source(db, user, crosspost)
    if source is not None:
        ctx.update(crosspost=source, title=source.title, body=services.crosspost_text(user, source, fmt),
                   nsfw=source.is_nsfw)
    if ctx["draft_loaded"]:
        d = ctx["draft"]
        ctx.update(title=d.title or "", body=d.body, fmt=d.format or fmt)
    return render(request, "thread_new.html", user, sf=sf, durations=services.POLL_DURATIONS,
                  tags=services.tag_choices(db, user, sf) if sf.local else [],
                  is_mod=services.is_moderator(db, user, sf), **{"fmt": fmt, **ctx})


@router.post("/f/{handle}/new", dependencies=[Depends(verify_csrf)])
def new_thread(request: Request, handle: str, title: str = Form(""), body: str = Form(""),
               fmt: str = Form("markdown", alias="format"), subscribe: bool = Form(False),
               action: str = Form("post"), attachment: list[UploadFile] = File([]),
               poll_options: str = Form(""), poll_multiple: bool = Form(False), poll_duration: str = Form(""),
               nsfw: bool = Form(False), tag_id: str = Form(""), tag_name: str | None = Form(None),
               crosspost: int = Form(0),
               db: Session = Depends(get_db), user: User = Depends(require_user)):
    sf = get_subforum_or_404(db, handle, user)
    source = _crosspost_source(db, user, crosspost)
    key = services.draft_key("thread", sf.id)
    tag = None
    poll = services.PollSpec(poll_options, poll_multiple, poll_duration)
    poll_form = {"poll_options": poll_options, "poll_multiple": poll_multiple, "poll_duration": poll_duration}
    try:
        if action == "draft":
            services.save_draft(db, user, key, body, fmt, title=title)
            flash(request, _("Draft saved.") + (" " + _("Attachments aren't saved with drafts; attach the files again when you post.") if _chose_file(attachment) else ""))
            return redirect(f"{sf_path(sf)}/new?draft=1" + (f"&crosspost={source.id}" if source else ""))
        tag = _form_tag(db, user, sf, tag_id, tag_name)
        thread = services.create_thread(db, user, sf, title, body, fmt, _read_attachments(attachment),
                                        poll=None if poll.empty else poll, nsfw=nsfw, tag=tag,
                                        crosspost_of=source)
    except ServiceError as e:
        db.rollback()                        # a tag typed for it isn't kept
        tag = None if tag is None or tag_name is not None else db.get(SubforumTag, int(tag_id))
        flash(request, e.message, "error")
        ctx = _draft_context(db, user, key, False, f"{sf_path(sf)}/new")
        return render(request, "thread_new.html", user, sf=sf, title=title, body=body, fmt=fmt, crosspost=source,
                      subscribe=subscribe, nsfw=nsfw, status_code=e.status, durations=services.POLL_DURATIONS,
                      tags=services.tag_choices(db, user, sf) if sf.local else [], tag_id=tag.id if tag else None,
                      tag_name=tag_name, is_mod=services.is_moderator(db, user, sf),
                      **poll_form, **ctx)
    services.delete_draft(db, user, key)
    if subscribe:
        services.set_thread_subscription(db, user, thread, True)
    if thread.held:
        flash(request, _("Your thread is waiting for a moderator. It will appear once a moderator approves it."))
    return redirect(f"/t/{thread.id}")


# ---- moderation panel ---------------------------------------------------------------------


@router.get("/f/{handle}/mod")
def mod_panel(request: Request, handle: str, db: Session = Depends(get_db), user: User = Depends(require_user)):
    return _mod_panel(request, db, user, get_subforum_or_404(db, handle, user))


def _mod_panel(request: Request, db: Session, user: User, sf: Subforum, css: str | None = None,
               status_code: int = 200):
    """`css`: what was typed, when it couldn't be saved."""
    if not services.is_moderator(db, user, sf):
        raise HTTPException(403, _("Moderators only."))
    mods = db.scalars(select(SubforumModerator).where(SubforumModerator.subforum_id == sf.id)).all()
    bans = db.scalars(select(SubforumBan).where(SubforumBan.subforum_id == sf.id)
                      .order_by(SubforumBan.created_at.desc())).all()
    log = db.scalars(select(ModLogEntry).where(ModLogEntry.subforum_id == sf.id)
                     .order_by(ModLogEntry.created_at.desc()).limit(50)).all()
    open_here = db.scalar(select(func.count()).select_from(Report)
                          .where(Report.subforum_id == sf.id, Report.status == "open"))
    return render(request, "mod_panel.html", user, sf=sf, mods=mods, bans=bans, log=log, open_reports_here=open_here,
                  parents=services.parent_choices(db, user, sf), tags=services.subforum_tags(db, sf),
                  all_groups=services.user_groups(db), visibilities=services.VISIBILITIES,
                  kept_inside=not services.federates(sf) and sf.visibility == "public",
                  rule_ids={k: {g.id for g in services.rule_groups(db, sf, k)} for k in ("post", "reply", "read")},
                  tag_colours=services.TAG_COLOURS,
                  may_take_out=services.live_parent(sf) is None or services.is_moderator(db, user, sf.parent),
                  slow_choices=services.SLOW_MODE_CHOICES, css=sf.custom_css or "" if css is None else css,
                  durations=services.DURATIONS, status_code=status_code)


@router.post("/f/{handle}/mod/logo", dependencies=[Depends(verify_csrf)])
def mod_logo(request: Request, handle: str, logo: UploadFile | None = File(None), action: str = Form("upload"),
             db: Session = Depends(get_db), user: User = Depends(require_user)):
    from ..avatars import process_avatar
    sf = get_subforum_or_404(db, handle, user)
    if action == "remove":
        if _try(request, services.set_subforum_logo, db, user, sf, None):
            flash(request, _("Logo removed."))
    else:
        services.require_moderator(db, user, sf)
        raw = logo.file.read(settings.upload_max_bytes + 1) if logo is not None else b""
        if _try(request, lambda: services.set_subforum_logo(db, user, sf, process_avatar(raw))):
            flash(request, _("Logo saved."))
    return redirect(f"{sf_path(sf)}/mod#look")


@router.post("/f/{handle}/mod/css", dependencies=[Depends(verify_csrf)])
def mod_css(request: Request, handle: str, css: str = Form(""), db: Session = Depends(get_db),
            user: User = Depends(require_user)):
    sf = get_subforum_or_404(db, handle, user)
    try:
        services.set_subforum_css(db, user, sf, css)
    except ServiceError as e:
        if not services.is_moderator(db, user, sf):
            raise
        flash(request, e.message, "error")
        return _mod_panel(request, db, user, sf, css=css, status_code=e.status)
    flash(request, _("CSS saved.") if css.strip() else _("This subforum has no CSS of its own now."))
    return redirect(f"{sf_path(sf)}/mod#look")


@router.get("/f/{handle}/style.css", include_in_schema=False)
def subforum_stylesheet(handle: str, db: Session = Depends(get_db), user: User | None = Depends(current_user)):
    css = services.subforum_stylesheet(get_subforum_or_404(db, handle, user), None)
    if css is None:
        raise HTTPException(404, _("This subforum has no CSS of its own."))
    return Response(css, media_type="text/css", headers={"Cache-Control": "private, max-age=86400"})


@router.get("/subforum-logos/{logo_id}.png", include_in_schema=False)
def subforum_logo(logo_id: int, db: Session = Depends(get_db), user: User | None = Depends(current_user)):
    logo = db.get(SubforumLogo, logo_id)
    if logo is None or not services.can_read_subforum(db, user, logo.subforum):
        raise HTTPException(404, _("No such logo."))
    # A new id per upload, so it can be cached for good.
    return Response(logo.data, media_type="image/png",
                    headers=_FOREVER if logo.subforum.visibility == "public" else {"Cache-Control": "private, max-age=86400"})


def _resolve_target_user(db: Session, handle: str) -> User:
    handle = handle.strip().lstrip("@")
    if not handle:
        raise ServiceError(_("Enter a user handle."))
    if "@" not in handle or handle.split("@", 1)[1].lower() == settings.domain.lower():
        u = db.scalar(select(User).where(User.local.is_(True), User.username == handle.split("@")[0].lower()))
        if u is None:
            raise ServiceError(_("No local user named %(handle)s.", handle=handle))
        return u
    name, domain = handle.split("@", 1)
    known = db.scalar(select(User).where(func.lower(User.username) == name.lower(), User.domain == domain.lower()))
    if known is not None:      # so someone can be removed or banned when their server is down
        return known
    try:
        actor = resolve_handle_or_url(db, handle)
    except FetchError as e:
        raise ServiceError(_("Could not find %(handle)s: %(problem)s", handle=handle, problem=e))
    if not isinstance(actor, User):
        raise ServiceError(_("%(handle)s is not a user.", handle=handle))
    db.commit()
    return actor


@router.post("/f/{handle}/delete", dependencies=[Depends(verify_csrf)])
def delete_subforum(request: Request, handle: str, reason: str = Form(""), permanent: bool = Form(False),
                    confirm: str = Form(""), db: Session = Depends(get_db), user: User = Depends(require_user)):
    sf = get_subforum_or_404(db, handle, user)
    if not _try(request, services.delete_subforum, db, user, sf, reason, permanent, confirm):
        return redirect(f"{sf_path(sf)}/mod" if not sf.deleted else sf_path(sf))
    if permanent:
        flash(request, _("Deleted !%(name)s permanently. Its name stays taken.", name=sf.name))
        return redirect("/admin")
    flash(request, _("Deleted !%(name)s. Only admins can see it now; restore it from here or the Admin page.", name=sf.name))
    return redirect(sf_path(sf))


@router.post("/f/{handle}/restore", dependencies=[Depends(verify_csrf)])
def restore_subforum(request: Request, handle: str, db: Session = Depends(get_db), user: User = Depends(require_user)):
    sf = get_subforum_or_404(db, handle, user)
    if _try(request, services.restore_subforum, db, user, sf):
        flash(request, _("Restored !%(name)s.", name=sf.name))
    return redirect(sf_path(sf))


@router.post("/f/{handle}/mod/settings", dependencies=[Depends(verify_csrf)])
def mod_settings(request: Request, handle: str, title: str = Form(...), description: str = Form(""),
                 restricted: bool = Form(False), nsfw: bool = Form(False), db: Session = Depends(get_db),
                 user: User = Depends(require_user)):
    sf = get_subforum_or_404(db, handle, user)
    if _try(request, services.update_subforum, db, user, sf, title, description, restricted, nsfw):
        flash(request, _("Settings saved."))
    return redirect(f"{sf_path(sf)}/mod")


@router.post("/f/{handle}/bulk", dependencies=[Depends(verify_csrf)])
def bulk_moderate(request: Request, handle: str, action: str = Form(""), thread_id: list[int] = Form([]),
                  reason: str = Form(""), to: str = Form(""), page: int = Form(1), tag_id: str = Form(""),
                  db: Session = Depends(get_db), user: User = Depends(require_user)):
    """One moderation action on the threads ticked in a subforum's list."""
    sf = get_subforum_or_404(db, handle, user)
    dest = db.get(Subforum, int(to)) if to.isdigit() else None
    try:
        tag = db.get(SubforumTag, int(tag_id)) if tag_id.isdigit() else None
        done, errors = services.bulk_moderate(db, user, sf, thread_id, action, reason, dest, tag)
    except ServiceError as e:
        flash(request, e.message, "error")
    else:
        flash(request, _bulk_done(action, done, (dest.title or dest.name) if dest else tag.name if tag else "") if done
              else _("Nothing changed: the selected threads were already like that."))
        for err in errors[:5]:
            flash(request, err, "error")
    return redirect(sf_path(sf) + (f"?page={page}" if page > 1 else ""))


def _bulk_done(action: str, n: int, name: str) -> str:
    if action == "lock":
        return ngettext("Locked %(num)s thread.", "Locked %(num)s threads.", n)
    if action == "unlock":
        return ngettext("Unlocked %(num)s thread.", "Unlocked %(num)s threads.", n)
    if action == "pin":
        return ngettext("Pinned %(num)s thread.", "Pinned %(num)s threads.", n)
    if action == "unpin":
        return ngettext("Unpinned %(num)s thread.", "Unpinned %(num)s threads.", n)
    if action == "move":
        return ngettext("Moved %(num)s thread to %(name)s.", "Moved %(num)s threads to %(name)s.", n, name=name)
    if action == "merge":
        return ngettext("Merged %(num)s thread.", "Merged %(num)s threads.", n)
    if action == "tag":
        return ngettext("Tagged %(num)s thread %(name)s.", "Tagged %(num)s threads %(name)s.", n, name=name)
    if action == "untag":
        return ngettext("Removed the tag from %(num)s thread.", "Removed the tag from %(num)s threads.", n)
    return ngettext("Deleted %(num)s thread.", "Deleted %(num)s threads.", n)


def _bulk_replies_done(action: str, n: int) -> str:
    if action == "approve":
        return ngettext("Approved %(num)s reply.", "Approved %(num)s replies.", n)
    if action == "ban":
        return ngettext("Banned %(num)s person from this subforum.", "Banned %(num)s people from this subforum.", n)
    return ngettext("Deleted %(num)s reply.", "Deleted %(num)s replies.", n)


@router.post("/t/{thread_id}/bulk", dependencies=[Depends(verify_csrf)])
def bulk_moderate_posts(request: Request, thread_id: int, action: str = Form(""), post_id: list[int] = Form([]),
                        reason: str = Form(""), duration: str = Form(""), page: int = Form(1),
                        title: str = Form(""), to: str = Form(""), and_after: bool = Form(False),
                        db: Session = Depends(get_db), user: User = Depends(require_user)):
    """One moderation action on the replies ticked in a thread."""
    thread = get_thread_or_404(db, thread_id, user)
    try:
        if action == "split":
            dest = db.get(Subforum, int(to)) if to.isdigit() else None
            new = services.split_thread(db, user, thread, post_id, title, dest, and_after, reason)
            flash(request, ngettext("Split %(num)s reply off into this thread.",
                                    "Split %(num)s replies off into this thread.", new.reply_count + 1))
            return redirect(f"/t/{new.id}")
        done, errors = services.bulk_moderate_posts(db, user, thread, post_id, action, reason, duration)
    except ServiceError as e:
        flash(request, e.message, "error")
    else:
        flash(request, _bulk_replies_done(action, done) if done
              else _("Nothing changed: the selected replies were already like that."))
        for err in errors[:5]:
            flash(request, err, "error")
    return redirect(f"/t/{thread.id}" + (f"?page={page}" if page > 1 else ""))


@router.post("/f/{handle}/mod/tags", dependencies=[Depends(verify_csrf)])
def mod_tags(request: Request, handle: str, action: str = Form(...), tag_id: str = Form(""), name: str = Form(""),
             colour: str = Form("grey"), on: bool = Form(False), mod_only: bool = Form(False),
             db: Session = Depends(get_db),
             user: User = Depends(require_user)):
    """A subforum's thread tags: add, rename or recolour, reorder, delete; and whether one is needed."""
    sf = get_subforum_or_404(db, handle, user)
    if action == "add":
        if _try(request, services.add_tag, db, user, sf, name, colour, mod_only):
            flash(request, _("Added the tag “%(name)s”.", name=" ".join(name.split())))
    elif action == "open":
        if _try(request, services.set_open_tags, db, user, sf, on):
            flash(request, _("Members can add tags now.") if on else _("Only moderators add tags now."))
    elif action == "require":
        if _try(request, services.set_require_tag, db, user, sf, on):
            flash(request, _("New threads need a tag now.") if on else _("Tags are optional now."))
    else:
        tag = db.get(SubforumTag, int(tag_id)) if tag_id.isdigit() else None
        if tag is None or tag.subforum_id != sf.id:
            raise HTTPException(404, _("No such tag."))
        if action == "update":
            if _try(request, services.update_tag, db, user, tag, name, colour, mod_only):
                flash(request, _("Saved the tag."))
        elif action == "delete":
            label = tag.name
            if _try(request, services.delete_tag, db, user, tag):
                flash(request, _("Deleted the tag “%(name)s”. Its threads no longer have one.", name=label))
        elif action in ("up", "down"):
            _try(request, services.move_tag, db, user, tag, action)
        else:
            raise HTTPException(400)
    return redirect(f"{sf_path(sf)}/mod#tags")


@router.post("/f/{handle}/front-page", dependencies=[Depends(verify_csrf)])
def remote_on_front_page(request: Request, handle: str, on: bool = Form(True), db: Session = Depends(get_db),
                         user: User = Depends(require_user)):
    """Admins: show a remote subforum on the front page, or stop."""
    sf = get_subforum_or_404(db, handle, user)
    if _try(request, services.set_on_front_page, db, user, sf, on):
        flash(request, _("It's on the front page now.") if on else _("It's no longer on the front page."))
    return redirect(sf_path(sf))


@router.post("/f/{handle}/mod/parent", dependencies=[Depends(verify_csrf)])
def mod_parent(request: Request, handle: str, parent_id: str = Form(""), db: Session = Depends(get_db),
               user: User = Depends(require_user)):
    """Put this subforum inside another one (or, with none chosen, back on the front page)."""
    sf = get_subforum_or_404(db, handle, user)
    parent = db.get(Subforum, int(parent_id)) if parent_id.isdigit() else None
    if parent_id and parent is None:
        raise HTTPException(404, _("No such subforum."))
    if _try(request, services.set_subforum_parent, db, user, sf, parent):
        flash(request, _("It's now inside %(name)s.", name=parent.title or parent.name) if parent else _("It's now on the front page."))
    return redirect(f"{sf_path(sf)}/mod#placement")


@router.post("/f/{handle}/mod/slow-mode", dependencies=[Depends(verify_csrf)])
def mod_slow_mode(request: Request, handle: str, seconds: int = Form(0), db: Session = Depends(get_db),
                  user: User = Depends(require_user)):
    sf = get_subforum_or_404(db, handle, user)
    if _try(request, services.set_slow_mode, db, user, sf, seconds):
        flash(request, _("Slow mode: one post every %(time)s per person.", time=services._duration_text(seconds)) if seconds
              else _("Slow mode is off."))
    return redirect(f"{sf_path(sf)}/mod#slow-mode")


@router.post("/f/{handle}/mod/moderators", dependencies=[Depends(verify_csrf)])
def mod_moderators(request: Request, handle: str, target: str = Form(...), action: str = Form("add"),
                   db: Session = Depends(get_db), user: User = Depends(require_user)):
    sf = get_subforum_or_404(db, handle, user)
    try:
        t = _resolve_target_user(db, target)
        if action == "remove":
            services.remove_moderator(db, user, sf, t)
        else:
            services.add_moderator(db, user, sf, t)
        flash(request, _("Moderators updated."))
    except ServiceError as e:
        flash(request, e.message, "error")
    return redirect(f"{sf_path(sf)}/mod")


@router.post("/f/{handle}/mod/ban", dependencies=[Depends(verify_csrf)])
def mod_ban(request: Request, handle: str, target: str = Form(...), reason: str = Form(""),
            remove_content: bool = Form(False), action: str = Form("ban"), duration: str = Form(""),
            db: Session = Depends(get_db), user: User = Depends(require_user)):
    sf = get_subforum_or_404(db, handle, user)
    try:
        t = _resolve_target_user(db, target)
        if action == "unban":
            services.unban_user(db, user, sf, t)
            flash(request, _("Unbanned %(name)s.", name=t.handle))
        else:
            services.ban_user(db, user, sf, t, reason, remove_content, duration)
            flash(request, _("Banned %(name)s for %(length)s.", name=t.handle, length=_(services.DURATIONS[duration][0]))
                  if duration else _("Banned %(name)s.", name=t.handle))
    except ServiceError as e:
        flash(request, e.message, "error")
    return redirect(request.headers.get("referer") or f"{sf_path(sf)}/mod")


# ---- threads & posts ----------------------------------------------------------------------


@router.get("/t/{thread_id}/remote")
def thread_on_remote(thread_id: int, db: Session = Depends(get_db), user: User | None = Depends(current_user)):
    """A thread written here for a remote forum, on that forum's own server."""
    from ..ap.remote_copy import remote_copy_url
    thread = get_thread_or_404(db, thread_id, user)
    if thread.deleted or (thread.held and not user):
        raise HTTPException(404, _("No such thread."))
    return RedirectResponse(remote_copy_url(db, thread, thread.subforum), status_code=303)


@router.get("/p/{post_id}/remote")
def post_on_remote(post_id: int, db: Session = Depends(get_db), user: User | None = Depends(current_user)):
    """A reply written here in a remote forum's thread, on that forum's own server."""
    from ..ap.remote_copy import remote_copy_url
    post = get_post_or_404(db, post_id, user)
    if post.deleted or post.thread.deleted:
        raise HTTPException(404, _("No such post."))
    return RedirectResponse(remote_copy_url(db, post, post.thread.subforum), status_code=303)


def _item_json(item: Thread | Post) -> Response:
    return ap_views.thread_json(item) if isinstance(item, Thread) else ap_views.post_json(item)


def _item_path(item: Thread | Post) -> str:
    return f"/t/{item.id}" if isinstance(item, Thread) else f"/p/{item.id}"


@router.get("/t/{thread_id}")
def thread_page(request: Request, thread_id: int, page: int = 1, quote: str = "", draft: bool = False,
                poll: str = "", db: Session = Depends(get_db), user: User | None = Depends(current_user)):
    thread = get_thread_or_404(db, thread_id, user)
    moved = services.moved_to(db, thread) if thread.deleted else None
    if wants_activitypub(request.headers.get("accept")):
        return _item_json(moved or thread)
    if moved is not None:   # merged into another thread
        return redirect(_item_path(moved))
    sf = thread.subforum
    if sf.deleted and not _is_admin(user):
        raise HTTPException(410, _("This subforum was deleted."))
    is_mod = services.is_moderator(db, user, sf)
    own_thread = user is not None and user.id == thread.author_id
    if thread.is_nsfw and not show_nsfw(request, user) and not is_mod and not own_thread:
        return render(request, "nsfw_gate.html", user, sf=sf, thread=thread)
    own_held = thread.held and user is not None and user.id == thread.author_id
    if thread.deleted and not is_mod and not own_held:
        raise HTTPException(410, _("This thread was deleted."))
    base = select(Post).where(Post.thread_id == thread.id)
    if not (is_mod and sf.local):   # replies waiting for approval are only shown to their authors and moderators
        base = base.where(Post.held.is_(False) | (Post.author_id == (user.id if user else -1)))
    total = db.scalar(select(func.count()).select_from(base.subquery()))
    pages = _pages(total + 1, settings.posts_per_page)
    page = min(max(1, page), pages)
    # Page 1 is the opening post plus the first replies; later pages are replies only.
    first = 0 if page == 1 else (page - 1) * settings.posts_per_page - 1
    count = settings.posts_per_page - 1 if page == 1 else settings.posts_per_page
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
    ctx = {}
    if can_reply:
        ctx = _draft_context(db, user, services.draft_key("reply", thread.id), draft,
                             f"/t/{thread.id}?page={page}#reply")
        if ctx["draft_loaded"]:
            quote_text, fmt = ctx["draft"].body, ctx["draft"].format or fmt
    fetching_comments = False
    if not thread.local:
        if comments.needs_backfill(thread):
            comments.start(thread.id)
        fetching_comments = comments.is_running(thread.id)
        if page == 1 and poll_inbox.poll_needs_refresh(thread):
            poll_inbox.start_poll_refresh(thread.id)
    poll_ctx = _poll_context(db, user, thread, poll) if page == 1 and thread.poll else {}
    on_page = [thread] if page == 1 else []
    new_keys: set[str] = set()
    if user is not None:
        mark = services.read_mark(db, user, thread)
        new_keys = {f"p{p.id}" for p in posts if p.created_at > mark}
        if page == 1 and thread.created_at > mark:
            new_keys.add("op")
        shown = [x.created_at for x in (*on_page, *posts)]
        if page == pages:
            shown.append(thread.last_activity_at)
        if shown:
            services.mark_thread_read(db, user, thread, max(shown))
    likers, liked = services.like_summary(db, user, on_page, posts)
    authors = [thread.author_id, *(p.author_id for p in posts)]
    edited = {"t" + str(x.id) if isinstance(x, Thread) else "p" + str(x.id): x
              for x in (*on_page, *posts) if x.updated_at}
    history_links = {k for k in services.revision_counts(
        db, [x for x in edited.values() if isinstance(x, Thread)], [x for x in edited.values() if isinstance(x, Post)])
        if services.can_see_history(db, user, edited[k])}
    can_tag = services.can_tag(db, user, thread)
    tag_choices = services.tag_choices(db, user, sf, thread.tag_id) if can_tag else []
    return render(request, "thread.html", user, bulk=is_mod and sf.local and not thread.deleted and bool(posts),
                  bulk_open=request.query_params.get("select") == "1", durations=services.DURATIONS,
                  thread=thread, sf=sf, css_from=sf, posts=posts, page=page, pages=pages,
                  is_mod=is_mod, tag_choices=tag_choices, can_tag=can_tag, nsfw_choice=services.nsfw_choice(user, thread), can_reply=can_reply, reply_block=reply_block, fmt=fmt, quote_text=quote_text,
                  subscribed=services.is_subscribed(db, user, thread), likers=likers, liked=liked,
                  likes_received=services.likes_received(db, authors),
                  post_counts=services.post_counts(db, authors), fetching_comments=fetching_comments,
                  new_keys=new_keys, history_links=history_links,
                  bookmarked=services.bookmarked_keys(db, user, thread), ignored=services.ignored_ids(db, user),
                  move_targets=services.move_targets(db, user, sf) if is_mod and not thread.deleted else [],
                  poll=poll_ctx, split_off=services.split_markers(db, user, posts),
                  merged_titles=services.merged_titles(db, posts), crossposts=services.crossposts(db, user, thread),
                  can_crosspost=user is not None and not thread.deleted and services.federates(sf), **ctx)


def _poll_context(db: Session, user: User | None, thread: Thread, view: str) -> dict:
    """What the poll box shows: the voting form, or the results.

    `view` (from ?poll=): "results" to peek at results before voting; "vote" to change a vote
    on a local poll."""
    poll = thread.poll
    mine = services.my_poll_votes(db, user, poll)
    vote_block = None
    if user is None:
        vote_block = _("Log in to vote.")
    else:
        try:
            services.check_can_vote(db, user, thread)
        except ServiceError as e:
            vote_block = e.message
    if mine and not thread.local and vote_block is None:
        vote_block = _("Votes on polls from other servers can't be changed.")
    voting = vote_block is None and ((not mine and view != "results") or (bool(mine) and view == "vote"))
    return {"poll": poll, "mine": mine, "vote_block": vote_block, "voting": voting,
            "can_change": vote_block is None and bool(mine) and thread.local,
            "total": sum(o.votes for o in poll.options)}


def _history_page(request: Request, db: Session, user: User | None, item):
    thread = item if isinstance(item, Thread) else item.thread
    revisions = services.revisions_of(db, item) if services.can_see_history(db, user, item) else []
    if not revisions:
        raise HTTPException(404, _("There is no edit history to show here."))
    return render(request, "history.html", user, item=item, thread=thread, sf=thread.subforum,
                  is_thread=isinstance(item, Thread), revisions=revisions)


@router.get("/t/{thread_id}/history")
def thread_history(request: Request, thread_id: int, db: Session = Depends(get_db),
                   user: User | None = Depends(current_user)):
    return _history_page(request, db, user, get_thread_or_404(db, thread_id, user))


@router.get("/p/{post_id}/history")
def post_history(request: Request, post_id: int, db: Session = Depends(get_db),
                 user: User | None = Depends(current_user)):
    post = db.get(Post, post_id)
    if post is None:
        raise HTTPException(404, _("No such post."))
    return _history_page(request, db, user, post)


def _like_route(request: Request, item, on: bool, db: Session, user: User, back: str):
    if on:
        _try(request, services.like, db, user, item)
    else:
        services.unlike(db, user, item)
    return redirect(back)


@router.post("/t/{thread_id}/bookmark", dependencies=[Depends(verify_csrf)])
def bookmark_thread(request: Request, thread_id: int, on: bool = Form(True), db: Session = Depends(get_db),
                    user: User = Depends(require_user)):
    thread = get_thread_or_404(db, thread_id, user)
    _try(request, services.set_bookmark, db, user, thread, on)
    return redirect(f"/t/{thread.id}#op")


@router.post("/p/{post_id}/bookmark", dependencies=[Depends(verify_csrf)])
def bookmark_post(request: Request, post_id: int, on: bool = Form(True), db: Session = Depends(get_db),
                  user: User = Depends(require_user)):
    post = get_post_or_404(db, post_id, user)
    _try(request, services.set_bookmark, db, user, post, on)
    return redirect(f"/p/{post.id}")


BOOKMARKS_PER_PAGE = 30


@router.get("/bookmarks")
def bookmarks_page(request: Request, page: int = 1, db: Session = Depends(get_db), user: User = Depends(require_user)):
    _, total = services.list_bookmarks(db, user, 0, 0)
    pages = _pages(total, BOOKMARKS_PER_PAGE)
    page = min(max(1, page), pages)
    items, _ = services.list_bookmarks(db, user, (page - 1) * BOOKMARKS_PER_PAGE, BOOKMARKS_PER_PAGE)
    return render(request, "bookmarks.html", user, items=items, total=total, page=page, pages=pages)


@router.post("/t/{thread_id}/like", dependencies=[Depends(verify_csrf)])
def like_thread(request: Request, thread_id: int, on: bool = Form(True), db: Session = Depends(get_db),
                user: User = Depends(require_user)):
    thread = get_thread_or_404(db, thread_id, user)
    return _like_route(request, thread, on, db, user, f"/t/{thread.id}#op")


@router.post("/p/{post_id}/like", dependencies=[Depends(verify_csrf)])
def like_post(request: Request, post_id: int, on: bool = Form(True), db: Session = Depends(get_db),
              user: User = Depends(require_user)):
    post = get_post_or_404(db, post_id, user)
    return _like_route(request, post, on, db, user, f"/p/{post.id}")


@router.get("/t/{thread_id}/quote")
def quote_source(thread_id: int, which: str = "", fmt: str = Query("markdown", alias="format"),
                 db: Session = Depends(get_db), user: User = Depends(require_user)):
    """Quote text for the reply box; used by the Quote buttons to add quotes without leaving the page."""
    from ..content import normalize_format
    thread = get_thread_or_404(db, thread_id, user)
    text = _quote_text(db, thread, which, normalize_format(fmt))
    if not text:
        raise HTTPException(404, _("Nothing to quote."))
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


def _last_page_of(db: Session, thread: Thread) -> int:
    total = db.scalar(select(func.count()).select_from(Post).where(Post.thread_id == thread.id))
    return _pages(total + 1, settings.posts_per_page)


@router.post("/t/{thread_id}/reply", dependencies=[Depends(verify_csrf)])
def reply(request: Request, thread_id: int, body: str = Form(""), parent_id: int | None = Form(None),
          fmt: str = Form("markdown", alias="format"), subscribe: bool = Form(False),
          action: str = Form("post"), attachment: list[UploadFile] = File([]),
          db: Session = Depends(get_db), user: User = Depends(require_user)):
    thread = get_thread_or_404(db, thread_id, user)
    parent = db.get(Post, parent_id) if parent_id else None
    key = services.draft_key("reply", thread.id)
    if action == "draft":
        if _try(request, services.save_draft, db, user, key, body, fmt):
            flash(request, _("Draft saved.") + (" " + _("Attachments aren't saved with drafts; attach the files again when you post.") if _chose_file(attachment) else ""))
            return redirect(f"/t/{thread.id}?page={_last_page_of(db, thread)}&draft=1#reply")
        return redirect(f"/t/{thread.id}?page={_last_page_of(db, thread)}#reply")
    try:
        post = services.create_reply(db, user, thread, body, parent, fmt, _read_attachments(attachment))
    except ServiceError as e:
        flash(request, e.message, "error")
        # Keep what they wrote: save it as a draft and reopen it.
        if body.strip():
            try:
                services.save_draft(db, user, key, body, fmt)
                flash(request, _("Your text was kept as a draft."))
                return redirect(f"/t/{thread.id}?page={_last_page_of(db, thread)}&draft=1#reply")
            except ServiceError:
                pass
        return redirect(f"/t/{thread.id}?page={_last_page_of(db, thread)}#reply")
    services.delete_draft(db, user, key)
    # The box starts out showing the current state, so leaving it alone changes nothing.
    services.set_thread_subscription(db, user, thread, subscribe)
    if post.held:
        flash(request, _("Your reply is waiting for a moderator. It will appear once a moderator approves it."))
    total = db.scalar(select(func.count()).select_from(Post).where(Post.thread_id == thread.id))
    return redirect(f"/t/{thread.id}?page={_thread_page_of(total - 1)}#p{post.id}")


@router.get("/t/{thread_id}/edit")
def edit_thread_form(request: Request, thread_id: int, db: Session = Depends(get_db),
                     user: User = Depends(require_user)):
    thread = get_thread_or_404(db, thread_id, user)
    if thread.author_id != user.id:
        raise HTTPException(403)
    can_tag = services.can_tag(db, user, thread)
    return render(request, "edit.html", user, kind="thread", item=thread, action=f"/t/{thread.id}/edit",
                  tags=services.tag_choices(db, user, thread.subforum, thread.tag_id) if can_tag else [],
                  can_tag=can_tag,
                  sf=thread.subforum, is_mod=services.is_moderator(db, user, thread.subforum))


@router.post("/t/{thread_id}/vote", dependencies=[Depends(verify_csrf)])
def poll_vote(request: Request, thread_id: int, option: list[int] = Form([]), action: str = Form("vote"),
              db: Session = Depends(get_db), user: User = Depends(require_user)):
    thread = get_thread_or_404(db, thread_id, user)
    if action == "remove":
        if _try(request, services.remove_vote, db, user, thread):
            flash(request, _("Your vote was removed."))
    elif _try(request, services.vote, db, user, thread, option):
        flash(request, _("Your vote was counted.") if thread.local else _("Your vote was sent to %(domain)s.", domain=thread.author.domain))
    return redirect(f"/t/{thread.id}#poll")


@router.post("/t/{thread_id}/edit", dependencies=[Depends(verify_csrf)])
def edit_thread(request: Request, thread_id: int, title: str = Form(""), body: str = Form(""),
                fmt: str = Form("markdown", alias="format"), remove_attachment: list[str] = Form([]),
                attachment: list[UploadFile] = File([]), tag_id: str | None = Form(None),
                tag_name: str | None = Form(None),
                db: Session = Depends(get_db), user: User = Depends(require_user)):
    thread = get_thread_or_404(db, thread_id, user)
    if (tag_id is not None or tag_name is not None) and not _change_tag(request, db, user, thread, tag_id or "", tag_name):
        return redirect(f"/t/{thread.id}/edit")
    if not _try(request, lambda: services.edit_thread(db, user, thread, title, body, fmt,
                                                      _read_attachments(attachment), remove_attachment)):
        return redirect(f"/t/{thread.id}/edit")
    return redirect(f"/t/{thread.id}")


@router.post("/t/{thread_id}/subscribe", dependencies=[Depends(verify_csrf)])
def subscribe_thread(request: Request, thread_id: int, on: bool = Form(True), db: Session = Depends(get_db),
                     user: User = Depends(require_user)):
    thread = get_thread_or_404(db, thread_id, user)
    if _try(request, services.set_thread_subscription, db, user, thread, on):
        flash(request, _("You'll be notified of new replies.") if on else _("Unsubscribed from this thread."))
    return redirect(f"/t/{thread.id}")


@router.post("/t/{thread_id}/delete", dependencies=[Depends(verify_csrf)])
def delete_thread(request: Request, thread_id: int, reason: str = Form(""), db: Session = Depends(get_db),
                  user: User = Depends(require_user)):
    thread = get_thread_or_404(db, thread_id, user)
    if _try(request, services.delete_thread, db, user, thread, reason):
        flash(request, _("Thread deleted."))
        return redirect(sf_path(thread.subforum))
    return redirect(f"/t/{thread.id}")


@router.post("/t/{thread_id}/nsfw", dependencies=[Depends(verify_csrf)])
def thread_nsfw(request: Request, thread_id: int, nsfw: bool = Form(True), db: Session = Depends(get_db),
                user: User = Depends(require_user)):
    thread = get_thread_or_404(db, thread_id, user)
    if _try(request, services.set_thread_nsfw, db, user, thread, nsfw):
        flash(request, _("Marked NSFW.") if nsfw else _("Removed the NSFW mark."))
    return redirect(f"/t/{thread.id}")


@router.post("/t/{thread_id}/lock", dependencies=[Depends(verify_csrf)])
def lock_thread(request: Request, thread_id: int, lock: bool = Form(True), db: Session = Depends(get_db),
                user: User = Depends(require_user)):
    thread = get_thread_or_404(db, thread_id, user)
    _try(request, services.set_locked, db, user, thread, lock)
    return redirect(f"/t/{thread.id}")


@router.post("/t/{thread_id}/move", dependencies=[Depends(verify_csrf)])
def move_thread(request: Request, thread_id: int, to: int = Form(...), reason: str = Form(""),
                db: Session = Depends(get_db), user: User = Depends(require_user)):
    thread = get_thread_or_404(db, thread_id, user)
    dest = db.get(Subforum, to)
    if dest is None:
        raise HTTPException(404, _("No such subforum."))
    if _try(request, services.move_thread, db, user, thread, dest, reason):
        flash(request, _("Moved to %(name)s.", name=dest.title or dest.name))
    return redirect(f"/t/{thread.id}")


@router.post("/t/{thread_id}/merge", dependencies=[Depends(verify_csrf)])
def merge_thread(request: Request, thread_id: int, into: str = Form(""), reason: str = Form(""),
                 db: Session = Depends(get_db), user: User = Depends(require_user)):
    """Merge this thread into another, given by its address or number."""
    thread = get_thread_or_404(db, thread_id, user)
    try:
        post = services.merge_thread(db, user, thread, services.thread_from_reference(db, user, into), reason)
    except ServiceError as e:
        flash(request, e.message, "error")
        return redirect(f"/t/{thread.id}")
    flash(request, _("Merged “%(title)s” into this thread.", title=thread.title))
    return redirect(f"/p/{post.id}")


@router.post("/t/{thread_id}/tag", dependencies=[Depends(verify_csrf)])
def tag_thread(request: Request, thread_id: int, tag_id: str = Form(""), tag_name: str | None = Form(None),
               db: Session = Depends(get_db), user: User = Depends(require_user)):
    thread = get_thread_or_404(db, thread_id, user)
    if _change_tag(request, db, user, thread, tag_id, tag_name):
        flash(request, _("Tagged it %(name)s.", name=thread.tag.name) if thread.tag_id else _("Removed its tag."))
    return redirect(f"/t/{thread.id}")


def _form_tag(db: Session, user: User, sf: Subforum, tag_id: str, tag_name: str | None) -> SubforumTag | None:
    """The tag a form chose: typed (where members can add tags) or picked from the list."""
    if tag_name is not None:
        return services.tag_by_name(db, user, sf, tag_name)
    if not tag_id.isdigit():
        return None
    tag = db.get(SubforumTag, int(tag_id))
    if tag is None:
        raise ServiceError(_("No such tag."), 404)
    return tag


def _change_tag(request: Request, db: Session, user: User, thread: Thread, tag_id: str,
                tag_name: str | None) -> bool:
    """Set the thread's tag from a form, if it changed. False (with a message shown) if refused."""
    try:
        if not services.can_tag(db, user, thread):
            raise ServiceError(_("Only the thread's author and moderators can change its tag."), 403)
        tag = _form_tag(db, user, thread.subforum, tag_id, tag_name)
        if (tag.id if tag else None) != thread.tag_id:
            services.set_thread_tag(db, user, thread, tag)
        return True
    except ServiceError as e:
        db.rollback()
        flash(request, e.message, "error")
        return False


@router.post("/t/{thread_id}/pin", dependencies=[Depends(verify_csrf)])
def pin_thread(request: Request, thread_id: int, pin: bool = Form(True), db: Session = Depends(get_db),
               user: User = Depends(require_user)):
    thread = get_thread_or_404(db, thread_id, user)
    _try(request, services.set_pinned, db, user, thread, pin)
    return redirect(f"/t/{thread.id}")


@router.get("/t/{thread_id}/unread")
def first_unread(thread_id: int, db: Session = Depends(get_db), user: User | None = Depends(current_user)):
    """Jump to the first post the user hasn't read (or the newest post if they've read them all)."""
    thread = get_thread_or_404(db, thread_id, user)
    target = services.first_unread_post(db, user, thread) if user else None
    if target == "op":
        return redirect(f"/t/{thread.id}#op")
    if target is None:
        target = db.scalar(select(Post).where(Post.thread_id == thread.id)
                           .order_by(Post.created_at.desc(), Post.id.desc()).limit(1))
        if target is None:
            return redirect(f"/t/{thread.id}#op")
    return redirect(f"/p/{target.id}")


@router.get("/p/{post_id}")
def post_page(request: Request, post_id: int, db: Session = Depends(get_db),
              user: User | None = Depends(current_user)):
    post = get_post_or_404(db, post_id, user)
    moved = services.moved_to(db, post) if post.deleted else None
    if wants_activitypub(request.headers.get("accept")):
        return _item_json(moved or post)
    if moved is not None:   # split off into another thread
        return redirect(_item_path(moved))
    index = db.scalar(select(func.count()).select_from(Post).where(
        Post.thread_id == post.thread_id,
        or_(Post.created_at < post.created_at, (Post.created_at == post.created_at) & (Post.id < post.id))))
    page = _thread_page_of(index)
    return redirect(f"/t/{post.thread_id}?page={page}#p{post.id}")


@router.get("/p/{post_id}/edit")
def edit_post_form(request: Request, post_id: int, db: Session = Depends(get_db),
                   user: User = Depends(require_user)):
    post = get_post_or_404(db, post_id, user)
    if post.author_id != user.id:
        raise HTTPException(403)
    return render(request, "edit.html", user, kind="post", item=post, action=f"/p/{post.id}/edit")


@router.post("/p/{post_id}/edit", dependencies=[Depends(verify_csrf)])
def edit_post(request: Request, post_id: int, body: str = Form(""), fmt: str = Form("markdown", alias="format"),
              remove_attachment: list[str] = Form([]), attachment: list[UploadFile] = File([]),
              db: Session = Depends(get_db), user: User = Depends(require_user)):
    post = get_post_or_404(db, post_id, user)
    if not _try(request, lambda: services.edit_post(db, user, post, body, fmt,
                                                    _read_attachments(attachment), remove_attachment)):
        return redirect(f"/p/{post.id}/edit")
    return redirect(f"/p/{post.id}")


@router.post("/p/{post_id}/delete", dependencies=[Depends(verify_csrf)])
def delete_post(request: Request, post_id: int, reason: str = Form(""), db: Session = Depends(get_db),
                user: User = Depends(require_user)):
    post = get_post_or_404(db, post_id, user)
    if _try(request, services.delete_post, db, user, post, reason):
        flash(request, _("Post deleted."))
    return redirect(f"/t/{post.thread_id}")


# ---- users -----------------------------------------------------------------------------------


@router.get("/u/{handle}")
def user_page(request: Request, handle: str, page: int = 1, db: Session = Depends(get_db),
              user: User | None = Depends(current_user)):
    if wants_activitypub(request.headers.get("accept")) and "@" not in handle:
        return ap_views.user_json(db, handle.lower())
    profile = _user_or_look_up(request, db, handle, user)
    if isinstance(profile, Response):
        return profile
    page = max(1, page)
    items, total = services.user_activity(db, profile, (page - 1) * settings.profile_posts_per_page,
                                          settings.profile_posts_per_page, hide_nsfw=not show_nsfw(request, user),
                                          viewer=user)
    pages = _pages(total, settings.profile_posts_per_page)
    if page > pages:
        return redirect(f"{user_path(profile)}?page={pages}")
    thread_count = db.scalar(select(func.count()).select_from(Thread)
                             .where(Thread.author_id == profile.id, Thread.deleted.is_(False)))
    can_message = False
    if user is not None:
        try:
            services.check_can_message(user, profile, db)
            can_message = True
        except ServiceError:
            pass
    return render(request, "user.html", user, profile=profile, items=items, total=total, page=page,
                  pages=pages, thread_count=thread_count, can_message=can_message,
                  can_ignore=services.can_ignore(db, user, profile),
                  ignoring=user is not None and services.is_ignoring(db, user, profile),
                  likes=services.likes_received(db, [profile.id])[profile.id],
                  is_staff=services.is_staff(db, user), notes=services.user_notes(db, user, profile),
                  max_note=services.MAX_NOTE)


@router.post("/u/{handle}/ignore", dependencies=[Depends(verify_csrf)])
def ignore_user(request: Request, handle: str, on: bool = Form(True), back: str = Form(""),
                db: Session = Depends(get_db), user: User = Depends(require_user)):
    profile = get_user_or_404(db, handle)
    if _try(request, services.set_ignored, db, user, profile, on):
        flash(request, _("You're ignoring %(name)s: their threads are hidden from your lists and their "
                         "replies are collapsed.", name=profile.name) if on else _("You're no longer ignoring %(name)s.", name=profile.name))
    return redirect("/settings#ignored" if back == "settings" else user_path(profile))


@router.post("/u/{handle}/notes", dependencies=[Depends(verify_csrf)])
def add_user_note(request: Request, handle: str, body: str = Form(""), db: Session = Depends(get_db),
                  user: User = Depends(require_user)):
    profile = get_user_or_404(db, handle)
    if _try(request, services.add_user_note, db, user, profile, body):
        flash(request, _("Note added."))
    return redirect(f"{user_path(profile)}#notes")


@router.post("/u/{handle}/notes/{note_id}/delete", dependencies=[Depends(verify_csrf)])
def delete_user_note(request: Request, handle: str, note_id: int, db: Session = Depends(get_db),
                     user: User = Depends(require_user)):
    profile = get_user_or_404(db, handle)
    note = db.get(UserNote, note_id)
    if note is None or note.user_id != profile.id:
        raise HTTPException(404, _("No such note."))
    if _try(request, services.delete_user_note, db, user, note):
        flash(request, _("Note deleted."))
    return redirect(f"{user_path(profile)}#notes")


@router.get("/settings")
def settings_form(request: Request, db: Session = Depends(get_db), user: User = Depends(require_user)):
    return render(request, "settings.html", user, ignores=services.ignore_list(db, user))


@router.post("/settings", dependencies=[Depends(verify_csrf)])
def save_settings(request: Request, display_name: str = Form(""), bio: str = Form(""),
                  db: Session = Depends(get_db), user: User = Depends(require_user)):
    services.update_profile(db, user, display_name, bio)
    flash(request, _("Profile saved."))
    return redirect(user_path(user))


@router.post("/settings/signature", dependencies=[Depends(verify_csrf)])
def save_signature(request: Request, body: str = Form(""), fmt: str = Form("markdown", alias="format"),
                   db: Session = Depends(get_db), user: User = Depends(require_user)):
    try:
        services.set_signature(db, user, body, fmt)
    except ServiceError as e:
        flash(request, e.message, "error")
        return render(request, "settings.html", user, signature_draft=body, signature_fmt=fmt, status_code=e.status)
    flash(request, _("Signature saved.") if user.signature_html else _("Signature removed."))
    return redirect("/settings")


@router.post("/settings/password", dependencies=[Depends(verify_csrf)])
def change_password(request: Request, current: str = Form(""), new: str = Form(""), confirm: str = Form(""),
                    db: Session = Depends(get_db), user: User = Depends(require_user)):
    from ..ratelimit import account_failures, wait_message
    key = ("change-password", user.id)
    wait = account_failures.retry_after(key)
    if wait:
        flash(request, wait_message(wait), "error")
        return render(request, "settings.html", user, status_code=429)
    try:
        services.change_password(db, user, current, new, confirm)
    except ServiceError as e:
        if not verify_password(current, user.password_hash):
            account_failures.fail(key)
        flash(request, e.message, "error")
        return render(request, "settings.html", user, status_code=e.status)
    account_failures.clear(key)
    log_in(request, user)  # keep this session; the version bump logged out the others
    flash(request, _("Password changed. Any other devices you were logged in on are now logged out."))
    return redirect("/settings")


@router.post("/settings/display", dependencies=[Depends(verify_csrf)])
def save_display_settings(request: Request, time_format: str = Form("relative"), wants_nsfw: bool = Form(False, alias="show_nsfw"),
                          theme: str = Form(""), accent: str = Form(""), accent_custom: str = Form(""), language: str = Form(""),
                          scroll_threads: bool = Form(False), plain_subforums: bool = Form(False),
                          db: Session = Depends(get_db), user: User = Depends(require_user)):
    user.language = i18n.valid(language)   # "" (or anything else): the browser's
    i18n.choose(user.language)
    user.time_format = "absolute" if time_format == "absolute" else None
    user.show_nsfw = wants_nsfw
    user.scroll_threads = scroll_threads
    user.plain_subforums = plain_subforums
    user.theme = themes.valid(theme)   # "" (or anything else): the site's default
    user.accent = themes.valid_accent(accent_custom if accent == "custom" else accent)   # "": the theme's own
    db.commit()
    flash(request, _("Display settings saved."))
    return redirect("/settings")


@router.get("/favicon.ico", include_in_schema=False)
def favicon():
    """For browsers and tools that ask for /favicon.ico without reading the page: the PNG one."""
    from .. import brand
    return Response(brand.favicon_png(settings.site_accent, 32), media_type="image/png",
                    headers={"Cache-Control": "public, max-age=86400"})


_FOREVER = {"Cache-Control": "public, max-age=31536000, immutable"}   # the colour is in the address


@router.get("/icon/{name}", include_in_schema=False)
def site_icon(name: str):
    """The site's ring icon in a colour: /icon/<hex>.svg, /icon/<hex>-32.png or /icon/<hex>-180.png."""
    from .. import brand
    stem, _dot, ext = name.partition(".")
    hex6, _dash, size = stem.partition("-")
    if themes.valid_accent(hex6) != hex6:
        raise HTTPException(404, _("No such icon."))
    if ext == "svg" and not size:
        return Response(brand.favicon_svg(hex6), media_type="image/svg+xml", headers=_FOREVER)
    if ext == "png" and size.isdigit() and int(size) in brand.PNG_SIZES:
        return Response(brand.favicon_png(hex6, int(size)), media_type="image/png", headers=_FOREVER)
    raise HTTPException(404, _("No such icon."))


@router.get("/site-accent/{hex6}.css", include_in_schema=False)
def site_accent_stylesheet(hex6: str):
    if themes.valid_accent(hex6) != hex6:
        raise HTTPException(404, _("No such colour."))
    return Response(themes.site_accent_css(hex6), media_type="text/css", headers=_FOREVER)


@router.get("/accent/{hex6}.css")
def accent_stylesheet(hex6: str):
    """The stylesheet that gives a page a reader's own accent colour, adjusted for each theme."""
    if themes.valid_accent(hex6) != hex6:
        raise HTTPException(404, _("No such colour."))
    return Response(themes.accent_css(hex6), media_type="text/css",
                    headers={"Cache-Control": "public, max-age=86400"})


@router.post("/theme", dependencies=[Depends(verify_csrf)])
def pick_theme(request: Request, theme: str = Form(""), accent: str | None = Form(None), accent_reset: bool = Form(False),
               back: str = Form("/"), db: Session = Depends(get_db), user: User | None = Depends(current_user)):
    """The theme and accent switches in the footer and the light/dark button in the header. Saved on
    the account when logged in, in cookies otherwise. Scripts call it in the background (no redirect
    wanted). Leaving out `theme` or `accent` keeps it (an empty field counts as left out);
    `accent_reset` goes back to the theme's own accent."""
    if accent_reset:
        accent = ""
    chosen = themes.valid(theme) if theme else None
    if theme and chosen is None:
        raise HTTPException(400, _("No such theme."))
    colour = themes.valid_accent(accent) if accent else None
    if accent and colour is None:
        raise HTTPException(400, _("Colours look like #3d7cff."))
    if not back.startswith("/") or back.startswith("//") or "\\" in back:
        back = "/"
    if request.headers.get("x-requested-with") == "fetch":
        response: Response = Response(status_code=204)
    else:
        response = redirect(back)
    if user is not None:
        if chosen:
            user.theme = chosen
        if accent is not None:
            user.accent = colour
        db.commit()
        return response
    keep = {"max_age": 400 * 86400, "httponly": True, "samesite": "lax", "secure": settings.secure_cookies}
    if chosen:
        response.set_cookie(THEME_COOKIE, chosen, **keep)
    if colour:
        response.set_cookie(ACCENT_COOKIE, colour, **keep)
    elif accent is not None:
        response.delete_cookie(ACCENT_COOKIE, httponly=True, samesite="lax", secure=settings.secure_cookies)
    return response


@router.post("/language", dependencies=[Depends(verify_csrf)])
def pick_language(request: Request, language: str = Form(""), back: str = Form("/"), db: Session = Depends(get_db),
                  user: User | None = Depends(current_user)):
    """The language switch in the footer: kept on the account when logged in, in a cookie otherwise.
    "auto" goes back to the browser's."""
    chosen = i18n.valid(language)
    if chosen is None and language != "auto":
        raise HTTPException(400, _("No such language."))
    if not back.startswith("/") or back.startswith("//") or "\\" in back:
        back = "/"
    response = redirect(back)
    if user is not None:
        user.language = chosen
        db.commit()
    if chosen and user is None:
        response.set_cookie(i18n.COOKIE, chosen, max_age=400 * 86400, httponly=True, samesite="lax",
                            secure=settings.secure_cookies)
    else:
        response.delete_cookie(i18n.COOKIE, httponly=True, samesite="lax", secure=settings.secure_cookies)
    return response


@router.post("/settings/delete", dependencies=[Depends(verify_csrf)])
def delete_account(request: Request, password: str = Form(""), confirm: str = Form(""),
                   remove_content: bool = Form(False), db: Session = Depends(get_db),
                   user: User = Depends(require_user)):
    try:
        services.delete_account(db, user, password, confirm, remove_content)
    except ServiceError as e:
        flash(request, e.message, "error")
        return redirect("/settings#delete-account")
    request.session.clear()
    flash(request, _("Your account has been deleted. Goodbye!"))
    return redirect("/")


@router.post("/settings/avatar", dependencies=[Depends(verify_csrf)])
def save_avatar(request: Request, avatar: UploadFile | None = File(None), action: str = Form("upload"),
                db: Session = Depends(get_db), user: User = Depends(require_user)):
    from ..avatars import process_avatar
    if action == "remove":
        services.set_avatar(db, user, None)
        flash(request, _("Avatar removed."))
        return redirect("/settings")
    raw = avatar.file.read(settings.upload_max_bytes + 1) if avatar is not None else b""
    if _try(request, lambda: services.set_avatar(db, user, process_avatar(raw))):
        flash(request, _("Avatar updated."))
    return redirect("/settings")


@router.get("/avatars/{avatar_id}.png")
def avatar_image(avatar_id: int, db: Session = Depends(get_db)):
    avatar = db.get(Avatar, avatar_id)
    if avatar is None:
        raise HTTPException(404, _("No such avatar."))
    return Response(avatar.data, media_type="image/png",
                    headers={"Cache-Control": "public, max-age=31536000, immutable"})


# ---- notifications --------------------------------------------------------------------------

@router.get("/notifications")
def notifications_page(request: Request, page: int = 1, db: Session = Depends(get_db),
                       user: User = Depends(require_user)):
    page = max(1, page)
    items, total = services.list_notifications(db, user, (page - 1) * settings.notifications_per_page,
                                               settings.notifications_per_page)
    pages = max(1, math.ceil(total / settings.notifications_per_page))
    return render(request, "notifications.html", user, items=items, page=page, pages=pages)


@router.post("/notifications/read-all", dependencies=[Depends(verify_csrf)])
def notifications_read_all(request: Request, db: Session = Depends(get_db), user: User = Depends(require_user)):
    services.mark_all_read(db, user)
    flash(request, _("All notifications marked as read."))
    return redirect("/notifications")


@router.get("/notifications/{notification_id}")
def notification_open(notification_id: int, db: Session = Depends(get_db), user: User = Depends(require_user)):
    """Mark one notification read and go to the post it's about."""
    n = db.get(Notification, notification_id)
    if n is None or n.user_id != user.id:
        raise HTTPException(404, _("No such notification."))
    n.read = True
    db.commit()
    if n.kind == "rejected":
        return redirect("/notifications")   # the post is gone
    return redirect(f"/p/{n.post_id}" if n.post_id else f"/t/{n.thread_id}#op")


# ---- private messages ------------------------------------------------------------------------
#
# A conversation between two people lives at /messages/<handle> (local name, or name@server);
# a larger one at /messages/c/<id>. /messages/new?to=a,b,c starts one with several people.


def _handles(text: str) -> list[str]:
    parts = [p.strip().lstrip("@") for p in text.replace(",", " ").split()]
    return list(dict.fromkeys(p for p in parts if p))


def _find_person(db: Session, handle: str) -> User:
    """A user by handle; someone on another server is looked up there if we don't know them yet."""
    name, domain = _split_handle(handle)
    try:
        return get_user_or_404(db, handle)
    except HTTPException:
        if domain is None or domain == settings.domain.lower():
            raise ServiceError(_("There's no user called %(handle)s here.", handle=handle), 404) from None
    try:
        actor = resolve_handle_or_url(db, handle)
    except FetchError:
        raise ServiceError(_("Couldn't find %(handle)s.", handle=handle), 404) from None
    if not isinstance(actor, User):
        raise ServiceError(_("%(handle)s is a forum, not a person.", handle=handle))
    db.commit()
    return actor


def _handle_of(u: User) -> str:
    return u.username if u.local else u.handle


def _message_view(request: Request, db: Session, user: User, conv, others: list[User], *, page: int,
                  draft: bool, path: str, key: str | None, to: str = ""):
    items, total = services.conversation_messages(db, user, conv, 0, 0) if conv else ([], 0)
    pages = _pages(total, settings.messages_per_page)
    page = pages if page < 1 else min(page, pages)   # newest messages (the last page) by default
    if conv is not None:
        items, _ = services.conversation_messages(db, user, conv, (page - 1) * settings.messages_per_page,
                                                  settings.messages_per_page)
        services.mark_conversation_read(db, user, conv)
    block = None
    try:
        services.check_can_message(user, others, db)
    except ServiceError as e:
        block = e.message
    ctx = (_draft_context(db, user, key, draft, f"{path}#compose") if key
           else {"draft": None, "draft_loaded": False, "draft_key": None, "draft_next": path})
    body, fmt = "", user.post_format or "markdown"
    if ctx["draft_loaded"]:
        body, fmt = ctx["draft"].body, ctx["draft"].format or fmt
    read = {m.id: services.read_by_all(conv, user, m) for m in items if m.sender_id == user.id} if conv else {}
    return render(request, "conversation.html", user, conv=conv, others=others, items=items, page=page,
                  pages=pages, path=path, block=block, fmt=fmt, body=body, read=read, to=to,
                  remote=any(not u.local for u in others), **ctx)


def _send(request: Request, db: Session, user: User, to, body: str, fmt: str, action: str,
          path: str, key: str | None):
    if action == "draft" and key:
        if _try(request, services.save_draft, db, user, key, body, fmt):
            flash(request, _("Draft saved."))
            return redirect(f"{path}?draft=1#compose")
        return redirect(f"{path}#compose")
    try:
        msg = services.send_message(db, user, to, body, fmt)
    except ServiceError as e:
        flash(request, e.message, "error")
        return redirect(f"{path}#compose")
    if key:
        services.delete_draft(db, user, key)
    return redirect(f"{services.message_path(msg.conversation, user)}#m{msg.id}")


_MENTION_NAME_RE = re.compile(r"[a-z0-9_.\-]{1,64}")
_MENTION_DOMAIN_RE = re.compile(r"[a-z0-9.\-]{1,255}")


@router.get("/api/mentions")
def mention_suggestions(q: str = "", thread: str = "", db: Session = Depends(get_db),
                        user: User = Depends(require_user)):
    """People whose name starts with `q`, for @mention suggestions: people in the thread first,
    then this server's users, then people elsewhere we know of."""
    name, _, domain = q.strip().lstrip("@").partition("@")
    name, domain = name.lower()[:64], domain.lower()[:255]
    if not _MENTION_NAME_RE.fullmatch(name) or (domain and not _MENTION_DOMAIN_RE.fullmatch(domain)):
        return JSONResponse([])
    like = name.replace("_", "\\_") + "%"
    base = select(User).where(User.username.ilike(like, escape="\\"), User.suspended.is_(False),
                              User.id != user.id)
    if domain:
        base = base.where(User.domain.ilike(domain + "%"))
    found: dict[int, User] = {}
    if thread.isdigit():
        t = db.get(Thread, int(thread))
        if t is not None and services.can_read_subforum(db, user, t.subforum):
            ids = select(Post.author_id).where(Post.thread_id == t.id)
            for u in db.scalars(base.where(or_(User.id == t.author_id, User.id.in_(ids))).limit(8)):
                found[u.id] = u
    for local in (True, False):
        if len(found) >= 8:
            break
        for u in db.scalars(base.where(User.local.is_(local)).order_by(func.length(User.username), User.username)
                            .limit(8)):
            found.setdefault(u.id, u)
    people = list(found.values())[:8]
    return JSONResponse([{"handle": _handle_of(u), "name": u.name} for u in people],
                        headers={"Cache-Control": "private, max-age=30"})


@router.get("/messages")
def messages_page(request: Request, to: str = "", db: Session = Depends(get_db), user: User = Depends(require_user)):
    handles = _handles(to)
    if handles:
        try:
            people = [_find_person(db, h) for h in handles]
        except ServiceError as e:
            flash(request, e.message, "error")
            return redirect("/messages")
        if len(people) == 1:
            return redirect(f"/messages/{_handle_of(people[0])}")
        return redirect("/messages/new?" + urlencode({"to": ", ".join(_handle_of(u) for u in people)}))
    return render(request, "messages.html", user, conversations=services.list_conversations(db, user))


def _people_or_redirect(request: Request, db: Session, user: User, to: str):
    try:
        people = [u for u in (_find_person(db, h) for h in _handles(to)) if u.id != user.id]
        services.check_can_message(user, people, db)
    except ServiceError as e:
        flash(request, e.message, "error")
        return None
    return people


@router.get("/messages/new")
def new_conversation_page(request: Request, to: str = "", db: Session = Depends(get_db),
                          user: User = Depends(require_user)):
    people = _people_or_redirect(request, db, user, to)
    if people is None:
        return redirect("/messages")
    if len(people) == 1:
        return redirect(f"/messages/{_handle_of(people[0])}")
    existing = services.find_conversation(db, [user, *people])
    if existing is not None:
        return redirect(f"/messages/c/{existing.id}")
    to = ", ".join(_handle_of(u) for u in people)
    return _message_view(request, db, user, None, people, page=0, draft=False,
                         path="/messages/new?" + urlencode({"to": to}), key=None, to=to)


@router.post("/messages/new", dependencies=[Depends(verify_csrf)])
def start_conversation(request: Request, to: str = Form(""), body: str = Form(""),
                       fmt: str = Form("markdown", alias="format"), db: Session = Depends(get_db),
                       user: User = Depends(require_user)):
    people = _people_or_redirect(request, db, user, to)
    if people is None:
        return redirect("/messages")
    return _send(request, db, user, people, body, fmt, "send", "/messages/new?" + urlencode({"to": to}), None)


def _conversation_or_404(db: Session, user: User, conv_id: int):
    from ..models import Conversation
    conv = db.get(Conversation, conv_id)
    if conv is None or conv.member(user) is None:
        raise HTTPException(404, _("No such conversation."))
    return conv


@router.get("/messages/c/{conv_id}")
def group_conversation_page(request: Request, conv_id: int, page: int = 0, draft: bool = False,
                            db: Session = Depends(get_db), user: User = Depends(require_user)):
    conv = _conversation_or_404(db, user, conv_id)
    path = services.message_path(conv, user)
    if path != f"/messages/c/{conv.id}":
        return redirect(path + (f"?{request.url.query}" if request.url.query else ""))
    return _message_view(request, db, user, conv, conv.others(user), page=page, draft=draft, path=path,
                         key=services.draft_key("conversation", conv.id))


@router.post("/messages/c/{conv_id}", dependencies=[Depends(verify_csrf)])
def send_to_conversation(request: Request, conv_id: int, body: str = Form(""),
                         fmt: str = Form("markdown", alias="format"), action: str = Form("send"),
                         db: Session = Depends(get_db), user: User = Depends(require_user)):
    conv = _conversation_or_404(db, user, conv_id)
    return _send(request, db, user, conv, body, fmt, action, f"/messages/c/{conv.id}",
                 services.draft_key("conversation", conv.id))


@router.post("/messages/c/{conv_id}/delete", dependencies=[Depends(verify_csrf)])
def delete_group_conversation(request: Request, conv_id: int, db: Session = Depends(get_db),
                              user: User = Depends(require_user)):
    conv = _conversation_or_404(db, user, conv_id)
    services.delete_conversation(db, user, conv)
    flash(request, _("Conversation deleted from your messages."))
    return redirect("/messages")


@router.get("/messages/{handle}")
def conversation_page(request: Request, handle: str, page: int = 0, draft: bool = False,
                      db: Session = Depends(get_db), user: User = Depends(require_user)):
    other = get_user_or_404(db, handle)
    if other.id == user.id:
        return redirect("/messages")
    conv = services.find_conversation(db, [user, other])
    return _message_view(request, db, user, conv, [other], page=page, draft=draft,
                         path=f"/messages/{_handle_of(other)}", key=services.draft_key("message", other.id))


@router.post("/messages/{handle}", dependencies=[Depends(verify_csrf)])
def send_message(request: Request, handle: str, body: str = Form(""), fmt: str = Form("markdown", alias="format"),
                 action: str = Form("send"), db: Session = Depends(get_db), user: User = Depends(require_user)):
    other = get_user_or_404(db, handle)
    return _send(request, db, user, other, body, fmt, action, f"/messages/{_handle_of(other)}",
                 services.draft_key("message", other.id))


@router.post("/messages/{handle}/delete", dependencies=[Depends(verify_csrf)])
def delete_conversation(request: Request, handle: str, db: Session = Depends(get_db),
                        user: User = Depends(require_user)):
    other = get_user_or_404(db, handle)
    conv = services.find_conversation(db, [user, other])
    if conv is not None:
        services.delete_conversation(db, user, conv)
    flash(request, _("Conversation with %(name)s deleted from your messages.", name=other.username))
    return redirect("/messages")


@router.get("/pm/{message_id}")
def message_link(request: Request, message_id: int, db: Session = Depends(get_db),
                 user: User | None = Depends(current_user)):
    """A local message's id. Only its conversation's members see it, on the conversation page."""
    from ..models import Message
    msg = db.get(Message, message_id)
    if msg is None or user is None or msg.conversation.member(user) is None:
        raise HTTPException(404, _("No such message."))
    return redirect(f"{services.message_path(msg.conversation, user)}#m{msg.id}")


# ---- drafts ------------------------------------------------------------------------------------


def _safe_next(url: str, default: str = "/") -> str:
    return url if url.startswith("/") and not url.startswith("//") and "\\" not in url else default


@router.get("/drafts")
def drafts_page(request: Request, db: Session = Depends(get_db), user: User = Depends(require_user)):
    """Every saved draft, with a link back to where it continues."""
    items = []
    for d in services.list_drafts(db, user):
        kind, _colon, raw_id = d.key.partition(":")
        target = None
        if raw_id.isdigit():
            from ..models import Conversation
            target = db.get({"thread": Subforum, "reply": Thread, "message": User,
                             "conversation": Conversation}.get(kind, User), int(raw_id))
            if kind == "conversation" and target is not None and target.member(user) is None:
                target = None
        if target is None:
            continue
        if kind == "thread":
            label, url = _("New thread in %(subforum)s", subforum=target.title or target.name), f"{sf_path(target)}/new?draft=1"
        elif kind == "reply":
            if target.deleted:
                continue
            label, url = _("Reply in %(thread)s", thread=target.title), f"/t/{target.id}?page={_last_page_of(db, target)}&draft=1#reply"
        elif kind == "conversation":
            names = ", ".join(u.name for u in target.others(user))
            label, url = _("Message to %(names)s", names=names), f"{services.message_path(target, user)}?draft=1#compose"
        else:
            label, url = _("Message to %(names)s", names=target.name), f"/messages/{_handle_of(target)}?draft=1#compose"
        items.append({"draft": d, "label": label, "url": url})
    return render(request, "drafts.html", user, items=items)


_DRAFT_KEY_RE = re.compile(r"^(thread|reply|message|conversation):\d{1,12}$")


@router.post("/drafts/autosave", dependencies=[Depends(verify_csrf)])
def autosave_draft(key: str = Form(...), body: str = Form(""), title: str = Form(""),
                   fmt: str = Form("markdown", alias="format"), db: Session = Depends(get_db),
                   user: User = Depends(require_user)):
    """Saves a draft while someone types (site.js); answers JSON."""
    if not _DRAFT_KEY_RE.match(key):
        return JSONResponse({"error": _("Unknown draft.")}, status_code=400)
    try:
        draft = services.save_draft(db, user, key, body, fmt, title=title or None)
    except ServiceError as e:
        return JSONResponse({"error": e.message}, status_code=e.status)
    return JSONResponse({"time": draft.updated_at.strftime("%H:%M UTC")})


@router.post("/drafts/discard", dependencies=[Depends(verify_csrf)])
def discard_draft(request: Request, key: str = Form(...), next: str = Form("/drafts"),
                  db: Session = Depends(get_db), user: User = Depends(require_user)):
    services.delete_draft(db, user, key)
    flash(request, _("Draft discarded."))
    return redirect(_safe_next(next, "/drafts"))


# ---- attachments ---------------------------------------------------------------------------


@router.get("/link-previews/{preview_id}/image")
def link_preview_image(preview_id: int, db: Session = Depends(get_db)):
    from ..models import LinkPreview
    pv = db.get(LinkPreview, preview_id)
    if pv is None or not pv.image or pv.image_type not in ("image/jpeg", "image/png"):
        raise HTTPException(404, _("No such image."))
    return Response(pv.image, media_type=pv.image_type, headers={
        "Cache-Control": "public, max-age=86400",
        "Content-Security-Policy": "default-src 'none'; img-src 'self'; style-src 'unsafe-inline'; sandbox"})


@router.get("/uploads/{upload_id}/{name}")
def upload_file(upload_id: int, name: str, db: Session = Depends(get_db),
                user: User | None = Depends(current_user)):
    from ..models import Upload
    from ..uploads import INLINE_TYPES
    upload = db.get(Upload, upload_id)
    if upload is None:
        raise HTTPException(404, _("No such file."))
    # A file attached only to posts in subforums this person can't read isn't theirs to see.
    from ..models import Attachment
    places = []
    for att in db.scalars(select(Attachment).where(Attachment.upload_id == upload.id)):
        item = db.get(Thread, att.thread_id) if att.thread_id else db.get(Post, att.post_id) if att.post_id else None
        if item is not None:
            places.append(item.subforum if isinstance(item, Thread) else item.thread.subforum)
    private = any(not services.federates(sf) and sf.visibility != "local" for sf in places)
    if places and not any(services.can_read_subforum(db, user, sf) for sf in places):
        raise HTTPException(404, _("No such file."))
    if name != upload.filename:
        return RedirectResponse(f"/uploads/{upload.id}/{upload.filename}", status_code=301)
    headers = {"Cache-Control": ("private" if private else "public") + ", max-age=31536000, immutable",
               # Even if something slipped through, the file can't run scripts on this site.
               "Content-Security-Policy": "default-src 'none'; img-src 'self'; style-src 'unsafe-inline'; sandbox"}
    if upload.media_type in INLINE_TYPES:
        return Response(upload.data, media_type=upload.media_type, headers=headers)
    headers["Content-Disposition"] = f'attachment; filename="{upload.filename}"'
    return Response(upload.data, media_type="application/octet-stream" if upload.media_type.startswith(
        ("text/html", "image/svg", "application/xhtml")) else upload.media_type, headers=headers)


# ---- live preview ---------------------------------------------------------------------------


@router.post("/preview", dependencies=[Depends(verify_csrf)])
def preview(body: str = Form(""), fmt: str = Form("markdown", alias="format"), db: Session = Depends(get_db),
            user: User = Depends(require_user)):
    """Render a draft exactly as it will appear once posted (same renderer + sanitizer)."""
    from ..content import render as render_source
    return HTMLResponse(render_source(body[:services.MAX_BODY], fmt, services.mention_lookup(db)), headers={"Cache-Control": "no-store"})


# Examples on the formatting guide; each is rendered by the real renderer so the guide can't drift.
MARKDOWN_EXAMPLES = [
    (N_("Bold, italic"), "**bold** and *italic*"),
    (N_("Strikethrough"), "~~no longer true~~"),
    (N_("Spoiler (inline)"), "The killer is ||the butler||."),
    (N_("Spoiler (block)"), "::: spoiler Ending\nThey all **lived** happily ever after.\n:::"),
    (N_("Link"), "[fedibbs](https://example.com)"),
    (N_("Image"), "![a picture](/static/sample.svg)"),
    (N_("Mention someone"), "Thanks @alice! (or @bob@other.server)"),
    (N_("Quote someone"), "> @alice\n> I think we should meet on Friday."),
    (N_("Plain quote"), "> Just a quote, no name."),
    (N_("Inline code"), "Run `pip install -e .` first."),
    (N_("Code block"), "```\nprint(\"hello\")\n```"),
    (N_("List"), "- apples\n- pears\n\n1. first\n2. second"),
    (N_("Nested list"), "- fruit\n  - apples\n  - pears\n- vegetables"),
    (N_("Heading"), "## A heading"),
    (N_("Table"), "Name | Posts\n--- | ---\nalice | 12\nbob | 3"),
    (N_("Line break"), "Lines you break\nstay broken."),
]
BBCODE_EXAMPLES = [
    (N_("Bold, italic, underline"), "[b]bold[/b], [i]italic[/i] and [u]underlined[/u]"),
    (N_("Strikethrough"), "[s]no longer true[/s]"),
    (N_("Spoiler"), "[spoiler]The killer is the butler.[/spoiler]"),
    (N_("Spoiler with title"), "[spoiler=Ending]They all lived happily ever after.[/spoiler]"),
    (N_("Link"), "[url=https://example.com]fedibbs[/url] or [url]https://example.com[/url]"),
    (N_("Image"), "[img]/static/sample.svg[/img]"),
    (N_("Mention someone"), "Thanks @alice! (or @bob@other.server)"),
    (N_("Quote someone"), "[quote=alice]I think we should meet on Friday.[/quote]"),
    (N_("Plain quote"), "[quote]Just a quote, no name.[/quote]"),
    (N_("Code"), "[code]print(\"hello\")[/code]"),
    (N_("List"), "[list]\n[*]apples\n[*]pears\n[/list]"),
    (N_("Numbered list"), "[list=1]\n[*]first\n[*]second\n[/list]"),
]


@router.get("/help/formatting")
def formatting_help(request: Request, user: User | None = Depends(current_user)):
    from ..content import render as render_source

    def example_profile(handle: str) -> str:   # pretend every name exists, to show what a mention looks like
        return "/u/" + handle

    sections = [
        ("markdown", "Markdown", [(_(lbl), src, render_source(src, "markdown", example_profile))
                                  for lbl, src in MARKDOWN_EXAMPLES]),
        ("bbcode", "BBCode", [(_(lbl), src, render_source(src, "bbcode", example_profile))
                              for lbl, src in BBCODE_EXAMPLES]),
    ]
    return render(request, "formatting_help.html", user, sections=sections)


# ---- reports --------------------------------------------------------------------------------


def _item_path(item) -> str:
    return f"/t/{item.id}" if isinstance(item, Thread) else f"/p/{item.id}"


def _report_form(request: Request, user: User, item, reason: str = "", status_code: int = 200):
    thread = item if isinstance(item, Thread) else item.thread
    if item.deleted or thread.deleted:
        raise HTTPException(404, _("That post was deleted."))
    return render(request, "report.html", user, item=item, thread=thread, sf=thread.subforum,
                  item_path=_item_path(item), reason=reason, max_reason=services.MAX_REPORT_REASON,
                  status_code=status_code)


def _submit_report(request: Request, user: User, item, reason: str, db: Session):
    try:
        report, is_new = services.report_content(db, user, item, reason)
    except ServiceError as e:
        flash(request, e.message, "error")
        return _report_form(request, user, item, reason, status_code=e.status)
    if not is_new:
        flash(request, _("You'd already reported this; your reason was updated."))
    elif report.sent_to:
        flash(request, _("Thanks. Your report was sent to the moderators on %(domain)s.", domain=report.sent_to))
    else:
        flash(request, _("Thanks. The moderators will take a look."))
    return redirect(_item_path(item))


@router.get("/t/{thread_id}/report")
def report_thread_form(request: Request, thread_id: int, db: Session = Depends(get_db),
                       user: User = Depends(require_user)):
    return _report_form(request, user, get_thread_or_404(db, thread_id, user))


@router.post("/t/{thread_id}/report", dependencies=[Depends(verify_csrf)])
def report_thread(request: Request, thread_id: int, reason: str = Form(""), db: Session = Depends(get_db),
                  user: User = Depends(require_user)):
    return _submit_report(request, user, get_thread_or_404(db, thread_id, user), reason, db)


@router.get("/p/{post_id}/report")
def report_post_form(request: Request, post_id: int, db: Session = Depends(get_db),
                     user: User = Depends(require_user)):
    return _report_form(request, user, get_post_or_404(db, post_id, user))


@router.post("/p/{post_id}/report", dependencies=[Depends(verify_csrf)])
def report_post(request: Request, post_id: int, reason: str = Form(""), db: Session = Depends(get_db),
                user: User = Depends(require_user)):
    return _submit_report(request, user, get_post_or_404(db, post_id, user), reason, db)


REPORTS_PER_PAGE = 30


@router.get("/reports")
def reports_page(request: Request, status: str = "open", f: str = "", page: int = 1,
                 db: Session = Depends(get_db), user: User = Depends(require_user)):
    if not services.can_review_reports(db, user):
        raise HTTPException(403, _("Moderators only."))
    status = "closed" if status == "closed" else "open"
    sf = get_subforum_or_404(db, f, user) if f else None
    _none, total = services.list_reports(db, user, status, sf, 0, 0)
    pages = _pages(total, REPORTS_PER_PAGE)
    page = min(max(1, page), pages)
    reports, _total = services.list_reports(db, user, status, sf, (page - 1) * REPORTS_PER_PAGE, REPORTS_PER_PAGE)
    can_delete = {r.id for r in reports if services.can_delete_reported(db, user, r)}
    return render(request, "reports.html", user, reports=reports, status=status, sf=sf, page=page, pages=pages,
                  total=total, can_delete=can_delete,
                  note_counts=services.note_counts(db, user, [r.target_user_id for r in reports]))


@router.post("/reports/{report_id}", dependencies=[Depends(verify_csrf)])
def report_action(request: Request, report_id: int, action: str = Form(...), reason: str = Form(""),
                  db: Session = Depends(get_db), user: User = Depends(require_user)):
    report = db.get(Report, report_id)
    if report is None:
        raise HTTPException(404, _("No such report."))
    if _try(request, services.handle_report, db, user, report, action, reason):
        flash(request, {"delete": _("Deleted the post and resolved the report."),
                        "approve": _("Approved: it's posted now."), "resolve": _("Report resolved."),
                        "dismiss": _("Report dismissed."), "reopen": _("Report reopened.")}[action])
    back = request.headers.get("referer") or "/reports"
    return redirect(back if back.startswith(settings.base_url) or back.startswith("/") else "/reports")


# ---- password reset links ------------------------------------------------------------------


def _reset_page(request: Request, token: str, reset, status_code: int = 200):
    response = render(request, "reset_password.html", None, token=token, reset=reset, status_code=status_code)
    response.headers["Cache-Control"] = "no-store"
    response.headers["Referrer-Policy"] = "no-referrer"  # keep the token out of Referer headers
    return response


@router.get("/reset/{token}")
def reset_password_form(request: Request, token: str, db: Session = Depends(get_db)):
    reset = services.find_password_reset(db, token)
    return _reset_page(request, token, reset, status_code=200 if reset else 404)


@router.post("/reset/{token}", dependencies=[Depends(verify_csrf)])
def reset_password(request: Request, token: str, new: str = Form(""), confirm: str = Form(""),
                   db: Session = Depends(get_db)):
    try:
        target = services.use_password_reset(db, token, new, confirm)
    except ServiceError as e:
        reset = services.find_password_reset(db, token)
        if reset is not None:   # otherwise the page itself says the link has expired
            flash(request, e.message, "error")
        return _reset_page(request, token, reset, status_code=e.status)
    if target.is_suspended:
        request.session.clear()
        flash(request, _("Your password was changed, but this account is suspended."), "error")
        return redirect("/login")
    log_in(request, target)
    flash(request, _("Your password was changed and you're logged in. Any other devices were logged out."))
    return redirect("/")


# ---- moderation log & admin -----------------------------------------------------------------


@router.get("/modlog")
def modlog_page(request: Request, db: Session = Depends(get_db), user: User | None = Depends(current_user)):
    hidden = services.hidden_subforum_ids(db, user)
    entries = db.scalars(select(ModLogEntry).where(or_(ModLogEntry.subforum_id.is_(None),
                                                       ModLogEntry.subforum_id.not_in(hidden)))
                         .order_by(ModLogEntry.created_at.desc()).limit(200)).all()
    return render(request, "modlog.html", user, entries=entries)


@router.get("/admin")
def admin_page(request: Request, q: str = "", db: Session = Depends(get_db), user: User = Depends(require_user)):
    if not user.is_admin:
        raise HTTPException(403, _("Admins only."))
    users_q = select(User).order_by(User.local.desc(), User.created_at.desc()).limit(100)
    if q:
        users_q = users_q.where(or_(User.username.like(f"%{q}%"), User.domain.like(f"%{q}%")))
    users = db.scalars(users_q).all()
    blocks = db.scalars(select(InstanceBlock).order_by(InstanceBlock.domain)).all()
    delivery_stats = dict(db.execute(select(Delivery.status, func.count()).group_by(Delivery.status)).all())
    failed = db.scalars(select(Delivery).where(Delivery.status != "done")
                        .order_by(Delivery.id.desc()).limit(20)).all()
    from ..models import KnownInstance
    directory_waiting = db.scalar(select(func.count()).select_from(KnownInstance)
                                  .where(KnownInstance.pending.is_(True)))
    return render(request, "admin.html", user, users=users, blocks=blocks, q=q, directory_waiting=directory_waiting,
                  ip_bans=services.ip_bans(db), my_address=_client_address(request),
                  deleted_subforums=services.deleted_subforums(db),
                  delivery_stats=delivery_stats, failed=failed, durations=services.DURATIONS)


def _settings_page(request: Request, user: User, values: dict | None = None, errors: dict | None = None,
                   status_code: int = 200):
    from .. import config
    groups: dict[str, list] = {}
    for opt in config.OPTIONS:
        if opt.live:
            current = getattr(settings, opt.attr)
            shown = values[opt.key] if values and opt.key in values else (
                current if opt.kind == "bool" else opt.display(current))
            groups.setdefault(opt.group, []).append({"opt": opt, "value": shown, "locked": opt.from_env(),
                                                      "error": (errors or {}).get(opt.key)})
    server = [{"opt": o, "value": o.display(getattr(settings, o.attr)), "locked": o.from_env()}
              for o in config.OPTIONS if not o.live and not o.secret]
    return render(request, "admin_settings.html", user, groups=groups, server=server,
                  config_path=str(config.CONFIG_PATH.resolve()), status_code=status_code)


@router.get("/admin/settings")
def admin_settings(request: Request, user: User = Depends(require_user)):
    services.require_admin(user)
    return _settings_page(request, user)


@router.post("/admin/settings", dependencies=[Depends(verify_csrf)])
async def save_admin_settings(request: Request, user: User = Depends(require_user)):
    """Validate the form, write changed settings to config.toml and apply them immediately."""
    import logging
    from .. import config
    services.require_admin(user)
    form = await request.form()
    values, errors, changes = {}, {}, {}
    for opt in config.OPTIONS:
        if not opt.live or opt.from_env():
            continue
        raw = form.get(opt.key) is not None if opt.kind == "bool" else str(form.get(opt.key, ""))
        values[opt.key] = raw
        try:
            value = opt.parse(raw)
        except config.ConfigError as e:
            errors[opt.key] = str(e)
            continue
        if value != getattr(settings, opt.attr):
            changes[opt.key] = value
    if errors:
        flash(request, _("Nothing was saved: fix the settings marked below."), "error")
        return _settings_page(request, user, values, errors, status_code=400)
    if not changes:
        flash(request, _("No changes to save."))
        return redirect("/admin/settings")
    try:
        config.save_settings(changes)
    except config.ConfigError as e:
        flash(request, str(e), "error")
        return _settings_page(request, user, values, status_code=400)
    logging.getLogger("fedibbs").info("admin %s changed settings: %s", user.username, ", ".join(changes))
    flash(request, ngettext("Saved %(num)s setting to config.toml:", "Saved %(num)s settings to config.toml:",
                            len(changes)) + " "
                   + ", ".join(changes) + ".")
    return redirect("/admin/settings")


@router.post("/admin/ip-bans", dependencies=[Depends(verify_csrf)])
def admin_ip_bans(request: Request, action: str = Form("ban"), network: str = Form(""), reason: str = Form(""),
                  duration: str = Form(""), ban_id: int = Form(0), db: Session = Depends(get_db),
                  user: User = Depends(require_user)):
    if not user.is_admin:
        raise HTTPException(403, _("Admins only."))
    if action == "unban":
        services.unban_ip(db, user, ban_id)
        flash(request, _("Ban lifted."))
    elif _try(request, services.ban_ip, db, user, network, reason, duration, _client_address(request)):
        flash(request, _("Banned %(address)s.", address=network.strip()))
    return redirect("/admin#ip-bans")


@router.post("/admin/users/{user_id}", dependencies=[Depends(verify_csrf)])
def admin_user_action(request: Request, user_id: int, action: str = Form(...), reason: str = Form(""),
                      duration: str = Form(""), remove_content: bool = Form(False),
                      db: Session = Depends(get_db), user: User = Depends(require_user)):
    target = db.get(User, user_id)
    if target is None:
        raise HTTPException(404)
    fn = {
        "suspend": lambda: services.set_suspended(db, user, target, True, reason, duration, remove_content),
        "unsuspend": lambda: services.set_suspended(db, user, target, False, reason),
        "silence": lambda: services.set_silenced(db, user, target, True, reason, duration),
        "unsilence": lambda: services.set_silenced(db, user, target, False, reason),
        "make_admin": lambda: services.set_admin(db, user, target, True),
        "remove_admin": lambda: services.set_admin(db, user, target, False),
    }.get(action)
    if fn is None:
        raise HTTPException(400)
    if _try(request, fn):
        with_posts = " (and deleted all their posts)" if action == "suspend" and remove_content else ""
        flash(request, f"{action.replace('_', ' ').capitalize()}: {target.handle}{with_posts}")
    return redirect("/admin")


@router.post("/admin/users/{user_id}/reset-link", dependencies=[Depends(verify_csrf)])
def admin_reset_link(request: Request, user_id: int, db: Session = Depends(get_db),
                     user: User = Depends(require_user)):
    services.require_admin(user)
    target = db.get(User, user_id)
    if target is None:
        raise HTTPException(404)
    link, reset = services.create_password_reset(db, target, created_by=user)
    # Shown on this page only (not in a redirect or flash message): the token isn't stored anywhere.
    response = render(request, "admin_reset_link.html", user, target=target, link=link, reset=reset)
    response.headers["Cache-Control"] = "no-store"
    return response


@router.post("/admin/blocks", dependencies=[Depends(verify_csrf)])
def admin_blocks(request: Request, domain: str = Form(...), reason: str = Form(""), action: str = Form("block"),
                 severity: str = Form("block"), db: Session = Depends(get_db), user: User = Depends(require_user)):
    if action == "unblock":
        ok = _try(request, services.unblock_domain, db, user, domain)
        done = _("Removed the limit on %(domain)s.", domain=domain)
    else:
        ok = _try(request, services.block_domain, db, user, domain, reason, severity)
        done = (_("Blocked %(domain)s.", domain=domain) if severity == "block"
                else _("New posts from %(domain)s will wait for approval.", domain=domain))
    if ok:
        flash(request, done)
    return redirect("/admin")


@router.get("/admin/groups")
def admin_groups(request: Request, db: Session = Depends(get_db), user: User = Depends(require_user)):
    services.require_admin(user)
    groups = services.user_groups(db)
    counts = dict(db.execute(select(UserGroupMember.group_id, func.count()).group_by(UserGroupMember.group_id)).all())
    return render(request, "admin_groups.html", user, groups=groups, counts=counts, colours=services.TAG_COLOURS)


@router.post("/admin/groups", dependencies=[Depends(verify_csrf)])
def admin_group_action(request: Request, action: str = Form(...), group_id: str = Form(""), name: str = Form(""),
                       colour: str = Form("grey"), show_badge: bool = Form(False), db: Session = Depends(get_db),
                       user: User = Depends(require_user)):
    services.require_admin(user)
    if action == "create":
        if _try(request, services.create_group, db, user, name, colour, show_badge):
            flash(request, _("Added the group “%(name)s”.", name=" ".join(name.split())))
        return redirect("/admin/groups")
    group = db.get(UserGroup, int(group_id)) if group_id.isdigit() else None
    if group is None:
        raise HTTPException(404, _("No such group."))
    if action == "update":
        if _try(request, services.update_group, db, user, group, name, colour, show_badge):
            flash(request, _("Saved the group."))
    elif action == "delete":
        label = group.name
        if _try(request, services.delete_group, db, user, group):
            flash(request, _("Deleted the group “%(name)s”.", name=label))
    elif action in ("up", "down"):
        _try(request, services.move_group, db, user, group, action)
    else:
        raise HTTPException(400)
    return redirect("/admin/groups")


@router.get("/admin/groups/{group_id}")
def admin_group(request: Request, group_id: int, db: Session = Depends(get_db), user: User = Depends(require_user)):
    services.require_admin(user)
    group = db.get(UserGroup, group_id)
    if group is None:
        raise HTTPException(404, _("No such group."))
    used = db.scalars(select(Subforum).join(SubforumGroupRule, SubforumGroupRule.subforum_id == Subforum.id)
                      .where(SubforumGroupRule.group_id == group.id).distinct().order_by(Subforum.name)).all()
    return render(request, "admin_group.html", user, group=group, members=services.group_members(db, group), used=used)


@router.post("/admin/groups/{group_id}/members", dependencies=[Depends(verify_csrf)])
def admin_group_members(request: Request, group_id: int, action: str = Form(...), names: str = Form(""),
                        user_id: int | None = Form(None), db: Session = Depends(get_db),
                        user: User = Depends(require_user)):
    services.require_admin(user)
    group = db.get(UserGroup, group_id)
    if group is None:
        raise HTTPException(404, _("No such group."))
    if action == "add":
        added, unknown = services.add_group_members(db, user, group, names)
        if added:
            flash(request, _("Added %(names)s.", names=", ".join((u.username for u in added))))
        if unknown:
            flash(request, _("No local user called %(names)s.", names=", ".join(unknown)), "error")
        if not added and not unknown:
            flash(request, _("They're already in the group."))
    elif action == "remove":
        member = db.get(User, user_id) if user_id else None
        if member is None:
            raise HTTPException(404)
        services.remove_group_member(db, user, group, member)
        flash(request, _("Removed %(name)s.", name=member.username))
    else:
        raise HTTPException(400)
    return redirect(f"/admin/groups/{group.id}")


@router.post("/f/{handle}/mod/visibility", dependencies=[Depends(verify_csrf)])
def mod_visibility(request: Request, handle: str, visibility: str = Form(...), group_id: list[int] = Form([]),
                   db: Session = Depends(get_db), user: User = Depends(require_user)):
    """Admins: who can read this subforum, and whether it federates."""
    sf = get_subforum_or_404(db, handle, user)
    if _try(request, services.set_visibility, db, user, sf, visibility, group_id):
        flash(request, _("Saved who can read it."))
    return redirect(f"{sf_path(sf)}/mod#visibility")


@router.post("/f/{handle}/mod/groups", dependencies=[Depends(verify_csrf)])
def mod_group_rules(request: Request, handle: str, kind: str = Form(...), group_id: list[int] = Form([]),
                    db: Session = Depends(get_db), user: User = Depends(require_user)):
    """Limit who can start threads ("post") or reply ("reply") here to some groups (none: no limit)."""
    sf = get_subforum_or_404(db, handle, user)
    if kind not in ("post", "reply"):
        raise HTTPException(400)
    if _try(request, services.set_rule_groups, db, user, sf, kind, group_id):
        flash(request, _("Saved who can start threads here.") if kind == "post" else _("Saved who can reply here."))
    return redirect(f"{sf_path(sf)}/mod#groups")


@router.get("/admin/categories")
def admin_categories(request: Request, db: Session = Depends(get_db), user: User = Depends(require_user)):
    services.require_admin(user)
    cats = services.categories(db)
    groups = {cat.id: [] for cat in cats} | {None: []}
    every = db.scalars(select(Subforum).where(Subforum.local.is_(True), Subforum.deleted.is_(False))
                       .order_by(Subforum.position, Subforum.name)).all()
    for sf in every:
        if services.live_parent(sf) is None:
            groups.setdefault(sf.category_id, []).append(sf)
    return render(request, "admin_categories.html", user, cats=cats, groups=groups, every=every,
                  children=services.child_subforums(db, [sf.id for sf in every], everything=True))


@router.post("/admin/categories", dependencies=[Depends(verify_csrf)])
def admin_category_action(request: Request, action: str = Form(...), name: str = Form(""),
                          category_id: int | None = Form(None), db: Session = Depends(get_db),
                          user: User = Depends(require_user)):
    services.require_admin(user)
    if action == "create":
        if _try(request, services.create_category, db, user, name):
            flash(request, _("Added the category “%(name)s”.", name=" ".join(name.split())))
        return redirect("/admin/categories")
    cat = db.get(Category, category_id) if category_id else None
    if cat is None:
        raise HTTPException(404)
    if action == "rename":
        if _try(request, services.rename_category, db, user, cat, name):
            flash(request, _("Renamed the category."))
    elif action == "delete":
        label = cat.name
        if _try(request, services.delete_category, db, user, cat):
            flash(request, _("Deleted the category “%(name)s”. Its subforums are now under Other.", name=label))
    elif action in ("up", "down"):
        _try(request, services.move_category, db, user, cat, action)
    else:
        raise HTTPException(400)
    return redirect(f"/admin/categories#cat-{cat.id}" if action != "delete" else "/admin/categories")


@router.post("/admin/subforums/{sf_id}/placement", dependencies=[Depends(verify_csrf)])
def admin_subforum_placement(request: Request, sf_id: int, action: str = Form(...), category_id: str = Form(""),
                             db: Session = Depends(get_db), user: User = Depends(require_user)):
    services.require_admin(user)
    sf = db.get(Subforum, sf_id)
    if sf is None:
        raise HTTPException(404)
    if action == "category" and category_id.startswith("in-"):
        parent = db.get(Subforum, int(category_id[3:])) if category_id[3:].isdigit() else None
        if parent is None:
            raise HTTPException(404)
        _try(request, services.set_subforum_parent, db, user, sf, parent)
    elif action == "category":
        cat = db.get(Category, int(category_id)) if category_id.isdigit() else None
        if category_id and cat is None:
            raise HTTPException(404)
        _try(request, services.set_subforum_category, db, user, sf, cat)
    elif action in ("up", "down"):
        _try(request, services.move_subforum, db, user, sf, action)
    else:
        raise HTTPException(400)
    return redirect(f"/admin/categories#sf-{sf.id}")


@router.post("/admin/deliveries/retry", dependencies=[Depends(verify_csrf)])
def admin_retry(request: Request, db: Session = Depends(get_db), user: User = Depends(require_user)):
    services.require_admin(user)
    from sqlalchemy import update
    from ..models import utcnow
    db.execute(update(Delivery).where(Delivery.status == "failed")
               .values(status="pending", attempts=0, next_attempt_at=utcnow()))
    db.commit()
    worker.wake()
    flash(request, _("Requeued failed deliveries."))
    return redirect("/admin")
