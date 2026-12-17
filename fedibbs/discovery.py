"""The network directory behind /discover: which other servers exist and which forums they host.

Servers come from what already federates here (the domains of remote users and subforums) and
from admins adding them by hand. Each is crawled about once a day: NodeInfo says what software
it runs, then that software's own listing gives its most popular forums:

  fedibbs         /api/directory (this module's counterpart in ap/routes.py)
  Lemmy           /api/v3/community/list
  PieFed          /api/alpha/community/list (Lemmy-shaped)
  Mbin            /api/magazines

A server's listing may only name forums on that server. Blocked domains are never crawled or shown.

fedibbs servers also pass on the servers they list (`peers` in /api/directory). A server learned that
way waits for an admin's approval before it's crawled, listed or passed on again, unless the admin
turned `peer_approval` off, or it federates with us directly.
"""

from __future__ import annotations

import logging
import re
import threading
from datetime import timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from .i18n import _
from .ap.fetch import FetchError, _published, domain_policy, fetch_api_json, host_of, is_domain_blocked
from .config import settings
from .content import html_to_text, render_markdown
from .db import SessionLocal
from .models import DirectoryCommunity, KnownInstance, Subforum, User, utcnow

log = logging.getLogger("fedibbs.discovery")

RECRAWL = timedelta(days=1)
FIRST_RETRY = timedelta(hours=1)   # after a failure: 1 hour, then 4, 16, 64… up to MAX_BACKOFF
MAX_BACKOFF = timedelta(days=16)
PER_INSTANCE = 50          # forums kept per server
MAX_DESCRIPTION = 500      # characters of plain text
BATCH = 10                 # servers crawled per round
MAX_NEW_PEERS = 100       # new servers taken from one server's list per crawl
MAX_SHARED_PEERS = 500
_DOMAIN_RE = re.compile(r"^(?=.{4,253}$)([a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z][a-z0-9-]*[a-z0-9]$")
LEMMY_LIKE = {"lemmy": "/api/v3/community/list", "piefed": "/api/alpha/community/list"}


def _plain(text: str | None, markdown: bool = False) -> str | None:
    """Plain text of a description, keeping its line breaks (lists show only the first line)."""
    if not isinstance(text, str) or not text.strip():
        return None
    lines = (" ".join(l.split()) for l in html_to_text(render_markdown(text) if markdown else text).splitlines())
    text = "\n".join(l for l in lines if l)
    return text if len(text) <= MAX_DESCRIPTION else text[: MAX_DESCRIPTION - 1] + "…"


def _int(value) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


def _clean_domain(domain: str) -> str:
    domain = domain.strip().lower()
    for prefix in ("https://", "http://"):
        if domain.startswith(prefix):
            domain = domain[len(prefix):]
    domain = domain.split("/", 1)[0].lstrip("!@")
    if "@" in domain:
        domain = domain.rsplit("@", 1)[1]
    return domain


def _get(db: Session, domain: str, path: str, params: dict | None = None):
    """GET JSON from https://domain/path (also plain http when private addresses are allowed, for tests)."""
    schemes = ["https", "http"] if settings.allow_private else ["https"]
    error: FetchError | None = None
    for scheme in schemes:
        try:
            return fetch_api_json(db, f"{scheme}://{domain}{path}", params)
        except FetchError as e:
            error = e
    raise error  # type: ignore[misc]


# ---- which servers we know ----------------------------------------------------------------------


