"""Deleting your own account, here and as other servers see it."""

import json
import re

from conftest import register
from test_polls import PUBLIC, _uid, remote  # noqa: F401  (remote is a fixture)

AP = {"Accept": "application/activity+json"}


def _delete(c, tok, name, password="password123", confirm=None, remove=False):
    data = {"password": password, "confirm": name if confirm is None else confirm, "csrf": tok}
    if remove:
        data["remove_content"] = "true"
    return c.post("/settings/delete", data=data)


def test_delete_account_keeping_posts(make_client, remote):
    from fedibbs.db import SessionLocal
    from fedibbs.models import Bookmark, Delivery, Draft, User
    n = remote.n
    name, friend = f"leaver{n}", f"stayer{n}"
    c, f = make_client(), make_client()
    tok, ftok = register(c, name), register(f, friend)
    c.post("/new-subforum", data={"name": f"leavef{n}", "title": "Leaving", "csrf": tok})
    r = c.post(f"/f/leavef{n}/new", data={"title": "My last thread", "body": "so long", "csrf": tok})
    tid = int(re.match(r"/t/(\d+)", r.headers["location"]).group(1))
    c.post(f"/t/{tid}/bookmark", data={"csrf": tok})
    c.post(f"/messages/{friend}", data={"body": "keep this one", "csrf": tok})
    c.post(f"/t/{tid}/reply", data={"body": "a draft I never sent", "action": "draft", "csrf": tok})
    assert "Delete your account" in c.get("/settings").text

    # Mistakes are refused.
    assert "not your password" in _delete(c, tok, name, password="wrong", ).headers.get("location", "") or \
        "not your password" in c.get("/settings").text
    _delete(c, tok, name, confirm="someone")
    assert "to confirm" in c.get("/settings").text
    with SessionLocal() as db:
        assert db.query(User).filter_by(username=name).one().deleted_at is None

    r = _delete(c, tok, name)
    assert r.status_code == 303 and r.headers["location"] == "/"
    assert "Goodbye" in c.get("/").text
    assert c.get("/settings").status_code in (302, 303, 307)          # logged out
    with SessionLocal() as db:
        u = db.query(User).filter_by(username=name).one()
        assert u.deleted_at and u.password_hash is None and u.is_suspended
        assert db.query(Bookmark).filter_by(user_id=u.id).count() == 0
        assert db.query(Draft).filter_by(user_id=u.id).count() == 0
        # Other servers are told, keeping the posts.
        sent = [json.loads(d.payload) for d in db.query(Delivery).filter_by(inbox=remote.masto.inbox)]
        deletes = [a for a in sent if a["type"] == "Delete" and a["object"] == u.ap_id]
        assert len(deletes) == 1 and deletes[0]["removeData"] is False

    # The thread and message stay; the profile and actor say it's gone.
    assert "My last thread" in f.get(f"/t/{tid}").text
    assert "keep this one" in f.get(f"/messages/{name}").text
    assert "Deleted account" in f.get(f"/u/{name}").text
    assert make_client().get(f"/u/{name}", headers=AP).status_code == 410
    assert make_client().get(f"/.well-known/webfinger?resource=acct:{name}@testserver").status_code == 410
    # Nobody can log back in or take the name.
    login = make_client()
    tok2 = re.search(r'name="csrf" value="([^"]+)"', login.get("/login").text).group(1)
    assert login.post("/login", data={"username": name, "password": "password123", "csrf": tok2}).status_code == 400
    reg = make_client()
    tok3 = re.search(r'name="csrf" value="([^"]+)"', reg.get("/register").text).group(1)
    assert reg.post("/register", data={"username": name, "password": "password123", "csrf": tok3}).status_code != 303


def test_delete_account_with_posts(make_client, remote):
    from fedibbs.db import SessionLocal
    from fedibbs.models import Delivery, Thread, User
    n = remote.n
    name, friend = f"vanish{n}", f"witness{n}"
    c, f = make_client(), make_client()
    tok, _ = register(c, name), register(f, friend)
    c.post("/new-subforum", data={"name": f"vanishf{n}", "title": "Vanishing", "csrf": tok})
    r = c.post(f"/f/vanishf{n}/new", data={"title": "Gone soon", "body": "poof", "csrf": tok})
    tid = int(re.match(r"/t/(\d+)", r.headers["location"]).group(1))
    c.post(f"/messages/{friend}", data={"body": "secret words", "csrf": tok})

    assert _delete(c, tok, name, remove=True).status_code == 303
    with SessionLocal() as db:
        assert db.get(Thread, tid).deleted
        u = db.query(User).filter_by(username=name).one()
        sent = [json.loads(d.payload) for d in db.query(Delivery).filter_by(inbox=remote.other.inbox)]
        assert any(a["type"] == "Delete" and a["object"] == u.ap_id and a["removeData"] is True for a in sent)
    page = f.get(f"/messages/{name}").text
    assert "secret words" not in page and "deleted this message" in page


def test_only_admin_cannot_leave(make_client):
    from fedibbs.db import SessionLocal
    from fedibbs.models import User
    n = _uid()
    c = make_client()
    tok = register(c, f"soleadmin{n}")
    with SessionLocal() as db:
        others = db.query(User).filter(User.local.is_(True), User.is_admin.is_(True)).all()
        for o in others:
            o.is_admin = False
        me = db.query(User).filter_by(username=f"soleadmin{n}").one()
        me.is_admin = True
        db.commit()
        ids = [o.id for o in others]
    try:
        _delete(c, tok, f"soleadmin{n}")
        assert "only admin" in c.get("/settings").text
    finally:
        with SessionLocal() as db:
            for o in db.query(User).filter(User.id.in_(ids)):
                o.is_admin = True
            db.commit()


def test_remote_account_deletion_honours_remove_data(remote):
    from fedibbs.models import Thread, User, utcnow
    ghost = User(username=f"ghost{remote.n}", domain="other.example", local=False,
                 ap_id=f"https://other.example/users/ghost{remote.n}",
                 inbox=f"https://other.example/users/ghost{remote.n}/inbox", fetched_at=utcnow())
    remote.db.add(ghost)
    remote.db.commit()

    def thread_by(author):
        page_id = f"https://{author.domain}/t/{_uid()}"
        remote.send({"type": "Announce", "id": f"{remote.group.ap_id}/a/{_uid()}", "actor": remote.group.ap_id,
                     "to": [PUBLIC], "object": {"type": "Create", "id": f"{page_id}/c", "actor": author.ap_id,
                                                "to": [PUBLIC], "object": {
                                                    "type": "Page", "id": page_id, "attributedTo": author.ap_id,
                                                    "audience": remote.group.ap_id, "to": [remote.group.ap_id, PUBLIC],
                                                    "name": "Hello", "content": "<p>hi</p>",
                                                    "published": "2026-12-10T00:00:00Z"}}}, remote.group)
        return page_id

    kept, gone = thread_by(remote.other), thread_by(ghost)
    remote.send({"type": "Delete", "id": f"{remote.other.ap_id}#delete", "actor": remote.other.ap_id,
                 "object": remote.other.ap_id, "to": [PUBLIC], "removeData": False}, remote.other)
    remote.send({"type": "Delete", "id": f"{ghost.ap_id}#delete", "actor": ghost.ap_id,
                 "object": ghost.ap_id, "to": [PUBLIC]}, ghost)
    remote.db.expire_all()
    assert not remote.db.query(Thread).filter_by(ap_id=kept).one().deleted
    assert remote.db.query(Thread).filter_by(ap_id=gone).one().deleted
    assert remote.db.get(User, remote.other.id).is_suspended
