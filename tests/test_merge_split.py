"""Merging threads and splitting replies off into a new one."""

import re

from conftest import csrf_of, register
from test_polls import _uid
from test_subforum_nesting import _admin, _new_sf, _sf

AP = {"accept": "application/activity+json"}


def _thread(c, tok, sf, title, body="x"):
    return int(c.post(f"/f/{sf}/new", data={"title": title, "body": body, "csrf": tok}).headers["location"].rsplit("/", 1)[1])


def _replies(tid):
    from fedibbs.db import SessionLocal
    from fedibbs.models import Post
    with SessionLocal() as db:
        return [p.id for p in db.query(Post).filter_by(thread_id=tid).order_by(Post.created_at, Post.id)]


def _setup(make_client):
    n = _uid()
    a, m = make_client(), make_client()
    tok = _admin(a, f"msadmin{n}")
    _new_sf(a, tok, f"ms{n}")
    return n, a, tok, m, register(m, f"msmember{n}")


def test_split_replies_into_a_new_thread(make_client):
    from fedibbs.db import SessionLocal
    from fedibbs.models import Bookmark, Like, Post, Report, Revision, Thread
    n, a, tok, m, mtok = _setup(make_client)
    _new_sf(a, tok, f"msother{n}")
    t = _thread(a, tok, f"ms{n}", "Cats")
    for body in ("cats are good", f"dogs are zebrafishy{n}", "dogs again quuxly"):
        m.post(f"/t/{t}/reply", data={"body": body, "csrf": mtok})
    cats, dogs, again = _replies(t)
    m.post(f"/t/{t}/subscribe", data={"on": "true", "csrf": mtok})
    m.post(f"/p/{dogs}/edit", data={"body": f"dogs are zebrafishy{n}, edited", "csrf": mtok})
    a.post(f"/t/{t}/reply", data={"body": "answering dogs", "parent_id": dogs, "csrf": tok})
    a.post(f"/p/{dogs}/like", data={"csrf": tok})
    a.post(f"/p/{dogs}/bookmark", data={"on": "true", "csrf": tok})
    a.post(f"/p/{again}/report", data={"reason": "hm", "csrf": tok})

    # Members can't; a title is needed.
    m.post(f"/t/{t}/bulk", data={"action": "split", "post_id": [dogs], "title": "Mine", "csrf": mtok})
    a.post(f"/t/{t}/bulk", data={"action": "split", "post_id": [dogs], "title": " ", "csrf": tok})
    assert len(_replies(t)) == 4
    assert "title cannot be empty" in a.get(f"/t/{t}").text

    r = a.post(f"/t/{t}/bulk", data={"action": "split", "post_id": [dogs], "title": "Dogs", "and_after": "true",
                                     "to": str(_sf(f"msother{n}").id), "csrf": tok})
    new = int(r.headers["location"].rsplit("/", 1)[1])
    page = a.get(f"/t/{new}").text
    assert "Split 3 replies off" in page and "<h1>Dogs" in page and f"zebrafishy{n}, edited" in page
    assert "quuxly" in page and "answering dogs" in page
    assert page.index("zebrafishy") < page.index("quuxly")
    old = m.get(f"/t/{t}").text
    assert "cats are good" in old and "zebrafishy" not in old and "quuxly" not in old
    assert f'Replies from here were split off into <a href="/t/{new}">Dogs</a>' in old
    with SessionLocal() as db:
        src, dest = db.get(Thread, t), db.get(Thread, new)
        assert (src.reply_count, dest.reply_count) == (1, 2)
        assert dest.ap_id.endswith(f"/p/{dogs}") and dest.subforum.name == f"msother{n}"
        assert dest.author.username == f"msmember{n}"
        assert db.query(Like).filter_by(thread_id=new).count() == 1
        assert db.query(Bookmark).filter_by(thread_id=new, post_id=None).count() == 1
        assert db.query(Revision).filter_by(thread_id=new).count() == 1
        assert db.query(Revision).filter_by(post_id=dogs).count() == 0
        rep = db.query(Report).filter_by(post_id=again).one()
        assert (rep.thread_id, rep.subforum_id) == (new, dest.subforum_id)
        rep.status = "dismissed"
        db.commit()
        assert all(p.parent_id is None for p in db.query(Post).filter_by(thread_id=new))
    # Old addresses lead to the new thread, in ActivityPub too, under the id other servers know.
    assert m.get(f"/p/{dogs}").headers["location"] == f"/t/{new}"
    obj = a.get(f"/p/{dogs}", headers=AP).json()
    assert obj["type"] == "Page" and obj["id"].endswith(f"/p/{dogs}") and "replies" not in obj
    assert a.get(f"/t/{new}", headers=AP).json()["id"] == obj["id"]
    # Search finds each in its new thread; the subscriber still hears about it.
    assert "Dogs" in m.get("/search", params={"q": f"zebrafishy{n}"}).text
    a.post(f"/t/{new}/reply", data={"body": "news", "csrf": tok})
    assert "Dogs" in m.get("/notifications").text
    # The author still owns it.
    m.post(f"/t/{new}/edit", data={"title": "Dogs!", "body": "woof", "csrf": mtok})
    assert "woof" in a.get(f"/t/{new}").text
    # Splitting the newest reply must not free its number for the next one.
    last = _replies(new)[-1]
    a.post(f"/t/{new}/bulk", data={"action": "split", "post_id": [last], "title": "News", "csrf": tok})
    m.post(f"/t/{new}/reply", data={"body": "after", "csrf": mtok})
    assert _replies(new)[-1] > last