def seed(db: Session) -> int:
    """Add every domain that federates here (remote users and subforums) we don't have yet."""
    known = set(db.scalars(select(KnownInstance.domain)))
    found = set(db.scalars(select(Subforum.domain).where(Subforum.local.is_(False)).distinct()))
    found |= set(db.scalars(select(User.domain).where(User.local.is_(False)).distinct()))
    # A server waiting for approval that now federates with us directly needs no approval.
    for inst in db.scalars(select(KnownInstance).where(KnownInstance.pending.is_(True),
                                                       KnownInstance.domain.in_(found))):
        inst.pending, inst.source, inst.next_crawl_at = False, "seen", utcnow()
    added = 0
    for domain in sorted(found - known):
        domain = domain.lower()
        if not domain or domain == settings.domain.lower() or is_domain_blocked(db, domain):
            continue
        db.add(KnownInstance(domain=domain, source="seen", next_crawl_at=utcnow()))
        known.add(domain)
        added += 1
    db.commit()
    return added


def add_instance(db: Session, domain: str) -> KnownInstance:
    """An admin adds a server by hand. Raises ValueError for a blocked, local or malformed domain."""
    domain = _clean_domain(domain)
    if not domain or "." not in domain or " " in domain:
        raise ValueError(_("Enter a server's domain, like forum.example."))
    if domain == settings.domain.lower():
        raise ValueError(_("That's this server."))
    if domain_policy(db, domain) == "block":
        raise ValueError(_("%(domain)s is blocked.", domain=domain))
    inst = db.scalar(select(KnownInstance).where(KnownInstance.domain == domain))
    if inst is None:
        inst = KnownInstance(domain=domain, source="admin")
        db.add(inst)
    inst.source, inst.hidden, inst.pending, inst.next_crawl_at = "admin", False, False, utcnow()
    db.commit()
    return inst


def approve(db: Session, inst: KnownInstance) -> None:
    inst.pending, inst.hidden, inst.next_crawl_at = False, False, utcnow()
    db.commit()


def dismiss(db: Session, inst: KnownInstance) -> None:
    """Turn down a shared server: it stays known (hidden), so other lists don't bring it back."""
    inst.pending, inst.hidden, inst.next_crawl_at = False, True, None
    db.commit()


def _peer_domain(value) -> str | None:
    domain = value.get("domain") if isinstance(value, dict) else value
    if not isinstance(domain, str):
        return None
    domain = domain.strip().lower()
    if settings.allow_private and re.fullmatch(r"[a-z0-9.-]+(:\d{1,5})?", domain):
        return domain   # tests run servers on ports
    return domain if _DOMAIN_RE.match(domain) else None


def store_peers(db: Session, inst: KnownInstance, peers) -> int:
    """Remember the servers another fedibbs server lists. Returns how many were new."""
    if not isinstance(peers, list):
        return 0
    known = set(db.scalars(select(KnownInstance.domain)))
    pending = settings.peer_approval
    added = 0
    for value in peers[:MAX_SHARED_PEERS]:
        domain = _peer_domain(value)
        if domain is None or domain in known or domain == settings.domain.lower() \
                or domain_policy(db, domain) == "block":
            continue
        db.add(KnownInstance(domain=domain, source="peer", learned_from=inst.domain, pending=pending,
                             next_crawl_at=None if pending else utcnow()))
        known.add(domain)
        added += 1
        if added >= MAX_NEW_PEERS:
            break
    return added


def shared_peers(db: Session) -> list[dict]:
    """The servers this one passes on: ones it lists itself (crawled, approved, not hidden or blocked)."""
    out = []
    for inst in db.scalars(select(KnownInstance).where(
            KnownInstance.status == "ok", KnownInstance.hidden.is_(False), KnownInstance.pending.is_(False))
            .order_by(KnownInstance.domain)):
        if domain_policy(db, inst.domain) is None:
            out.append({"domain": inst.domain, "software": inst.software})
        if len(out) >= MAX_SHARED_PEERS:
            break
    return out


# ---- crawling one server ------------------------------------------------------------------------


