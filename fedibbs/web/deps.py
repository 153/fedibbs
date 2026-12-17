"""Session auth, CSRF, flash messages and template setup."""

from __future__ import annotations

import hmac
import re
import secrets
from datetime import datetime
from pathlib import Path

from fastapi import Depends, HTTPException, Request
from fastapi.templating import Jinja2Templates
from jinja2 import pass_context
from markupsafe import Markup
from sqlalchemy.orm import Session

from .. import REPOSITORY, __version__, i18n, themes
from ..config import settings
from ..db import get_db
from ..i18n import _, ngettext
from ..models import Subforum, User, utcnow

templates = Jinja2Templates(directory=str(Path(__file__).resolve().parent.parent / "templates"))
templates.env.add_extension("jinja2.ext.loopcontrols")   # {% continue %}


class LoginRequired(Exception):
    pass


def current_user(request: Request, db: Session = Depends(get_db)) -> User | None:
    uid = request.session.get("uid")
    if not uid:
        return None
    user = db.get(User, uid)
    if user is None or not user.local or request.session.get("sv", 0) != (user.session_version or 0):
        request.session.pop("uid", None)  # gone, or logged out everywhere by a password change
        return None
    i18n.choose(user.language)
    return user


def log_in(request: Request, user: User) -> None:
    """Start a fresh session for `user` (dropping anything kept from before logging in)."""
    request.session.clear()
    request.session["uid"] = user.id
    request.session["sv"] = user.session_version or 0


def require_user(user: User | None = Depends(current_user)) -> User:
    if user is None:
        raise LoginRequired()
    return user


def csrf_token(request: Request) -> str:
    tok = request.session.get("csrf")
    if not tok:
        tok = secrets.token_urlsafe(32)
        request.session["csrf"] = tok
    return tok


async def verify_csrf(request: Request) -> None:
    form = await request.form()
    sent = form.get("csrf") or ""
    expected = request.session.get("csrf") or ""
    if not expected or not hmac.compare_digest(str(sent), expected):
        raise HTTPException(403, _("Invalid or missing CSRF token. Reload the page and try again."))
    check_address(request)


def client_address(request: Request) -> str:
    return request.client.host if request.client else "unknown"


def check_address(request: Request) -> None:
    """Every form this site posts (signing up, logging in, posting) is refused from a banned address;
    logging out still works. Also keeps a logged-in user's last address."""
    if request.url.path == "/logout":
        return
    from ..db import SessionLocal
    from ..services import ip_ban_for, note_address
    address = client_address(request)
    with SessionLocal() as db:
        ban = ip_ban_for(db, address)
        if ban is not None:
            raise HTTPException(403, _("Your network address is banned from posting here.") + (" " + _("Reason: %(reason)s", reason=ban.reason) if ban.reason else ""))
        uid = request.session.get("uid")
        user = db.get(User, uid) if uid else None
        if user is not None:
            note_address(db, user, address)


def flash(request: Request, message: str, kind: str = "info") -> None:
    # Assign a new list: changing the stored list in place wouldn't mark the session as changed.
    request.session["flash"] = [*request.session.get("flash", []), [kind, message]]


def pop_flashes(request: Request) -> list:
    return request.session.pop("flash", [])


# ---- template helpers ---------------------------------------------------------------


def sf_path(sf: Subforum) -> str:
    return f"/f/{sf.name}" if sf.local else f"/f/{sf.name}@{sf.domain}"


def user_path(u: User) -> str:
    return f"/u/{u.username}" if u.local else f"/u/{u.username}@{u.domain}"


