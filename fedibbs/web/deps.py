"""Session auth, CSRF, flash messages and template setup."""

from __future__ import annotations

import hmac
import secrets
from datetime import datetime
from pathlib import Path

from fastapi import Depends, HTTPException, Request
from fastapi.templating import Jinja2Templates
from sqlalchemy.orm import Session

from .. import __version__
from ..config import settings
from ..db import get_db
from ..models import Subforum, User, utcnow

templates = Jinja2Templates(directory=str(Path(__file__).resolve().parent.parent / "templates"))


class LoginRequired(Exception):
    pass


def current_user(request: Request, db: Session = Depends(get_db)) -> User | None:
    uid = request.session.get("uid")
    if not uid:
        return None
    user = db.get(User, uid)
    if user is None or not user.local:
        request.session.pop("uid", None)
        return None
    return user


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
        raise HTTPException(403, "Invalid or missing CSRF token. Reload the page and try again.")


def flash(request: Request, message: str, kind: str = "info") -> None:
    request.session.setdefault("flash", []).append([kind, message])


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
        return "just now"
    for unit, size in (("year", 31536000), ("month", 2592000), ("day", 86400), ("hour", 3600), ("minute", 60)):
        if secs >= size:
            n = secs // size
            return f"{n} {unit}{'s' if n != 1 else ''} ago"
    return "just now"


templates.env.globals.update(
    sf_path=sf_path,
    user_path=user_path,
    settings=settings,
    version=__version__,
)
templates.env.filters["timeago"] = timeago
templates.env.filters["iso"] = lambda dt: dt.strftime("%Y-%m-%d %H:%M UTC") if dt else ""


def render(request: Request, name: str, user: User | None, status_code: int = 200, **ctx):
    ctx.update(
        user=user,
        csrf=csrf_token(request),
        flashes=pop_flashes(request),
    )
    return templates.TemplateResponse(request, name, ctx, status_code=status_code)