def _nodeinfo(db: Session, inst: KnownInstance) -> dict:
    index = _get(db, inst.domain, "/.well-known/nodeinfo")
    links = index.get("links") if isinstance(index, dict) else None
    hrefs = [l.get("href") for l in links or [] if isinstance(l, dict) and "nodeinfo" in str(l.get("rel", ""))
             and isinstance(l.get("href"), str)]
    hrefs.sort(key=lambda h: h.rsplit("/", 1)[-1], reverse=True)   # newest schema first (2.1 before 2.0)
    for href in hrefs:
        if host_of(href).split(":")[0] != inst.domain.split(":")[0]:
            continue   # the document has to come from the server itself
        data = fetch_api_json(db, href)
        if isinstance(data, dict):
            return data
    raise FetchError("no NodeInfo")


def learn_software(db: Session, domain: str) -> None:
    """Find out in the background what software a server that's begun following something here runs,
    if it isn't known: it decides what's sent to it (see outbound.GROUP_AWARE)."""
    if not settings.run_delivery or db.scalar(select(KnownInstance.software).where(KnownInstance.domain == domain)):
        return

    def run():
        with SessionLocal() as db:
            try:
                info = _nodeinfo(db, KnownInstance(domain=domain))
                inst = db.scalar(select(KnownInstance).where(KnownInstance.domain == domain))
                if inst is None:
                    inst = KnownInstance(domain=domain, source="seen", next_crawl_at=utcnow())
                    db.add(inst)
                _apply_nodeinfo(inst, info)
                db.commit()
            except Exception as e:
                log.info("could not learn what %s runs: %s", domain, e)

    threading.Thread(target=run, daemon=True, name="fedibbs-nodeinfo").start()


def _apply_nodeinfo(inst: KnownInstance, info: dict) -> None:
    software = info.get("software") if isinstance(info.get("software"), dict) else {}
    meta = info.get("metadata") if isinstance(info.get("metadata"), dict) else {}
    usage = info.get("usage") if isinstance(info.get("usage"), dict) else {}
    users = usage.get("users") if isinstance(usage.get("users"), dict) else {}
    inst.software = str(software.get("name") or "").lower()[:64] or None
    inst.version = str(software.get("version") or "")[:64] or None
    name = meta.get("nodeName")
    inst.name = name.strip()[:255] if isinstance(name, str) and name.strip() else None
    inst.description = _plain(meta.get("nodeDescription")) if isinstance(meta.get("nodeDescription"), str) else None
    signups = info.get("openRegistrations")
    inst.open_signups = signups if isinstance(signups, bool) else None
    inst.users = _int(users.get("total"))


def _fedibbs_listing(db: Session, inst: KnownInstance) -> list[dict]:
    data = _get(db, inst.domain, "/api/directory")
    if isinstance(data, dict):
        store_peers(db, inst, data.get("peers"))
    out = []
    for item in (data.get("subforums") if isinstance(data, dict) else None) or []:
        if not isinstance(item, dict):
            continue
        out.append({"ap_id": item.get("id"), "name": item.get("name"), "title": item.get("title"),
                    "description": _plain(item.get("summary")), "subscribers": _int(item.get("subscribers")),
                    "posts": _int(item.get("threads")), "last_activity_at": _published(item.get("lastActivity")),
                    "nsfw": item.get("sensitive") is True})
    return out


def _lemmy_listing(db: Session, inst: KnownInstance) -> list[dict]:
    data = _get(db, inst.domain, LEMMY_LIKE[inst.software],
                {"type_": "Local", "sort": "TopMonth", "limit": PER_INSTANCE, "show_nsfw": "true"})
    out = []
    for row in (data.get("communities") if isinstance(data, dict) else None) or []:
        c = row.get("community") if isinstance(row, dict) else None
        counts = row.get("counts") if isinstance(row.get("counts"), dict) else {}
        if not isinstance(c, dict):
            continue
        out.append({"ap_id": c.get("actor_id") or c.get("ap_id"), "name": c.get("name"), "title": c.get("title"),
                    "description": _plain(c.get("description"), markdown=True),
                    "subscribers": _int(counts.get("subscribers")), "posts": _int(counts.get("posts")),
                    "last_activity_at": None, "nsfw": c.get("nsfw") is True})
    return out


