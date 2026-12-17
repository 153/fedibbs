"""ActivityPub / discovery HTTP endpoints."""

from __future__ import annotations

import json
import logging

from fastapi import APIRouter, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse, Response
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from .. import REPOSITORY, __version__, urls
from ..config import settings
from ..db import SessionLocal
from ..services import federates
from ..models import Post, Subforum, Thread, User, utcnow
from . import AP_CONTENT_TYPE, id_of, serialize
from .fetch import FetchError, actor_for_key, find_actor, hostname_of, instance_keys, is_domain_blocked
from .inbox import InboxError, handle
from .signatures import SignatureError, verify_request

log = logging.getLogger("fedibbs.routes")
router = APIRouter()

MAX_INBOX_BODY = 1024 * 1024


class APResponse(JSONResponse):
    media_type = AP_CONTENT_TYPE


# ---- discovery ---------------------------------------------------------------------


@router.get("/.well-known/webfinger")
def webfinger(resource: str = ""):
    with SessionLocal() as db:
        name = None
        if resource.startswith("acct:"):
            acct = resource[5:].lstrip("@!")
            if "@" in acct:
                name, domain = acct.rsplit("@", 1)
                if domain.lower() != settings.domain.lower():
                    raise HTTPException(404)
        elif urls.is_local(resource):
            name = resource.rstrip("/").rsplit("/", 1)[-1]
        if not name:
            raise HTTPException(404)
        name = name.lower()
        # This server's own accounts. Mastodon looks the first one up before it answers our requests,
        # which that account signs.
        for actor in (serialize.instance_actor(""), serialize.report_actor("")):
            if name == actor["preferredUsername"] or resource == actor["id"]:
                return JSONResponse(
                    {"subject": f"acct:{actor['preferredUsername']}@{settings.domain}", "aliases": [actor["id"]],
                     "links": [{"rel": "self", "type": AP_CONTENT_TYPE, "href": actor["id"]}]},
                    media_type="application/jrd+json",
                )
        user = db.scalar(select(User).where(User.local.is_(True), User.username == name))
        sf = db.scalar(select(Subforum).where(Subforum.local.is_(True), Subforum.name == name))
        if sf is not None and not federates(sf):          # kept on this server: unknown elsewhere
            sf = None
        target = user or sf
        if target is None:
            raise HTTPException(404)
        if user is not None and user.deleted_at is not None:
            raise HTTPException(410)
        links = [
            {"rel": "http://webfinger.net/rel/profile-page", "type": "text/html", "href": target.ap_id},
            {"rel": "self", "type": AP_CONTENT_TYPE, "href": target.ap_id},
        ]
        if sf is not None:
            links[-1]["properties"] = {"https://www.w3.org/ns/activitystreams#type": "Group"}
        return JSONResponse(
            {"subject": f"acct:{name}@{settings.domain}", "aliases": [target.ap_id], "links": links},
            media_type="application/jrd+json",
        )


@router.get("/.well-known/nodeinfo")
def nodeinfo_index():
    return {"links": [{"rel": "http://nodeinfo.diaspora.software/ns/schema/2.1",
                       "href": f"{urls.base()}/nodeinfo/2.1"}]}


@router.get("/nodeinfo/2.1")
def nodeinfo():
    with SessionLocal() as db:
        users = db.scalar(select(func.count()).select_from(User).where(User.local.is_(True)))
        threads = db.scalar(select(func.count()).select_from(Thread).where(Thread.local.is_(True)))
        posts = db.scalar(select(func.count()).select_from(Post).where(Post.local.is_(True)))
    return {
        "version": "2.1",
        "software": {"name": "fedibbs", "version": __version__, "repository": REPOSITORY,
                     "homepage": REPOSITORY},
        "protocols": ["activitypub"],
        "services": {"inbound": [], "outbound": []},
        "openRegistrations": settings.open_signups,
        "usage": {"users": {"total": users}, "localPosts": threads + posts, "localComments": posts},
        "metadata": {"nodeName": settings.instance_name, "fedibbsDirectory": f"{urls.base()}/api/directory"},
    }


