"""Deleting everything someone posted while banning them (one subforum) or suspending them (the site)."""

import json

from test_remote_moderators import env  # noqa: F401  (a fixture)
from test_subforum_nesting import _new_sf


def _remote_forum(e):
    """A subforum on the other server, with a thread and a reply by the local member and by the troll."""
    from fedibbs.models import Post, Subforum, Thread
    base = f"https://{e.host}"
    sf = Subforum(name="cats", domain=e.host, local=False, ap_id=f"{base}/c/cats", inbox=f"{base}/c/cats/inbox",
                  shared_inbox=f"{base}/inbox")
    e.db.add(sf)
    e.db.flush()
    items = {}
    for who, user in (("mine", e.author), ("theirs", e.troll)):
        t = Thread(subforum_id=sf.id, author_id=user.id, title=who, ap_id=f"{base}/{who}/t", local=user.local)
        e.db.add(t)
        e.db.flush()
        p = Post(thread_id=t.id, author_id=user.id, ap_id=f"{base}/{who}/p", local=user.local, content_html="x")
        e.db.add(p)
        items[who] = (t, p)
    e.db.commit()
    return items


def _deletes(e):
    """(actor, object) of every Delete sent to the other server by itself."""
    from fedibbs.models import Delivery
    acts = [json.loads(d.payload) for d in e.db.query(Delivery).filter(Delivery.inbox.contains(e.host))]
    return {(a["actor"], a["object"]) for a in acts if a["type"] == "Delete"}


def _held_reply(e):
    from fedibbs.models import Post
    p = Post(thread_id=e.tid, author_id=e.author.id, local=True, content_html="held", deleted=True, held=True,
             ap_id=f"http://testserver/p/held{e.n}")
    e.db.add(p)
    e.db.commit()
    return p


def test_ban_author_can_delete_their_posts_in_that_subforum(env):
    from fedibbs.models import Thread
    e = env
    _new_sf(e.client, e.tok, f"else{e.n}")
    r = e.member.post(f"/f/else{e.n}/new", data={"title": "Elsewhere", "body": "x", "csrf": e.mtok})
    elsewhere = e.db.get(Thread, int(r.headers["location"].rsplit("/", 1)[1]))
    held = _held_reply(e)
    page = e.client.get(f"/t/{e.tid}").text
    menu = page.split('/mod/ban"', 1)[1].split("</form>", 1)[0]
    assert 'name="remove_content"' in menu and 'name="duration"' in menu and "checked" not in menu

    ban = {"target": e.author.handle, "reason": "spam", "csrf": e.tok}
    e.client.post(f"/f/{e.sf.name}/mod/ban", data=ban)
    e.db.expire_all()
    assert not e.thread.deleted and not e.post.deleted and held.held      # only when asked
    e.client.post(f"/f/{e.sf.name}/mod/ban", data={**ban, "remove_content": "true"})
    e.db.expire_all()
    assert e.thread.deleted and e.post.deleted
    assert held.deleted and not held.held        # taken out of the approval queue
    assert not elsewhere.deleted


def test_suspending_a_member_can_delete_all_their_posts(env):
    from fedibbs.models import ModLogEntry
    e = env
    mine, theirs = _remote_forum(e).values()
    held = _held_reply(e)
    url = f"/admin/users/{e.author.id}"
    assert "Also delete all their posts" in e.client.get("/admin").text
    e.client.post(url, data={"action": "suspend", "csrf": e.tok})
    e.db.expire_all()
    assert e.author.suspended and not e.thread.deleted and not mine[0].deleted

    r = e.client.post(url, data={"action": "suspend", "reason": "spam", "remove_content": "true", "csrf": e.tok})
    assert "deleted all their posts" in e.client.get(r.headers["location"]).text
    e.db.expire_all()
    assert all(i.deleted and not i.held for i in (e.thread, e.post, held, *mine))
    assert not theirs[0].deleted and not theirs[1].deleted
    # Their posts on another server's forum are deleted there in their own name, the only one it takes.
    assert {(e.author.ap_id, i.ap_id) for i in mine} <= _deletes(e)
    assert not any(actor == e.admin.ap_id for actor, obj in _deletes(e) if obj in {i.ap_id for i in mine})
    log = e.db.query(ModLogEntry).filter_by(action="suspend", target=e.author.ap_id).all()
    assert log[-1].reason == "spam (with their posts)"

    # Lifting it, even with the box somehow ticked, deletes nothing and brings nothing back.
    e.client.post(url, data={"action": "unsuspend", "remove_content": "true", "csrf": e.tok})
    e.db.expire_all()
    assert not e.author.suspended and e.thread.deleted


def test_suspending_someone_elsewhere_removes_their_posts_here(env):
    from fedibbs.models import Post
    e = env
    mine, theirs = _remote_forum(e).values()
    here = Post(thread_id=e.tid, author_id=e.troll.id, ap_id=f"https://{e.host}/here", content_html="x")
    e.db.add(here)
    e.db.commit()
    e.client.post(f"/admin/users/{e.troll.id}", data={"action": "suspend", "remove_content": "true", "csrf": e.tok})
    e.db.expire_all()
    assert here.deleted and theirs[0].deleted and theirs[1].deleted and not mine[0].deleted
    assert not any(obj in {i.ap_id for i in theirs} for _, obj in _deletes(e))    # not ours to delete there


def test_only_admins_suspend_with_deletion(env):
    e = env
    e.member.post(f"/admin/users/{e.troll.id}", data={"action": "suspend", "remove_content": "true", "csrf": e.mtok})
    e.db.expire_all()
    assert not e.troll.suspended