def timeago(dt: datetime | None) -> str:
    if dt is None:
        return ""
    secs = int((utcnow() - dt).total_seconds())
    if secs < 60:
        return _("just now")
    if secs >= 31536000:
        return ngettext("%(num)s year ago", "%(num)s years ago", secs // 31536000)
    if secs >= 2592000:
        return ngettext("%(num)s month ago", "%(num)s months ago", secs // 2592000)
    if secs >= 86400:
        return ngettext("%(num)s day ago", "%(num)s days ago", secs // 86400)
    if secs >= 3600:
        return ngettext("%(num)s hour ago", "%(num)s hours ago", secs // 3600)
    return ngettext("%(num)s minute ago", "%(num)s minutes ago", secs // 60)


_STATIC_DIR = Path(__file__).resolve().parent.parent / "static"
_static_versions: dict[str, str] = {}


def static_url(name: str) -> str:
    """/static/<name>?v=<content hash>, so browsers fetch the new file after an upgrade."""
    import hashlib
    if name not in _static_versions:
        try:
            _static_versions[name] = hashlib.sha256((_STATIC_DIR / name).read_bytes()).hexdigest()[:10]
        except OSError:
            _static_versions[name] = ""
    v = _static_versions[name]
    return f"/static/{name}?v={v}" if v else f"/static/{name}"


def _page_text(message: str, **values) -> Markup:
    """`_` in a page: the text may hold markup, and the values put into it are escaped. Never give it
    anything typed by a user as the text; for a text held in a variable there's `tr`, which is escaped."""
    text = Markup(_(message))
    return text % values if values else text


def _page_ntext(one: str, many: str, n: int, **values) -> Markup:
    return Markup(i18n.plural(one, many, n)) % {"num": n, **values}


def _js_text() -> Markup:
    """The translations site.js needs, as JSON; nothing for English, which it has itself."""
    import json
    texts = i18n.script_texts()
    return Markup(json.dumps(texts, ensure_ascii=False).replace("<", "\\u003c")) if texts else Markup("")


templates.env.globals.update(
    _=_page_text,
    ngettext=_page_ntext,
    tr=lambda text: _(text) if text else "",
    js_text=_js_text,
    language=i18n.current,
    languages=i18n.languages,
    static_url=static_url,
    sf_path=sf_path,
    user_path=user_path,
    settings=settings,
    version=__version__,
    repository=REPOSITORY,
)
def absolute_time(dt: datetime | None) -> str:
    return dt.strftime("%Y-%m-%d %H:%M") if dt else ""


@pass_context
def when(ctx, dt: datetime | None) -> str:
    """A timestamp in the viewer's preferred style: "17 minutes ago" or "2026-12-07 19:04" (UTC)."""
    user = ctx.get("user")
    if user is not None and user.time_format == "absolute":
        return absolute_time(dt)
    return timeago(dt)


@pass_context
def when_other(ctx, dt: datetime | None) -> str:
    """The other style, for hover text."""
    user = ctx.get("user")
    if user is not None and user.time_format == "absolute":
        return timeago(dt)
    return (absolute_time(dt) + " UTC") if dt else ""


def day(dt: datetime | None) -> str:
    """A plain date, e.g. "Dec 7, 2026"."""
    return i18n.format_day(dt) if dt else ""


def timeleft(dt: datetime | None) -> str:
    """Time until `dt`: "in 3 days", "in 5 hours", "in a moment"."""
    if dt is None:
        return ""
    secs = int((dt - utcnow()).total_seconds())
    if secs >= 86400:
        return ngettext("in %(num)s day", "in %(num)s days", secs // 86400)
    if secs >= 3600:
        return ngettext("in %(num)s hour", "in %(num)s hours", secs // 3600)
    if secs >= 60:
        return ngettext("in %(num)s minute", "in %(num)s minutes", secs // 60)
    return _("in a moment")


templates.env.filters["timeago"] = when
templates.env.filters["timeleft"] = timeleft
templates.env.filters["day"] = day
templates.env.filters["iso"] = when_other


def show_nsfw(request: Request, user: User | None) -> bool:
    """Whether to show NSFW subforums: the user's setting, or (logged out) what they chose this visit."""
    return user.show_nsfw if user is not None else bool(request.session.get("show_nsfw"))


THEME_COOKIE = "theme"
ACCENT_COOKIE = "accent"


def chosen_theme(request: Request, user: User | None) -> str | None:
    """The theme the reader picked: their account's, or (logged out) the theme cookie. None: no pick."""
    if user is not None:
        return themes.valid(user.theme)
    return themes.valid(request.cookies.get(THEME_COOKIE))


def accent_for(request: Request, user: User | None) -> str | None:
    """The reader's own accent colour (six hex digits), or None for the theme's."""
    if user is not None:
        return themes.valid_accent(user.accent)
    return themes.valid_accent(request.cookies.get(ACCENT_COOKIE))


def theme_for(request: Request, user: User | None) -> str:
    return chosen_theme(request, user) or themes.valid(settings.default_theme) or "auto"


def render(request: Request, name: str, user: User | None, status_code: int = 200, **ctx):
    unread = unread_messages = drafts = open_reports = 0
    if user is not None:
        from ..db import SessionLocal
        from ..services import draft_count, open_report_count, unread_count, unread_message_count
        with SessionLocal() as db:
            unread = unread_count(db, user)
            unread_messages = unread_message_count(db, user)
            drafts = draft_count(db, user)
            open_reports = open_report_count(db, user)
    ctx.update(
        user=user,
        csrf=csrf_token(request),
        flashes=pop_flashes(request),
        unread_notifications=unread,
        unread_messages=unread_messages,
        draft_count=drafts,
        open_reports=open_reports,
        show_nsfw=show_nsfw(request, user),
        theme=theme_for(request, user),
        chosen_theme=chosen_theme(request, user),
        themes=themes.THEMES,
        theme_names={key: name for key, name, _ in themes.THEMES},
        dark_themes=themes.DARK,
        accent=accent_for(request, user),
        accent_presets=themes.ACCENT_PRESETS,
    )
    return templates.TemplateResponse(request, name, ctx, status_code=status_code)


_BLOCKQUOTE_RE = re.compile(r"<blockquote\b[^>]*>(?:(?!<blockquote\b).)*?</blockquote>", re.S | re.I)


def _excerpt(html_text: str | None, length: int = 140) -> str:
    """One line of a post's own words: quoted blocks are left out (innermost first)."""
    from ..content import html_to_text
    text = html_text or ""
    while True:
        stripped = _BLOCKQUOTE_RE.sub(" ", text)
        if stripped == text:
            break
        text = stripped
    text = " ".join(html_to_text(text).split()) or " ".join(html_to_text(html_text or "").split())
    return text if len(text) <= length else text[: length - 1] + "…"


templates.env.filters["excerpt"] = _excerpt


def _first_line(text: str | None, html: bool = False) -> str:
    from ..content import first_line
    return first_line(text, is_html=html)


templates.env.filters["first_line"] = _first_line


def _youtube(html_text: str | None) -> str | None:
    from ..content import youtube_embed_url
    return youtube_embed_url(html_text)


_IMG_TAG_RE = re.compile(r"<img (?![^>]*\bloading=)")


def _local_links(html_text: str | None, object_links: str | None = None):
    """Sanitized content, with links to threads and replies we hold pointed at our copy.
    `object_links` is the item's stored FEP-e232 map, if it has one."""
    from ..db import SessionLocal
    from ..objectlinks import localize, parse_aliases
    html_text = html_text or ""
    if "<img " in html_text:
        # Pictures in posts load only as they're scrolled near.
        html_text = _IMG_TAG_RE.sub('<img loading="lazy" decoding="async" ', html_text)
    if 'href="http' not in html_text:
        return Markup(html_text)
    with SessionLocal() as db:
        return Markup(localize(db, html_text, parse_aliases(object_links)))


templates.env.filters["local_links"] = _local_links


def _upload_hint() -> str:
    from ..uploads import allowed_description
    return allowed_description()


def _is_inline_image(media_type: str | None) -> bool:
    """Shown with <img> (which never runs scripts). Local uploads only get image/* types
    after Pillow has checked them; remote servers' images are shown as they describe them."""
    return (media_type or "").startswith("image/")


templates.env.filters["youtube"] = _youtube


def _hostname(url: str | None) -> str:
    from urllib.parse import urlsplit
    host = (urlsplit(url or "").hostname or "").lower()
    return host[4:] if host.startswith("www.") else host


templates.env.filters["hostname"] = _hostname
def _format_size(n: int) -> str:
    from ..uploads import format_size
    return format_size(n)


from ..smilies import SMILIES as _SMILIES  # noqa: E402

def _duration_text(seconds: int) -> str:
    from ..services import _duration_text as text
    return text(int(seconds or 0))


def _refresh_wait_text(seconds: int) -> str:
    from ..ratelimit import wait_text
    return wait_text(int(seconds or 0))


def _sf_trail(sf):
    from ..services import subforum_trail
    return subforum_trail(sf)


def _federates(sf):
    from ..services import federates
    return federates(sf)


def _open_to_guests(sf) -> bool:
    """Guests (and so feed readers) can read it: it and every subforum it's inside are public or local."""
    from ..services import subforum_trail
    return all(p.visibility in ("public", "local") for p in [sf, *subforum_trail(sf)])


def _css_url(sf, user) -> str | None:
    """Where a subforum's own stylesheet is, if this reader gets it. The hash changes with it."""
    import hashlib
    from ..services import subforum_stylesheet
    css = subforum_stylesheet(sf, user)
    return f"{sf_path(sf)}/style.css?v={hashlib.sha256(css.encode()).hexdigest()[:10]}" if css else None


def _description_text(sf) -> str:
    """A subforum's description as Markdown, to edit."""
    from ..content import html_to_markdown
    return html_to_markdown(sf.description or "").strip()


def _bio_text(user) -> str:
    from ..services import bio_text
    return bio_text(user)


templates.env.globals.update(css_url=_css_url, description_text=_description_text, bio_text=_bio_text, sf_trail=_sf_trail, federates=_federates, open_to_guests=_open_to_guests, refresh_wait_text=_refresh_wait_text, duration_text=_duration_text, smilie_list=_SMILIES, upload_hint=_upload_hint, is_inline_image=_is_inline_image, format_size=_format_size)
