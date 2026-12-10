"""Admins deleting subforums: soft (restorable) by default, or permanently."""

import itertools
import json

import pytest
from sqlalchemy import select, text

from conftest import csrf_of, register

_n = itertools.count()
R = "https://remote.example"


def _uniq(prefix):
    return f"{prefix}{next(_n)}"


@pytest.fixture
def forum(make_client):
    """An admin, a non-admin creator (and so moderator) of a subforum with a thread and a reply,
    and a remote follower."""
    from fedibbs.db import SessionLocal
    from fedibbs.models import Subforum, Subscription, User, utcnow

    admin = make_client()
    admin_name = _uniq("deladmin")
    atok = register(admin, admin_name)
    owner = make_client()
    tok = register(owner, _uniq("delowner"))
    name = _uniq("doomed")
    owner.post("/new-subforum", data={"name": name, "title": "Doomed", "csrf": tok})
    title = f"Zebrafish care {name}"
    loc = owner.post(f"/f/{name}/new", data={"title": title, "body": "x", "csrf": tok}).headers["location"]
    tid = int(loc.split("/t/")[1].split("#")[0].split("?")[0])
    owner.post(f"/t/{tid}/reply", data={"body": "a reply about zebrafish", "csrf": tok})
    with SessionLocal() as db:
        db.scalar(select(User).where(User.username == admin_name)).is_admin = True
        follower = User(username=_uniq("fan"), domain="remote.example", local=False,
                        ap_id=f"{R}/u/{_uniq('fan')}", inbox=f"{R}/inbox", fetched_at=utcnow())
        db.add(follower)
        db.flush()
        sf = db.scalar(select(Subforum).where(Subforum.name == name, Subforum.local.is_(True)))
        db.add(Subscription(subforum_id=sf.id, user_id=follower.id, accepted=True))
        db.commit()
        sf_id = sf.id

    class F:
        pass
    f = F()
    f.admin, f.atok, f.owner, f.tok, f.name, f.tid, f.sf_id = admin, atok, owner, tok, name, tid, sf_id
    f.title = title
    return f


def _sent(db, kind):
    from fedibbs.models import Delivery
    out = []
    for d in db.scalars(select(Delivery).where(Delivery.inbox == f"{R}/inbox")):
        act = json.loads(d.payload)
        inner = act.get("object") if act.get("type") == "Announce" else act
        if isinstance(inner, dict) and inner.get("type") == kind:
            out.append(inner)
    return out


def test_only_admins_can_delete(forum):
    from fedibbs.db import SessionLocal
    from fedibbs.models import Subforum
    assert "Delete this subforum" not in forum.owner.get(f"/f/{forum.name}/mod").text
    forum.owner.post(f"/f/{forum.name}/delete", data={"csrf": forum.tok})
    with SessionLocal() as db:
        assert db.get(Subforum, forum.sf_id).deleted is False
    assert "Delete this subforum" in forum.admin.get(f"/f/{forum.name}/mod").text


def test_soft_delete_hides_everything_and_restore_brings_it_back(forum, make_client):
    from fedibbs.db import SessionLocal
    from fedibbs.models import ModLogEntry, Subforum

    r = forum.admin.post(f"/f/{forum.name}/delete", data={"reason": "spam magnet", "csrf": forum.atok})
    assert r.headers["location"] == f"/f/{forum.name}"
    anon = make_client()
    tid, name = forum.tid, forum.name
    assert f'href="/f/{name}"' not in anon.get("/").text
    assert forum.title not in anon.get("/").text
    for path in (f"/f/{name}", f"/t/{tid}", f"/f/{name}/feed.atom", f"/t/{tid}/feed.atom"):
        assert anon.get(path).status_code == 410, path
        assert forum.owner.get(path).status_code == 410, path   # its own moderator too
    assert forum.title not in anon.get("/search", params={"q": "zebrafish"}).text
    assert name not in [s["name"] for s in anon.get("/api/directory").json()["subforums"]]
    group = anon.get(f"/f/{name}", headers={"Accept": "application/activity+json"})
    assert group.status_code == 410 and group.json()["type"] == "Tombstone"
    assert anon.get(f"/t/{tid}", headers={"Accept": "application/activity+json"}).status_code == 410

    # Admins still see it, with a way back.
    page = forum.admin.get(f"/f/{name}").text
    assert "This subforum was deleted." in page and "Restore it" in page and forum.title in page
    assert name in forum.admin.get("/admin").text

    # Closed to posting, here and from other servers.
    r = forum.owner.post(f"/f/{name}/new", data={"title": "Still here?", "body": "x", "csrf": forum.tok})
    assert r.status_code == 410
    with SessionLocal() as db:
        sf = db.get(Subforum, forum.sf_id)
        assert sf.deleted and not sf.purged
        deletes = _sent(db, "Delete")
        assert deletes and deletes[-1]["object"] == sf.ap_id and deletes[-1]["summary"] == "spam magnet"
        assert db.scalar(select(ModLogEntry).where(ModLogEntry.action == "delete_subforum",
                                                   ModLogEntry.target == sf.ap_id)) is not None

    # The name stays taken.
    r = forum.owner.post("/new-subforum", data={"name": name, "title": "Again", "csrf": forum.tok})
    assert r.status_code == 400

    forum.admin.post(f"/f/{name}/restore", data={"csrf": forum.atok})
    assert forum.title in anon.get(f"/f/{name}").text
    assert anon.get(f"/t/{tid}").status_code == 200
    with SessionLocal() as db:
        undo = _sent(db, "Undo")
        assert undo and undo[-1]["object"]["type"] == "Delete"
        assert undo[-1]["object"]["object"] == db.get(Subforum, forum.sf_id).ap_id