def _mbin_listing(db: Session, inst: KnownInstance) -> list[dict]:
    data = _get(db, inst.domain, "/api/magazines", {"perPage": PER_INSTANCE, "sort": "active", "federation": "local"})
    out = []
    for m in (data.get("items") if isinstance(data, dict) else None) or []:
        if not isinstance(m, dict):
            continue
        out.append({"ap_id": m.get("apProfileId"), "name": m.get("name"), "title": m.get("title"),
                    "description": _plain(m.get("description"), markdown=True),
                    "subscribers": _int(m.get("subscriptionsCount")), "posts": _int(m.get("entryCount")),
                    "last_activity_at": _published(m.get("lastActive")), "nsfw": m.get("isAdult") is True})
    return out


LISTINGS = {"fedibbs": _fedibbs_listing, "lemmy": _lemmy_listing, "piefed": _lemmy_listing, "mbin": _mbin_listing}


def _store_listing(db: Session, inst: KnownInstance, items: list[dict]) -> None:
    now = utcnow()
    host = inst.domain.split(":")[0]
    seen: set[str] = set()
    items = sorted((i for i in items if isinstance(i.get("ap_id"), str)),
                   key=lambda i: i.get("subscribers") or 0, reverse=True)
    for item in items:
        ap_id = item["ap_id"]
        if len(seen) >= PER_INSTANCE or ap_id in seen or not ap_id.startswith(("https://", "http://")) \
                or host_of(ap_id).split(":")[0] != host or len(ap_id) > 2048:
            continue   # a server may only list its own forums
        name = item.get("name") if isinstance(item.get("name"), str) else ""
        name = name.strip()[:64] or ap_id.rstrip("/").rsplit("/", 1)[-1][:64]
        title = item.get("title") if isinstance(item.get("title"), str) else ""
        row = db.scalar(select(DirectoryCommunity).where(DirectoryCommunity.ap_id == ap_id))
        if row is None:
            row = DirectoryCommunity(ap_id=ap_id, instance=inst, name=name)
            db.add(row)
        elif row.instance_id != inst.id:
            continue
        row.name, row.title = name, (" ".join(title.split()) or name)[:255]
        row.description, row.subscribers, row.posts = item.get("description"), item.get("subscribers"), item.get("posts")
        row.last_activity_at, row.nsfw, row.seen_at = item.get("last_activity_at"), bool(item.get("nsfw")), now
        seen.add(ap_id)
    # Forums the server no longer lists go, unless an admin hid or featured them.
    for row in list(inst.communities):
        if row.ap_id not in seen and not row.hidden and not row.featured:
            inst.communities.remove(row)   # delete-orphan deletes the row


def _failed(db: Session, inst: KnownInstance, now, error: Exception, step: str) -> None:
    db.rollback()   # undoes only this step: what earlier steps committed stays
    inst.failures += 1
    inst.status, inst.last_error, inst.crawled_at = "error", f"{step}: {error}"[:500], now
    inst.next_crawl_at = now + min(FIRST_RETRY * 4 ** (inst.failures - 1), MAX_BACKOFF)
    db.commit()
    log.info("crawling %s failed (%s): %s", inst.domain, step, error)


def crawl(db: Session, inst: KnownInstance) -> None:
    """Refresh one server's NodeInfo and forum listing. Errors are recorded on the row, and the
    server is tried again in an hour, then less and less often."""
    if is_domain_blocked(db, inst.domain):
        inst.status, inst.last_error, inst.next_crawl_at = "error", "blocked", None
        db.commit()
        return
    now = utcnow()
    inst.crawled_at = now
    try:   # what it is: kept even if its forum listing then fails
        _apply_nodeinfo(inst, _nodeinfo(db, inst))
        db.commit()
    except Exception as e:   # FetchError, or a server answering with something unexpected
        _failed(db, inst, now, e, "NodeInfo")
        return
    try:
        listing = LISTINGS.get(inst.software or "")
        if listing is not None:
            _store_listing(db, inst, listing(db, inst))
    except Exception as e:
        _failed(db, inst, now, e, "forum list")
        return
    inst.status, inst.last_error, inst.failures, inst.next_crawl_at = "ok", None, 0, now + RECRAWL
    db.commit()


