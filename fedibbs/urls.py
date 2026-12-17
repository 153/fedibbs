"""Canonical URLs (= ActivityPub ids) for local objects."""

from __future__ import annotations

import uuid

from .config import settings


def base() -> str:
    return settings.base_url


def user(name: str) -> str:
    return f"{base()}/u/{name}"


def subforum(name: str) -> str:
    return f"{base()}/f/{name}"


def thread(thread_id: int) -> str:
    return f"{base()}/t/{thread_id}"


def post(post_id: int) -> str:
    return f"{base()}/p/{post_id}"


def message(message_id: int) -> str:
    return f"{base()}/pm/{message_id}"


def conversation(conversation_id: int) -> str:
    return f"{base()}/pm/c/{conversation_id}"


def instance_actor() -> str:
    return f"{base()}/actor"


def report_actor() -> str:
    return f"{base()}/actor/reports"


def shared_inbox() -> str:
    return f"{base()}/inbox"


def activity(kind: str) -> str:
    return f"{base()}/activities/{kind.lower()}/{uuid.uuid4()}"


def is_local(url: str | None) -> bool:
    return bool(url) and (url == base() or url.startswith(base() + "/"))


def password_reset(token: str) -> str:
    return f"{base()}/reset/{token}"
