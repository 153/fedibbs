"""Fetching remote ActivityPub objects and caching remote actors."""

from __future__ import annotations

import ipaddress
import json
import logging
import socket
from datetime import datetime, timedelta, timezone
from urllib.parse import urlsplit

import httpx
from sqlalchemy import select
from sqlalchemy.orm import Session

from .. import urls
from ..config import settings
from ..content import sanitize_html
from ..models import InstanceBlock, KeyValue, Subforum, User, utcnow
from ..security import generate_keypair
from . import ACCEPT_HEADER, id_of
from .signatures import sign_request

log = logging.getLogger("fedibbs.fetch")

ACTOR_REFRESH = timedelta(days=1)
MAX_RESPONSE_BYTES = 2 * 1024 * 1024
USER_TYPES = {"Person", "Service", "Application", "Organization"}
GROUP_TYPES = {"Group"}


class FetchError(Exception):
    pass


# ---- safety ------------------------------------------------------------------


def host_of(url: str | None) -> str:
    return urlsplit(url or "").netloc.lower()


def hostname_of(url: str | None) -> str:
    return (urlsplit(url or "").hostname or "").lower()


def domain_policy(db: Session, domain: str) -> str | None:
    """"block" or "hold" if an admin limited `domain` (or a domain it's under), else None.
    A block wins over a hold."""
    domain = domain.lower().split(":")[0]
    if not domain:
        return None
    found = None
    for b, severity in db.execute(select(InstanceBlock.domain, InstanceBlock.severity)).all():
        b = b.lower()
        if domain == b or domain.endswith("." + b):
            if severity != "hold":
                return "block"
            found = "hold"
    return found


def is_domain_blocked(db: Session, domain: str) -> bool:
    return domain_policy(db, domain) == "block"


def check_url(url: str) -> None:
    """Refuse non-http(s) URLs and (unless allowed) private/loopback targets (SSRF)."""
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https"):
        raise FetchError(f"unsupported scheme: {url}")
    if settings.allow_private:
        return
    if parts.scheme != "https":
        raise FetchError(f"refusing non-https URL: {url}")
    host = parts.hostname or ""
    try:
        infos = socket.getaddrinfo(host, parts.port or 443, proto=socket.IPPROTO_TCP)
    except socket.gaierror as e:
        raise FetchError(f"cannot resolve {host}: {e}")
    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        if not ip.is_global:
            raise FetchError(f"refusing to connect to non-public address {ip} ({host})")


def _request_hook(request: httpx.Request) -> None:
    check_url(str(request.url))


_client: httpx.Client | None = None


def client() -> httpx.Client:
    global _client
    if _client is None:
        _client = httpx.Client(
            timeout=httpx.Timeout(10.0, connect=5.0),
            follow_redirects=True,
            max_redirects=3,
            headers={"User-Agent": f"fedibbs/0.1 (+{settings.base_url})"},
            event_hooks={"request": [_request_hook]},
        )
    return _client


# ---- instance actor (signs outgoing GETs) -----------------------------------


def instance_keys(db: Session) -> tuple[str, str]:
    priv = db.get(KeyValue, "instance_private_key")
    pub = db.get(KeyValue, "instance_public_key")
    if priv is None or pub is None:
        p, q = generate_keypair()
        db.merge(KeyValue(key="instance_private_key", value=p))
        db.merge(KeyValue(key="instance_public_key", value=q))
        db.commit()
        return p, q
    return priv.value, pub.value


# ---- fetching ------------------------------------------------------------------


def fetch_json(db: Session, url: str) -> dict:
    if is_domain_blocked(db, hostname_of(url)):
        raise FetchError(f"domain is blocked: {host_of(url)}")
    private_pem, _ = instance_keys(db)
    headers = sign_request(
        "GET", url, f"{urls.instance_actor()}#main-key", private_pem,
        extra_headers={"Accept": ACCEPT_HEADER},
    )
    try:
        resp = client().get(url, headers=headers)
    except httpx.HTTPError as e:
        raise FetchError(f"GET {url} failed: {e}")
    if resp.status_code in (404, 410):
        raise FetchError(f"GET {url}: gone ({resp.status_code})")
    if resp.status_code >= 400:
        raise FetchError(f"GET {url}: HTTP {resp.status_code}")
    if len(resp.content) > MAX_RESPONSE_BYTES:
        raise FetchError(f"GET {url}: response too large")
    try:
        data = resp.json()
    except (json.JSONDecodeError, ValueError):
        raise FetchError(f"GET {url}: not JSON")
    if not isinstance(data, dict):
        raise FetchError(f"GET {url}: not a JSON object")
    # An object must be served by the host that owns its id (anti-spoofing).
    if data.get("id") and host_of(data["id"]) != host_of(str(resp.url)):
        raise FetchError(f"GET {url}: id {data['id']} does not match origin")
    return data