def test_split_into_private_subforum_hides_its_title(make_client):
    n, a, tok, m, mtok = _setup(make_client)
    a.post("/new-subforum", data={"name": f"mspriv{n}", "title": "P", "visibility": "members", "csrf": tok})
    t = _thread(a, tok, f"ms{n}", "Open")
    m.post(f"/t/{t}/reply", data={"body": "secret stuff", "csrf": mtok})
    r = a.post(f"/t/{t}/bulk", data={"action": "split", "post_id": _replies(t), "title": "HiddenTitle",
                                     "to": str(_sf(f"mspriv{n}").id), "csrf": tok})
    assert "HiddenTitle" in m.get(f"/t/{t}").text
    guest = make_client()
    page = guest.get(f"/t/{t}").text
    assert "split off into another thread" in page and "HiddenTitle" not in page
    assert "secret stuff" not in guest.get(r.headers["location"]).text


def test_merge_threads(make_client):
    from fedibbs.db import SessionLocal
    from fedibbs.models import Like, Post, Thread, ThreadSubscription
    n, a, tok, m, mtok = _setup(make_client)
    t1 = _thread(a, tok, f"ms{n}", "Original", "first")
    t2 = _thread(m, mtok, f"ms{n}", "Duplicate", f"wibblefish{n}")
    a.post(f"/t/{t2}/like", data={"csrf": tok})
    m.post(f"/t/{t2}/reply", data={"body": "dup reply", "csrf": mtok})
    m.post(f"/t/{t2}/subscribe", data={"on": "true", "csrf": mtok})
    a.post(f"/t/{t1}/reply", data={"body": "orig reply", "csrf": tok})

    m.post(f"/t/{t2}/merge", data={"into": str(t1), "csrf": mtok})
    a.post(f"/t/{t2}/merge", data={"into": "nonsense", "csrf": tok})
    a.post(f"/t/{t2}/merge", data={"into": str(t2), "csrf": tok})
    page = a.get(f"/t/{t2}").text
    assert "No such thread here" in page and "merged into itself" in page and "Duplicate" in page
    with SessionLocal() as db:
        address = db.get(Thread, t1).ap_id
    r = a.post(f"/t/{t2}/merge", data={"into": address + "?page=1#op", "csrf": tok})
    moved = int(r.headers["location"].rsplit("/", 1)[1])
    page = a.get(f"/t/{t1}").text
    assert "Opened the thread “Duplicate”" in page
    assert page.index("wibblefish") < page.index("dup reply") < page.index("orig reply")
    assert "Duplicate" not in m.get(f"/f/ms{n}").text
    assert m.get(f"/t/{t2}").headers["location"] == f"/p/{moved}"
    obj = a.get(f"/t/{t2}", headers=AP).json()
    assert obj["type"] == "Note" and obj["id"].endswith(f"/t/{t2}") and obj["inReplyTo"] == address
    with SessionLocal() as db:
        assert db.get(Thread, t1).reply_count == 3
        assert db.query(Like).filter_by(post_id=moved).count() == 1
        assert db.query(ThreadSubscription).filter_by(thread_id=t1).count() == 1
        assert db.get(Post, moved).author.username == f"msmember{n}"
    assert "Original" in m.get("/search", params={"q": f"wibblefish{n}"}).text
    # And back out again: still the same ActivityPub object.
    r = a.post(f"/t/{t1}/bulk", data={"action": "split", "post_id": [moved], "title": "Again", "csrf": tok})
    assert m.get(f"/t/{t2}").headers["location"] == r.headers["location"]
    assert a.get(f"/t/{t2}", headers=AP).json()["type"] == "Page"