def test_incoming_posts_and_follows_are_refused(forum):
    from fedibbs.ap import inbox
    from fedibbs.ap.inbox import InboxError
    from fedibbs.db import SessionLocal
    from fedibbs.models import Subforum, User

    forum.admin.post(f"/f/{forum.name}/delete", data={"csrf": forum.atok})
    with SessionLocal() as db:
        sf = db.get(Subforum, forum.sf_id)
        fan = db.scalar(select(User).where(User.domain == "remote.example").order_by(User.id.desc()))
        page = {"type": "Page", "id": f"{R}/post/{_uniq('p')}", "attributedTo": fan.ap_id, "audience": sf.ap_id,
                "to": [sf.ap_id, "https://www.w3.org/ns/activitystreams#Public"], "name": "Hello?", "content": "<p>x</p>"}
        with pytest.raises(InboxError):
            inbox.handle(db, {"type": "Create", "id": f"{R}/act/{_uniq('a')}", "actor": fan.ap_id,
                              "to": [sf.ap_id, "https://www.w3.org/ns/activitystreams#Public"], "object": page}, fan)
        db.rollback()
        inbox.handle(db, {"type": "Follow", "id": f"{R}/follow/{_uniq('f')}", "actor": fan.ap_id,
                          "object": sf.ap_id}, fan)
        db.commit()
        assert _sent(db, "Reject")


def test_permanent_delete(forum, make_client):
    from fedibbs.db import SessionLocal
    from fedibbs.models import Post, Subforum, SubforumModerator, Subscription, Thread

    # A wrong name does nothing at all.
    forum.admin.post(f"/f/{forum.name}/delete", data={"permanent": "true", "confirm": "nope", "csrf": forum.atok})
    with SessionLocal() as db:
        assert db.get(Subforum, forum.sf_id).deleted is False
    page = forum.admin.get(f"/f/{forum.name}/mod").text
    assert "type its name" in page

    r = forum.admin.post(f"/f/{forum.name}/delete", data={"permanent": "true", "confirm": forum.name,
                                                          "csrf": forum.atok})
    assert r.headers["location"] == "/admin"
    with SessionLocal() as db:
        sf = db.get(Subforum, forum.sf_id)
        assert sf.deleted and sf.purged
        assert db.scalar(select(Thread).where(Thread.subforum_id == sf.id)) is None
        assert db.get(Thread, forum.tid) is None
        assert db.scalar(select(Post).where(Post.thread_id == forum.tid)) is None
        for model in (Subscription, SubforumModerator):
            assert db.scalar(select(model).where(model.subforum_id == sf.id)) is None
        left = db.execute(text("SELECT count(*) FROM search_index WHERE thread_id = :t"), {"t": forum.tid}).scalar()
        assert left == 0
        assert _sent(db, "Delete")          # its followers were told before they were dropped
    assert "Permanent" in forum.admin.get("/admin").text
    forum.admin.post(f"/f/{forum.name}/restore", data={"csrf": forum.atok})
    with SessionLocal() as db:
        assert db.get(Subforum, forum.sf_id).deleted is True
    assert make_client().get(f"/f/{forum.name}").status_code == 410
    r = forum.owner.post("/new-subforum", data={"name": forum.name, "title": "Again", "csrf": forum.tok})
    assert r.status_code == 400


def test_a_soft_deleted_subforum_can_then_be_deleted_permanently(forum):
    from fedibbs.db import SessionLocal
    from fedibbs.models import Subforum, Thread
    forum.admin.post(f"/f/{forum.name}/delete", data={"csrf": forum.atok})
    page = forum.admin.get(f"/f/{forum.name}").text
    assert "Delete permanently" in page
    forum.admin.post(f"/f/{forum.name}/delete", data={"permanent": "true", "confirm": f"!{forum.name}",
                                                      "csrf": forum.atok})
    with SessionLocal() as db:
        assert db.get(Subforum, forum.sf_id).purged and db.get(Thread, forum.tid) is None
    assert "deleted permanently" in forum.admin.get(f"/f/{forum.name}").text