def fetch_api_json(db: Session, url: str, params: dict | None = None):
    """GET a plain JSON API (not ActivityPub), e.g. Lemmy's. The result is only used to find
    ActivityPub ids, which are then fetched from their own servers."""
    if is_domain_blocked(db, hostname_of(url)):
        raise FetchError(f"domain is blocked: {host_of(url)}")
    try:
        resp = client().get(url, params=params, headers={"Accept": "application/json"})
    except httpx.HTTPError as e:
        raise FetchError(f"GET {url} failed: {e}")
    if resp.status_code >= 400:
        raise FetchError(f"GET {url}: HTTP {resp.status_code}")
    if len(resp.content) > MAX_RESPONSE_BYTES:
        raise FetchError(f"GET {url}: response too large")
    try:
        return resp.json()
    except (json.JSONDecodeError, ValueError):
        raise FetchError(f"GET {url}: not JSON")


def webfinger(db: Session, handle: str) -> str:
    """Resolve 'name@domain' to an actor URL."""
    handle = handle.lstrip("@!").strip()
    if "@" not in handle:
        raise FetchError("handle must look like name@domain")
    _, domain = handle.rsplit("@", 1)
    if is_domain_blocked(db, domain):
        raise FetchError(f"domain is blocked: {domain}")
    schemes = ["https", "http"] if settings.allow_private else ["https"]
    last_error: Exception | None = None
    for scheme in schemes:
        url = f"{scheme}://{domain}/.well-known/webfinger"
        try:
            resp = client().get(url, params={"resource": f"acct:{handle}"},
                                headers={"Accept": "application/jrd+json, application/json"})
        except (httpx.HTTPError, FetchError) as e:
            last_error = e
            continue
        if resp.status_code != 200:
            last_error = FetchError(f"webfinger {handle}: HTTP {resp.status_code}")
            continue
        try:
            data = resp.json()
        except ValueError:
            last_error = FetchError("webfinger: not JSON")
            continue
        for link in data.get("links", []):
            if link.get("rel") == "self" and "activity+json" in (link.get("type") or "") or (
                link.get("rel") == "self" and "ld+json" in (link.get("type") or "")
            ):
                return link["href"]
        last_error = FetchError(f"webfinger {handle}: no ActivityPub link")
    raise FetchError(str(last_error))


# ---- actors ----------------------------------------------------------------------


def _public_key_pem(data: dict) -> str | None:
    pk = data.get("publicKey")
    if isinstance(pk, list):
        pk = pk[0] if pk else None
    if isinstance(pk, dict):
        return pk.get("publicKeyPem")
    return None


def _shared_inbox(data: dict) -> str | None:
    endpoints = data.get("endpoints")
    if isinstance(endpoints, dict):
        return endpoints.get("sharedInbox")
    return None


def _str(value) -> str | None:
    if isinstance(value, str):
        return value
    if isinstance(value, dict):  # e.g. a Link object
        return value.get("href")
    return None


def _image_url(value) -> str | None:
    """URL of an actor's icon, which may be a string, Image/Link object, or a list of them."""
    if isinstance(value, list):
        value = value[0] if value else None
    if isinstance(value, dict):
        value = value.get("url") or value.get("href")
        if isinstance(value, list):
            value = value[0] if value else None
        if isinstance(value, dict):
            value = value.get("href")
    if isinstance(value, str) and value.startswith(("https://", "http://")) and len(value) <= 2048:
        return value
    return None


MAX_REMOTE_SIGNATURE = 5000  # characters of HTML; anything longer is dropped


def _signature(value) -> str | None:
    """A fedibbs `signature` (HTML) from a remote actor, sanitized like post content."""
    if not isinstance(value, str) or not value.strip() or len(value) > MAX_REMOTE_SIGNATURE:
        return None
    return sanitize_html(value) or None


def _published(value) -> datetime | None:
    """An actor's `published` time as naive UTC, if it's a sensible date."""
    if not isinstance(value, str):
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is not None:
        dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
    return dt if dt <= utcnow() else None