def test_merge_from_the_subforum_list(make_client):
    n, a, tok, m, mtok = _setup(make_client)
    ids = [_thread(a, tok, f"ms{n}", f"Topic {i}") for i in range(3)]
    a.post(f"/f/ms{n}/bulk", data={"action": "merge", "thread_id": ids[:1], "csrf": tok})
    assert "at least two" in a.get(f"/f/ms{n}").text
    a.post(f"/f/ms{n}/bulk", data={"action": "merge", "thread_id": ids, "csrf": tok})
    page = a.get(f"/f/ms{n}").text
    assert "Merged 2 threads." in page and "Topic 0" in page and "Topic 1" not in page and "Topic 2" not in page
    assert len(_replies(ids[0])) == 2


def test_remote_edits_follow_merged_and_split_posts(make_client):
    """Posts from other servers keep their ids, so edits, deletes and replies still arrive."""
    from fedibbs import services
    from fedibbs.ap import inbox
    from fedibbs.db import SessionLocal
    from fedibbs.models import Post, Subforum, Thread, User, utcnow
    n, a, tok, m, mtok = _setup(make_client)
    t = _thread(a, tok, f"ms{n}", "Local")
    base = f"https://far{n}.example"
    pub = "https://www.w3.org/ns/activitystreams#Public"
    with SessionLocal() as db:
        u = User(username="far", domain=f"far{n}.example", local=False, ap_id=f"{base}/u/far",
                 inbox=f"{base}/inbox", fetched_at=utcnow())
        db.add(u)
        db.commit()
        sf = db.query(Subforum).filter_by(name=f"ms{n}", local=True).one()
        admin = db.query(User).filter_by(username=f"msadmin{n}", local=True).one()
        target = db.get(Thread, t)
        count = [0]

        def send(kind, obj):
            count[0] += 1
            inbox.handle(db, {"type": kind, "id": f"{base}/a/{count[0]}", "actor": u.ap_id, "to": [pub],
                              "cc": [sf.ap_id], "object": obj}, u)
            db.commit()

        page = {"type": "Page", "id": f"{base}/post/1", "attributedTo": u.ap_id, "to": [sf.ap_id, pub],
                "audience": sf.ap_id, "name": "Remote", "content": "<p>one</p>"}
        note = {"type": "Note", "id": f"{base}/comment/1", "attributedTo": u.ap_id, "to": [pub], "cc": [sf.ap_id],
                "inReplyTo": target.ap_id, "content": "<p>c1</p>"}
        send("Create", page)
        send("Create", note)
        remote = db.query(Thread).filter_by(ap_id=page["id"]).one()
        comment = db.query(Post).filter_by(ap_id=note["id"]).one()
        merged = services.merge_thread(db, admin, remote, target)
        split = services.split_thread(db, admin, target, [comment.id], "Split")
        send("Update", {**page, "content": "<p>two</p>"})
        send("Update", {**note, "content": "<p>c2</p>"})
        send("Create", {**note, "id": f"{base}/comment/2", "inReplyTo": page["id"], "content": "<p>late</p>"})
        send("Create", {**note, "id": f"{base}/comment/3", "inReplyTo": note["id"], "content": "<p>later</p>"})
        db.expire_all()
        assert "two" in merged.content_html and "c2" in split.content_html and split.title == "Split"
        assert db.query(Post).filter_by(ap_id=f"{base}/comment/2").one().thread_id == t
        assert db.query(Post).filter_by(ap_id=f"{base}/comment/3").one().thread_id == split.id
        send("Delete", page["id"])
        send("Delete", note["id"])
        db.expire_all()
        assert merged.deleted and split.deleted