_round = threading.Lock()   # one crawling round at a time (the worker's, or an admin's "crawl all")


def crawl_due(limit: int = BATCH) -> int:
    """Seed new servers, then crawl up to `limit` whose turn has come. Returns how many were crawled
    (0 if another round is already running)."""
    if not _round.acquire(blocking=False):
        return 0
    try:
        with SessionLocal() as db:
            seed(db)
            due = db.scalars(select(KnownInstance).where(
                KnownInstance.hidden.is_(False), KnownInstance.pending.is_(False),
                KnownInstance.next_crawl_at.is_not(None), KnownInstance.next_crawl_at <= utcnow())
                .order_by(KnownInstance.next_crawl_at).limit(limit)).all()
            for inst in due:
                crawl(db, inst)
            return len(due)
    finally:
        _round.release()


def crawl_all_now(db: Session) -> int:
    """An admin's "Crawl all now": look for new servers and recrawl every listed one, in the
    background, whatever their schedule. Returns how many will be crawled."""
    seed(db)
    servers = db.scalars(select(KnownInstance).where(KnownInstance.hidden.is_(False),
                                                     KnownInstance.pending.is_(False))).all()
    now = utcnow()
    for inst in servers:
        if domain_policy(db, inst.domain) != "block":
            inst.next_crawl_at = now
    db.commit()
    threading.Thread(target=crawl_due, kwargs={"limit": 100_000}, daemon=True, name="fedibbs-crawl-all").start()
    return len(servers)


def crawl_now(instance_id: int) -> None:
    """Crawl one server in the background (the admin's "Crawl now")."""
    def run():
        with SessionLocal() as db:
            inst = db.get(KnownInstance, instance_id)
            if inst is not None:
                crawl(db, inst)
    threading.Thread(target=run, daemon=True, name="fedibbs-crawl").start()


class DiscoveryWorker:
    """Crawls a few servers every `interval` seconds while `discovery` is on."""

    def __init__(self, interval: float = 600.0):
        self.interval = interval
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, name="fedibbs-discovery", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=5)

    def _run(self) -> None:
        delay = 30.0   # first round shortly after start-up
        while not self._stop.wait(delay):
            delay = self.interval
            if not settings.discovery:
                continue
            try:
                crawl_due()
            except Exception:
                log.exception("discovery round failed")


worker = DiscoveryWorker()


# ---- reading the directory ----------------------------------------------------------------------


def listed_instances(db: Session, include_hidden: bool = False) -> list[KnownInstance]:
    """Servers to show: crawled successfully or with forums we know, never blocked ones."""
    q = select(KnownInstance).where(KnownInstance.pending.is_(False)) \
        .order_by(KnownInstance.featured.desc(), KnownInstance.domain)
    if not include_hidden:
        q = q.where(KnownInstance.hidden.is_(False))
    out = []
    for inst in db.scalars(q):
        if domain_policy(db, inst.domain) == "block":
            continue
        if include_hidden or inst.status == "ok" or inst.communities:
            out.append(inst)
    return out


def visible_communities(inst: KnownInstance, show_nsfw: bool, include_hidden: bool = False,
                        q: str = "") -> list[DirectoryCommunity]:
    q = q.strip().lower()
    rows = [c for c in inst.communities
            if (include_hidden or not c.hidden) and (show_nsfw or not c.nsfw)
            and (not q or q in c.name.lower() or q in (c.title or "").lower() or q in (c.description or "").lower())]
    rows.sort(key=lambda c: (not c.featured, -(c.subscribers or 0), c.name))
    return rows