def upsert_actor(db: Session, data: dict) -> User | Subforum:
    ap_id = data.get("id")
    kind = data.get("type")
    if not isinstance(ap_id, str) or urls.is_local(ap_id):
        raise FetchError("invalid or local actor id")
    domain = host_of(ap_id)
    username = (data.get("preferredUsername") or ap_id.rstrip("/").rsplit("/", 1)[-1])[:64]

    if kind in GROUP_TYPES:
        sf = db.scalar(select(Subforum).where(Subforum.ap_id == ap_id))
        if sf is None:
            sf = Subforum(ap_id=ap_id, name=username, domain=domain, local=False)
            db.add(sf)
        sf.title = (data.get("name") or username)[:255]
        sf.description = sanitize_html(data.get("summary"))
        sf.inbox = data.get("inbox")
        sf.shared_inbox = _shared_inbox(data)
        sf.followers_url = _str(data.get("followers"))
        sf.outbox_url = _str(data.get("outbox"))
        sf.url = _str(data.get("url")) or ap_id
        sf.public_key_pem = _public_key_pem(data)
        sf.posting_restricted_to_mods = bool(data.get("postingRestrictedToMods"))
        sf.nsfw = data.get("sensitive") is True
        sf.logo_url = _image_url(data.get("icon"))
        sf.fetched_at = utcnow()
        db.flush()
        return sf

    if kind in USER_TYPES:
        user = db.scalar(select(User).where(User.ap_id == ap_id))
        if user is None:
            # Avoid (username, domain) collisions with a stale row for a different ap_id.
            clash = db.scalar(select(User).where(User.username == username, User.domain == domain))
            if clash is not None:
                clash.username = f"{clash.username}~{clash.id}"[:64]
                db.flush()
            user = User(ap_id=ap_id, username=username, domain=domain, local=False)
            db.add(user)
        user.display_name = (data.get("name") or None) and str(data["name"])[:255]
        user.bio = sanitize_html(data.get("summary"))
        user.avatar_url = _image_url(data.get("icon"))
        user.signature_html = _signature(data.get("signature"))
        user.published_at = _published(data.get("published"))
        user.inbox = data.get("inbox")
        user.shared_inbox = _shared_inbox(data)
        user.url = _str(data.get("url")) or ap_id
        user.public_key_pem = _public_key_pem(data)
        # Lemmy (and servers built like it) only take private messages as ChatMessage.
        user.chat_messages = bool(user.chat_messages) or "join-lemmy.org/context.json" in str(data.get("@context"))
        user.fetched_at = utcnow()
        db.flush()
        return user

    raise FetchError(f"unsupported actor type: {kind}")


def find_actor(db: Session, ap_id: str) -> User | Subforum | None:
    return db.scalar(select(User).where(User.ap_id == ap_id)) or db.scalar(
        select(Subforum).where(Subforum.ap_id == ap_id)
    )


def get_actor(db: Session, ap_id: str, refresh: bool = False) -> User | Subforum:
    actor = find_actor(db, ap_id)
    if actor is not None:
        if actor.local:
            return actor
        stale = actor.fetched_at is None or utcnow() - actor.fetched_at > ACTOR_REFRESH
        if not refresh and not stale:
            return actor
    try:
        data = fetch_json(db, ap_id)
    except FetchError:
        if actor is not None and not refresh:
            return actor  # serve the cached copy if the remote is down
        raise
    return upsert_actor(db, data)


def get_user(db: Session, ap_id: str) -> User:
    actor = get_actor(db, ap_id)
    if not isinstance(actor, User):
        raise FetchError(f"{ap_id} is not a user")
    return actor


def get_subforum(db: Session, ap_id: str) -> Subforum:
    actor = get_actor(db, ap_id)
    if not isinstance(actor, Subforum):
        raise FetchError(f"{ap_id} is not a group/subforum")
    return actor


def actor_for_key(db: Session, key_id: str, refresh: bool) -> User | Subforum:
    """Find the actor owning `key_id` (fetching it if needed)."""
    actor_url = key_id.split("#", 1)[0]
    actor = find_actor(db, actor_url)
    if actor is not None and not refresh:
        return actor
    try:
        return get_actor(db, actor_url, refresh=True)
    except FetchError:
        # Some servers serve keys as standalone documents with an `owner`.
        data = fetch_json(db, key_id)
        owner = id_of(data.get("owner"))
        if not owner:
            raise
        return get_actor(db, owner, refresh=True)


# ---- resolving user input ------------------------------------------------------


def resolve_handle_or_url(db: Session, query: str) -> User | Subforum:
    query = query.strip()
    if query.startswith(("http://", "https://")):
        return get_actor(db, query)
    return get_actor(db, webfinger(db, query))
