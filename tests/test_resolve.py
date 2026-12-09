"""Pasting a thread or reply address into search opens it here, fetching it if it's remote."""

import itertools
import re

import pytest
from sqlalchemy import select

from conftest import register

R = "https://forum.example"
_names = itertools.count()


def _thread_id(resp):
    m = re.match(r"/t/(\d+)", resp.headers["location"])
    assert m, resp.headers.get("location")
    return int(m.group(1))


def _search(client, q):
    return client.get("/search", params={"q": q})


def test_local_thread_and_reply_addresses(make_client):
    c = make_client()
    tok = register(c, "resolver")
    c.post("/new-subforum", data={"name": "resolving", "title": "Resolving", "csrf": tok})
    tid = _thread_id(c.post("/f/resolving/new", data={"title": "Here", "body": "x", "csrf": tok}))
    pid = int(c.post(f"/t/{tid}/reply", data={"body": "r", "csrf": tok}).headers["location"].rsplit("#p", 1)[1])

    anon = make_client()   # local addresses need no login: nothing is fetched
    assert _search(anon, f"http://testserver/t/{tid}").headers["location"] == f"/t/{tid}"
    assert _search(anon, f"http://testserver/t/{tid}?page=2#p{pid}").headers["location"] == f"/t/{tid}"
    assert _search(anon, f"http://testserver/p/{pid}").headers["location"] == f"/p/{pid}"
    assert _search(anon, "http://testserver/f/resolving").headers["location"] == "/f/resolving"
    assert "nothing at that address" in _search(anon, "http://testserver/t/999999").text

    c.post(f"/t/{tid}/delete", data={"csrf": tok})
    assert "was deleted" in _search(anon, f"http://testserver/t/{tid}").text


@pytest.fixture
def remote(make_client, monkeypatch):
    """A remote group with a thread and a reply, served by a fake fetch_json that counts calls."""
    from fedibbs.ap import comments, inbox
    from fedibbs.db import SessionLocal
    from fedibbs.models import Subforum, User, utcnow

    c = make_client()
    register(c, f"pasting{next(_names)}")
    with SessionLocal() as db:
        if db.scalar(select(Subforum).where(Subforum.ap_id == f"{R}/c/talk")) is None:
            db.add(Subforum(name="talk", domain="forum.example", local=False, ap_id=f"{R}/c/talk",
                            inbox=f"{R}/c/talk/inbox", fetched_at=utcnow()))
            db.commit()

    group = f"{R}/c/talk"
    objects = {
        f"{R}/post/1": {"type": "Page", "id": f"{R}/post/1", "url": f"{R}/pretty/post-1",
                        "attributedTo": f"{R}/u/op", "audience": group, "to": [group],
                        "name": "A pasted thread", "content": "<p>hello</p>", "published": "2026-12-01T00:00:00Z"},
        f"{R}/comment/2": {"type": "Note", "id": f"{R}/comment/2", "attributedTo": f"{R}/u/op",
                           "audience": group, "inReplyTo": f"{R}/post/1", "content": "<p>a reply</p>",
                           "published": "2026-12-01T00:01:00Z"},
        "https://social.example/notes/3": {"type": "Note", "id": "https://social.example/notes/3",
                                           "attributedTo": "https://social.example/users/someone",
                                           "content": "<p>just a status</p>"},
    }
    fetched = []

    def fake_fetch(db, url):
        fetched.append(url)
        if url not in objects:
            raise inbox.FetchError("gone")
        return objects[url]

    def fake_user(db, ap_id):
        user = db.scalar(select(User).where(User.ap_id == ap_id))
        if user is None:
            user = User(username=ap_id.rsplit("/", 1)[1], domain=ap_id.split("/")[2], local=False, ap_id=ap_id)
            db.add(user)
            db.flush()
        return user

    monkeypatch.setattr(inbox, "fetch_json", fake_fetch)
    monkeypatch.setattr(inbox, "get_user", fake_user)
    monkeypatch.setattr(comments, "start", lambda thread_id: True)   # no background comment fetching
    c.fetched = fetched
    return c


def test_remote_reply_fetches_its_thread(remote):
    from fedibbs.db import SessionLocal
    from fedibbs.models import Post, Thread

    r = _search(remote, f"{R}/comment/2")
    assert r.status_code == 303 and r.headers["location"].startswith("/p/")
    with SessionLocal() as db:
        post = db.scalar(select(Post).where(Post.ap_id == f"{R}/comment/2"))
        thread = db.scalar(select(Thread).where(Thread.ap_id == f"{R}/post/1"))
        assert post.thread_id == thread.id and thread.subforum.name == "talk"
        assert thread.title == "A pasted thread"
    assert remote.fetched == [f"{R}/comment/2", f"{R}/post/1"]

    # Known now: by id or by its `url`, nothing is fetched again.
    assert _search(remote, f"{R}/post/1").headers["location"] == f"/t/{thread.id}"
    assert _search(remote, f"{R}/pretty/post-1").headers["location"] == f"/t/{thread.id}"
    assert remote.fetched == [f"{R}/comment/2", f"{R}/post/1"]
    assert "a reply" in remote.get(r.headers["location"], follow_redirects=True).text


def test_remote_object_outside_a_subforum(remote):
    r = _search(remote, "https://social.example/notes/3")
    assert r.status_code == 200 and "isn&#39;t a thread or reply in a subforum" in r.text
    assert "Could not resolve" in _search(remote, f"{R}/missing/9").text


def test_remote_addresses_need_a_login(make_client):
    r = _search(make_client(), f"{R}/post/1")
    assert r.status_code == 200 and "Log in to look up" in r.text