@router.get("/api/directory")
def directory():
    """This server's subforums and the servers it lists, for other fedibbs servers' discover pages."""
    from datetime import timezone
    with SessionLocal() as db:
        sfs = [sf for sf in db.scalars(select(Subforum).where(Subforum.local.is_(True), Subforum.deleted.is_(False))
                                       .order_by(Subforum.name)) if federates(sf)]
        threads = dict(db.execute(select(Thread.subforum_id, func.count())
                                  .where(Thread.deleted.is_(False)).group_by(Thread.subforum_id)).all())
        last = dict(db.execute(select(Thread.subforum_id, func.max(Thread.last_activity_at))
                               .where(Thread.deleted.is_(False)).group_by(Thread.subforum_id)).all())
        from ..models import Subscription
        subs = dict(db.execute(select(Subscription.subforum_id, func.count())
                               .where(Subscription.accepted.is_(True)).group_by(Subscription.subforum_id)).all())
        items = [{
            "id": sf.ap_id,
            "name": sf.name,
            "title": sf.title or sf.name,
            "summary": sf.description or "",
            "subscribers": subs.get(sf.id, 0),
            "threads": threads.get(sf.id, 0),
            "lastActivity": last[sf.id].replace(tzinfo=timezone.utc).isoformat() if last.get(sf.id) else None,
            "sensitive": sf.nsfw,
            "category": sf.category.name if sf.category else None,
        } for sf in sfs]
        from ..discovery import shared_peers
        peers = shared_peers(db)
    return JSONResponse({"software": "fedibbs", "name": settings.instance_name, "subforums": items, "peers": peers},
                        headers={"Cache-Control": "public, max-age=900"})


@router.get("/actor")
def get_instance_actor():
    with SessionLocal() as db:
        _, pub = instance_keys(db)
    return APResponse(serialize.instance_actor(pub))


def get_site_actor():
    """What / answers an ActivityPub server."""
    with SessionLocal() as db:
        _, pub = instance_keys(db)
        since = db.scalar(select(func.min(User.created_at)).where(User.local.is_(True))) or utcnow()
    return APResponse(serialize.site_actor(pub, since), headers={"Vary": "Accept"})


@router.get("/actor/reports")
def get_report_actor():
    with SessionLocal() as db:
        _, pub = instance_keys(db)
    return APResponse(serialize.report_actor(pub))


@router.get("/emojis/{name}")
def get_emoji(name: str):
    """A smilie as a custom emoji, for servers that look one up by its id."""
    from ..smilies import BY_NAME, emoji_object
    s = BY_NAME.get(name)
    if s is None:
        raise HTTPException(404)
    return APResponse(serialize.with_context(emoji_object(s)))


# ---- JSON views used by content negotiation in the web routes ------------------------------


def user_json(db: Session, name: str) -> Response:
    user = db.scalar(select(User).where(User.local.is_(True), User.username == name))
    if user is None:
        raise HTTPException(404)
    if user.deleted_at is not None:
        return APResponse(serialize.tombstone(user.ap_id, "Person"), status_code=410)
    return APResponse(serialize.user_actor(user))


def subforum_json(db: Session, name: str) -> Response:
    sf = db.scalar(select(Subforum).where(Subforum.local.is_(True), Subforum.name == name))
    if sf is None or not federates(sf):
        raise HTTPException(404)
    if sf.deleted:
        return APResponse(serialize.tombstone(sf.ap_id, "Group"), status_code=410)
    return APResponse(serialize.subforum_actor(sf))


def thread_json(thread: Thread) -> Response:
    if not thread.local or not federates(thread.subforum):
        raise HTTPException(404)
    if thread.deleted or thread.subforum.deleted:
        return APResponse(serialize.tombstone(thread.ap_id, "Page"), status_code=410)
    return APResponse(serialize.with_context(serialize.thread_object(thread)))


def post_json(post: Post) -> Response:
    if not post.local or not federates(post.thread.subforum):
        raise HTTPException(404)
    if post.deleted or post.thread.subforum.deleted:
        return APResponse(serialize.tombstone(post.ap_id, "Note"), status_code=410)
    return APResponse(serialize.with_context(serialize.post_object(post)))


