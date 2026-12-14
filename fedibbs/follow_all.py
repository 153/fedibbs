"""An admin's "Follow all": follow every forum the directory lists for one server, in the background.

Each forum is fetched (if this server doesn't have it yet) and followed from the admin's own
account, one at a time with a short pause, so a big server isn't flooded. Progress is kept in
memory per server, for the Discover page to show; a restart forgets it (forums already followed
stay followed).
"""

from __future__ import annotations

import logging
import threading
import time

from sqlalchemy import select

log = logging.getLogger(__name__)

MAX_FORUMS = 200        # the most active ones, if a server has more
PAUSE = 0.5             # seconds between forums

_jobs: dict[str, dict] = {}
_lock = threading.Lock()


def status(domain: str) -> dict | None:
    with _lock:
        job = _jobs.get(domain)
        return dict(job) if job else None


def start(admin_id: int, domain: str, community_ids: list[int]) -> bool:
    """Start following these directory entries; False if a run for `domain` is still going."""
    with _lock:
        job = _jobs.get(domain)
        if job and job["running"]:
            return False
        _jobs[domain] = {"running": True, "total": len(community_ids), "followed": 0, "already": 0,
                         "failed": 0, "started": time.time()}
    _spawn(lambda: _run(admin_id, domain, community_ids))
    return True


def _spawn(fn) -> None:
    threading.Thread(target=fn, daemon=True, name="fedibbs-follow-all").start()


def _bump(domain: str, key: str) -> None:
    with _lock:
        _jobs[domain][key] += 1


def _run(admin_id: int, domain: str, community_ids: list[int]) -> None:
    from . import services
    from .ap.fetch import FetchError, get_subforum
    from .db import SessionLocal
    from .models import DirectoryCommunity, Subforum, Subscription, User
    try:
        for i, cid in enumerate(community_ids):
            with SessionLocal() as db:
                admin = db.get(User, admin_id)
                c = db.get(DirectoryCommunity, cid)
                if admin is None or not admin.is_admin:
                    break
                if c is None:
                    _bump(domain, "failed")
                    continue
                try:
                    sf = db.scalar(select(Subforum).where(Subforum.ap_id == c.ap_id)) or get_subforum(db, c.ap_id)
                    db.commit()
                    if db.scalar(select(Subscription.id).where(Subscription.subforum_id == sf.id,
                                                               Subscription.user_id == admin.id)):
                        _bump(domain, "already")
                        continue
                    services.subscribe(db, admin, sf)
                    _bump(domain, "followed")
                except (FetchError, services.ServiceError) as e:
                    db.rollback()
                    log.info("follow all on %s: %s: %s", domain, c.ap_id, e)
                    _bump(domain, "failed")
            if PAUSE and i + 1 < len(community_ids):
                time.sleep(PAUSE)
    except Exception:
        log.exception("follow all on %s failed", domain)
    finally:
        with _lock:
            _jobs[domain]["running"] = False
