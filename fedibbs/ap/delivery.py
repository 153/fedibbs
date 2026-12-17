"""Outgoing delivery queue: activities are stored in the DB and POSTed by a
background worker with exponential-backoff retries."""

from __future__ import annotations

import json
import logging
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from typing import Iterable

import httpx
from sqlalchemy import select
from sqlalchemy.orm import Session

from .. import urls
from ..db import SessionLocal
from ..models import Delivery, Subforum, User, utcnow
from . import AP_CONTENT_TYPE
from .fetch import FetchError, client, hostname_of, instance_keys, is_domain_blocked
from .signatures import sign_request

log = logging.getLogger("fedibbs.delivery")

MAX_ATTEMPTS = 10  # 30s * 2^9 ~ 4h before the last try; ~8.5h total
BASE_DELAY = timedelta(seconds=30)


# What Lemmy answers when a Group here announces something Lemmy's own user did: it has that already.
ALREADY_THERE = "cant accept local object from remote instance"


def enqueue(db: Session, activity: dict, signer: User | Subforum | None, inboxes: Iterable[str]) -> int:
    """Queue `activity` for every distinct remote inbox. Returns number queued."""
    payload = json.dumps(activity)
    if isinstance(signer, User):
        kind, sid = "user", signer.id
    elif isinstance(signer, Subforum):
        kind, sid = "subforum", signer.id
    else:
        kind, sid = "instance", None
    queued = 0
    for inbox in dict.fromkeys(i for i in inboxes if i):
        if urls.is_local(inbox) or is_domain_blocked(db, hostname_of(inbox)):
            continue
        db.add(Delivery(inbox=inbox, payload=payload, signer_kind=kind, signer_id=sid))
        queued += 1
    return queued


def _signing_key(db: Session, d: Delivery) -> tuple[str, str]:
    if d.signer_kind == "user":
        u = db.get(User, d.signer_id)
        if u and u.private_key_pem:
            return f"{u.ap_id}#main-key", u.private_key_pem
    elif d.signer_kind == "subforum":
        s = db.get(Subforum, d.signer_id)
        if s and s.private_key_pem:
            return f"{s.ap_id}#main-key", s.private_key_pem
    private_pem, _ = instance_keys(db)
    sender = json.loads(d.payload).get("actor")
    return f"{sender if sender == urls.report_actor() else urls.instance_actor()}#main-key", private_pem


def _send(delivery_id: int) -> None:
    db = SessionLocal()
    try:
        d = db.get(Delivery, delivery_id)
        if d is None or d.status != "pending":
            return
        if is_domain_blocked(db, hostname_of(d.inbox)):
            d.status, d.last_error = "failed", "domain blocked"
            db.commit()
            return
        key_id, pem = _signing_key(db, d)
        body = d.payload.encode()
        headers = sign_request(
            "POST", d.inbox, key_id, pem, body=body,
            extra_headers={"Content-Type": AP_CONTENT_TYPE, "Accept": AP_CONTENT_TYPE},
        )
        error = None
        permanent = False
        try:
            resp = client().post(d.inbox, content=body, headers=headers)
            if resp.status_code < 300 or (resp.status_code == 400 and ALREADY_THERE in resp.text):
                d.status = "done"
            else:
                error = f"HTTP {resp.status_code}: {resp.text[:200]}"
                # 4xx other than timeout/rate-limit won't get better by retrying.
                permanent = 400 <= resp.status_code < 500 and resp.status_code not in (401, 408, 429)
        except (httpx.HTTPError, FetchError) as e:
            error = str(e)
            permanent = isinstance(e, FetchError)
        d.attempts += 1
        if error:
            d.last_error = error
            if permanent or d.attempts >= MAX_ATTEMPTS:
                d.status = "failed"
                log.warning("delivery %s to %s failed permanently: %s", d.id, d.inbox, error)
            else:
                d.next_attempt_at = utcnow() + BASE_DELAY * (2 ** (d.attempts - 1))
                log.info("delivery %s to %s failed (attempt %s): %s", d.id, d.inbox, d.attempts, error)
        db.commit()
    except Exception:
        log.exception("delivery %s crashed", delivery_id)
        db.rollback()
    finally:
        db.close()


_pool = ThreadPoolExecutor(max_workers=8, thread_name_prefix="fedibbs-deliver")


def process_due(limit: int = 100) -> int:
    """Send every due delivery once. Returns how many were attempted."""
    with SessionLocal() as db:
        ids = db.scalars(
            select(Delivery.id)
            .where(Delivery.status == "pending", Delivery.next_attempt_at <= utcnow())
            .order_by(Delivery.id).limit(limit)
        ).all()
    list(_pool.map(_send, ids))
    return len(ids)


class DeliveryWorker:
    def __init__(self, interval: float = 1.0):
        self.interval = interval
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, name="fedibbs-delivery", daemon=True)
        self._thread.start()

    def wake(self) -> None:
        self._wake.set()

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()
        if self._thread:
            self._thread.join(timeout=5)

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                process_due()
            except Exception:
                log.exception("delivery loop error")
            self._wake.wait(self.interval)
            self._wake.clear()


worker = DeliveryWorker()