def _local_subforum_or_404(db: Session, name: str) -> Subforum:
    sf = db.scalar(select(Subforum).where(Subforum.local.is_(True), Subforum.name == name))
    if sf is None or not federates(sf):
        raise HTTPException(404)
    if sf.deleted:
        raise HTTPException(410)
    return sf


@router.get("/f/{name}/outbox")
def subforum_outbox(name: str):
    with SessionLocal() as db:
        return APResponse(serialize.subforum_outbox(db, _local_subforum_or_404(db, name)))


@router.get("/f/{name}/followers")
def subforum_followers(name: str):
    with SessionLocal() as db:
        return APResponse(serialize.followers_collection(db, _local_subforum_or_404(db, name)))


@router.get("/f/{name}/moderators")
def subforum_moderators(name: str):
    with SessionLocal() as db:
        return APResponse(serialize.moderators_collection(db, _local_subforum_or_404(db, name)))


@router.get("/f/{name}/featured")
def subforum_featured(name: str):
    with SessionLocal() as db:
        return APResponse(serialize.featured_collection(db, _local_subforum_or_404(db, name)))


@router.get("/t/{thread_id}/replies")
def thread_replies(thread_id: int):
    with SessionLocal() as db:
        thread = db.get(Thread, thread_id)
        if thread is None or not thread.local or thread.deleted or not federates(thread.subforum):
            raise HTTPException(404)
        return APResponse(serialize.replies_collection(db, thread))


@router.get("/u/{name}/outbox")
def user_outbox(name: str):
    with SessionLocal() as db:
        user = db.scalar(select(User).where(User.local.is_(True), User.username == name))
        if user is None:
            raise HTTPException(404)
        if user.deleted_at is not None:
            raise HTTPException(410)
        return APResponse(serialize.ordered_collection(f"{user.ap_id}/outbox", []))


# ---- inboxes ---------------------------------------------------------------------------------


def _process(method: str, path: str, headers, body: bytes, activity: dict) -> int:
    actor_id = id_of(activity.get("actor"))
    if not actor_id:
        return 400
    with SessionLocal() as db:
        if is_domain_blocked(db, hostname_of(actor_id)):
            return 403
        # Account deletions from servers we never talked to: nothing to do, and the
        # actor can no longer be fetched to verify the signature.
        if activity.get("type") == "Delete" and id_of(activity.get("object")) == actor_id \
                and find_actor(db, actor_id) is None:
            return 202

        signer = {}

        def get_key(key_id: str, refresh: bool) -> str | None:
            try:
                actor = actor_for_key(db, key_id, refresh)
            except FetchError as e:
                log.info("cannot fetch key %s: %s", key_id, e)
                return None
            signer["actor"] = actor
            return actor.public_key_pem

        try:
            verify_request(method, path, headers, body, get_key)
        except SignatureError as e:
            log.info("rejected %s from %s: %s", activity.get("type"), actor_id, e)
            return 401
        actor = signer["actor"]
        if actor.local:
            return 400
        db.commit()  # persist fetched actor
        try:
            handle(db, activity, actor)
        except InboxError as e:
            db.rollback()
            log.info("refused %s %s from %s: %s", activity.get("type"), activity.get("id"), actor_id, e)
            return e.status
        except FetchError as e:
            db.rollback()
            log.info("fetch failure while handling %s: %s", activity.get("id"), e)
            return 202
        return 202


async def _inbox(request: Request) -> Response:
    body = await request.body()
    if len(body) > MAX_INBOX_BODY:
        return Response(status_code=413)
    try:
        activity = json.loads(body)
    except ValueError:
        return Response("invalid JSON", status_code=400)
    if not isinstance(activity, dict):
        return Response("expected a JSON object", status_code=400)
    path = request.url.path + (f"?{request.url.query}" if request.url.query else "")
    status = await run_in_threadpool(_process, request.method, path, request.headers, body, activity)
    return Response(status_code=status)


router.add_api_route("/inbox", _inbox, methods=["POST"])
router.add_api_route("/actor/inbox", _inbox, methods=["POST"])
router.add_api_route("/u/{name}/inbox", _inbox, methods=["POST"])
router.add_api_route("/f/{name}/inbox", _inbox, methods=["POST"])
