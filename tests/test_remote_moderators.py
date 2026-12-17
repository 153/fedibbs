"""People on other servers moderating our subforums, and our people moderating theirs."""

import json

import pytest

from conftest import register
from test_polls import _uid
from test_subforum_nesting import _admin, _new_sf

PUBLIC = "https://www.w3.org/ns/activitystreams#Public"


@pytest.fixture
def env(make_client):
    from fedibbs import services
    from fedibbs.ap import inbox
    from fedibbs.db import SessionLocal
    from fedibbs.models import Delivery, Post, Report, Subforum, Subscription, Thread, User, utcnow
    n = _uid()

    class Env:
        pass
    e = Env()
    e.n, e.host = n, f"lemmy{n}.example"
    base = f"https://{e.host}"
    e.client, e.member = make_client(), make_client()
    e.tok, e.mtok = _admin(e.client, f"rmadmin{n}"), register(e.member, f"rmmember{n}")
    _new_sf(e.client, e.tok, f"rm{n}")
    r = e.member.post(f"/f/rm{n}/new", data={"title": "T", "body": "x", "csrf": e.mtok})
    e.tid = int(r.headers["location"].rsplit("/", 1)[1])
    e.member.post(f"/t/{e.tid}/reply", data={"body": "rude", "csrf": e.mtok})
    db = e.db = SessionLocal()
    for name in ("mod", "troll", "fan"):
        u = User(username=name, domain=e.host, local=False, ap_id=f"{base}/u/{name}",
                 inbox=f"{base}/u/{name}/inbox", shared_inbox=f"{base}/inbox", fetched_at=utcnow())
        db.add(u)
        setattr(e, name, u)
    e.sf = db.query(Subforum).filter_by(name=f"rm{n}", local=True).one()
    e.admin = db.query(User).filter_by(username=f"rmadmin{n}", local=True).one()
    e.author = db.query(User).filter_by(username=f"rmmember{n}", local=True).one()
    db.flush()
    db.add(Subscription(subforum_id=e.sf.id, user_id=e.fan.id, accepted=True))
    db.commit()
    services.add_moderator(db, e.admin, e.sf, e.mod)
    e.thread = db.get(Thread, e.tid)
    e.post = db.query(Post).filter_by(thread_id=e.tid).one()
    e.count = 0

    def send(kind, obj, actor=None, **extra):
        e.count += 1
        actor = actor or e.mod
        act = {"type": kind, "id": f"{base}/activities/{e.count}", "actor": actor.ap_id, "to": [PUBLIC],
               "cc": [e.sf.ap_id], "audience": e.sf.ap_id, "object": obj, **extra}
        db.expire_all()      # as each delivery gets a session of its own
        inbox.handle(db, json.loads(json.dumps(act)), actor)
        db.expire_all()
        return act

    def announced(act):
        """How often our Group passed this very activity on."""
        return sum(json.loads(d.payload).get("object", {}) == act for d in db.query(Delivery).filter(
            Delivery.payload.contains(act["id"])) if json.loads(d.payload)["type"] == "Announce")

    e.send, e.announced = send, announced
    yield e
    db.query(Report).filter(Report.subforum_id.in_(db.query(Subforum.id).filter(
        (Subforum.id == e.sf.id) | (Subforum.domain == e.host)))).delete()   # leave no open reports behind
    db.commit()
    db.close()


def test_a_remote_moderator_moderates(env):
    from fedibbs.models import ModLogEntry, SubforumBan
    e = env
    lock = e.send("Lock", e.thread.ap_id)
    assert e.thread.locked and e.announced(lock) == 1
    undo = e.send("Undo", lock)
    assert not e.thread.locked and e.announced(undo) == 1
    pin = e.send("Add", e.thread.ap_id, target=f"{e.sf.ap_id}/featured")
    assert e.thread.pinned and e.announced(pin) == 1
    e.send("Remove", e.thread.ap_id, target=f"{e.sf.ap_id}/featured")
    assert not e.thread.pinned
    delete = e.send("Delete", e.post.ap_id, summary="be nice")
    assert e.post.deleted and e.announced(delete) == 1
    e.send("Undo", delete)
    assert not e.post.deleted
    e.send("Delete", e.thread.ap_id, summary="")
    assert e.thread.deleted
    e.send("Undo", {"type": "Delete", "object": e.thread.ap_id, "actor": e.mod.ap_id})
    assert not e.thread.deleted
    block = e.send("Block", e.author.ap_id, target=e.sf.ap_id, removeData=True, summary="enough",
                   endTime="2099-01-01T00:00:00Z")
    ban = e.db.query(SubforumBan).filter_by(subforum_id=e.sf.id, user_id=e.author.id).one()
    assert ban.expires_at.year == 2099 and ban.reason == "enough"
    assert e.thread.deleted and e.post.deleted and e.announced(block) == 1
    e.send("Undo", block)
    assert e.db.query(SubforumBan).filter_by(subforum_id=e.sf.id, user_id=e.author.id).count() == 0
    log = e.db.query(ModLogEntry).filter_by(subforum_id=e.sf.id, moderator_id=e.mod.id).all()
    assert {x.action for x in log} >= {"lock", "unlock", "pin", "unpin", "delete_post", "restore_post", "delete_thread",
                                       "ban", "unban"}
    assert f"mod@{e.host}" in e.client.get("/modlog").text


def test_others_cannot(env):
    from fedibbs.models import SubforumBan, SubforumModerator
    e = env
    for who in (e.troll, e.fan):
        acts = [e.send("Lock", e.thread.ap_id, who), e.send("Delete", e.post.ap_id, who, summary="x"),
                e.send("Add", e.thread.ap_id, who, target=f"{e.sf.ap_id}/featured"),
                e.send("Add", who.ap_id, who, target=f"{e.sf.ap_id}/moderators"),
                e.send("Remove", e.mod.ap_id, who, target=f"{e.sf.ap_id}/moderators"),
                e.send("Block", e.author.ap_id, who, target=e.sf.ap_id)]
        assert not any(e.announced(a) for a in acts)
    assert not (e.thread.locked or e.thread.pinned or e.post.deleted)
    assert e.db.query(SubforumBan).filter_by(subforum_id=e.sf.id).count() == 0
    mods = {m.user_id for m in e.db.query(SubforumModerator).filter_by(subforum_id=e.sf.id)}
    assert mods == {e.mod.id, e.admin.id}


def test_limits_on_remote_moderators(env, make_client):
    from fedibbs import services
    from fedibbs.models import Post, SubforumBan, SubforumModerator, Thread
    e = env
    # Not other subforums, not this server's admins or moderators, not the list of moderators.
    _new_sf(e.client, e.tok, f"rmother{e.n}")
    r = e.client.post(f"/f/rmother{e.n}/new", data={"title": "Other", "body": "x", "csrf": e.tok})
    other = e.db.get(Thread, int(r.headers["location"].rsplit("/", 1)[1]))
    e.send("Delete", other.ap_id, summary="x")
    e.send("Lock", other.ap_id)
    e.send("Add", other.ap_id, target=f"{e.sf.ap_id}/featured")
    assert not (other.deleted or other.locked or other.pinned)
    e.send("Block", e.admin.ap_id, target=e.sf.ap_id)
    assert e.db.query(SubforumBan).filter_by(subforum_id=e.sf.id).count() == 0
    e.send("Add", e.troll.ap_id, target=f"{e.sf.ap_id}/moderators")
    e.send("Remove", e.admin.ap_id, target=f"{e.sf.ap_id}/moderators")
    mods = {m.user_id for m in e.db.query(SubforumModerator).filter_by(subforum_id=e.sf.id)}
    assert mods == {e.mod.id, e.admin.id}
    # What its author deleted stays deleted.
    e.member.post(f"/p/{e.post.id}/delete", data={"csrf": e.mtok})
    e.send("Undo", {"type": "Delete", "object": e.post.ap_id, "actor": e.mod.ap_id})
    assert e.db.get(Post, e.post.id).deleted
    # Once the subforum is kept on this server, they can't do anything there, and nobody remote can be added.
    e.client.post(f"/f/rm{e.n}/mod/visibility", data={"visibility": "members", "csrf": e.tok})
    e.send("Lock", e.thread.ap_id)
    assert not e.thread.locked
    with pytest.raises(services.ServiceError, match="isn't public"):
        services.add_moderator(e.db, e.admin, e.sf, e.troll)
    e.client.post(f"/f/rm{e.n}/mod/visibility", data={"visibility": "public", "csrf": e.tok})
    # They can step down; and removing them doesn't need their server.
    e.send("Remove", e.mod.ap_id, target=f"{e.sf.ap_id}/moderators")
    assert e.db.query(SubforumModerator).filter_by(subforum_id=e.sf.id, user_id=e.mod.id).count() == 0
    e.send("Lock", e.thread.ap_id)
    assert not e.thread.locked
    services.add_moderator(e.db, e.admin, e.sf, e.mod)
    assert f"mod@{e.host}" in e.client.get(f"/f/rm{e.n}/mod").text
    e.client.post(f"/f/rm{e.n}/mod/moderators", data={"target": f"mod@{e.host}", "action": "remove", "csrf": e.tok})
    assert e.db.query(SubforumModerator).filter_by(subforum_id=e.sf.id, user_id=e.mod.id).count() == 0


def test_telling_remote_moderators(env):
    """They're told when they're added, and get reports (without the reporter's name)."""
    from fedibbs.models import Delivery
    e = env
    inbox = f"https://{e.host}/inbox"
    sent = [json.loads(d.payload) for d in e.db.query(Delivery).filter_by(inbox=inbox)]
    assert any(p["type"] == "Announce" and p["object"]["type"] == "Add" and p["object"]["object"] == e.mod.ap_id
               for p in sent)
    e.client.post(f"/p/{e.post.id}/report", data={"reason": "look at this", "csrf": e.tok})
    flags = [p for p in (json.loads(d.payload) for d in e.db.query(Delivery).filter_by(inbox=inbox)) if p["type"] == "Flag"]
    assert len(flags) == 1 and flags[0]["actor"].endswith("/actor/reports") and flags[0]["content"] == "look at this"
    assert f"rmadmin{e.n}" not in json.dumps(flags)
    # One that came from their own server isn't sent back to it.
    e.send("Flag", e.thread.ap_id, e.fan, content="mine")
    assert e.db.query(Delivery).filter_by(inbox=inbox).filter(Delivery.payload.contains('"mine"')).count() == 0


def test_moderating_a_remote_subforum(env, monkeypatch):
    from fedibbs.ap import inbox
    from fedibbs.models import Delivery, Report, Subforum, SubforumModerator, Thread, utcnow
    e = env
    base = f"https://{e.host}"
    group = Subforum(name="cats", domain=e.host, local=False, ap_id=f"{base}/c/cats", inbox=f"{base}/c/cats/inbox",
                     title="Cats", fetched_at=utcnow())
    e.db.add(group)
    e.db.flush()
    thread = Thread(subforum=group, author=e.troll, ap_id=f"{base}/post/1", title="Spam", content_html="<p>buy</p>")
    e.db.add(thread)
    e.db.commit()

    def mine():
        e.db.expire_all()
        return e.db.query(SubforumModerator).filter_by(subforum_id=group.id, user_id=e.author.id).count()

    def announce(inner, who=group):
        e.count += 1
        inbox.handle(e.db, {"type": "Announce", "id": f"{base}/activities/{e.count}", "actor": who.ap_id,
                            "object": {"id": f"{base}/inner/{e.count}", **inner}}, who)

    assert e.member.post(f"/t/{thread.id}/lock", data={"lock": "true", "csrf": e.mtok}).status_code in (303, 403)
    e.db.expire_all()
    assert not thread.locked and e.member.get("/f/cats@" + e.host + "/mod").status_code == 403
    # Its server says who moderates it, whether or not anyone here follows it. Other groups can't.
    add = {"type": "Add", "actor": e.mod.ap_id, "object": e.author.ap_id}
    announce({**add, "target": "https://elsewhere.example/c/cats/moderators"})
    assert mine() == 0
    announce({**add, "target": f"{base}/c/cats/moderators"})
    assert mine() == 1
    assert "Moderation tools" in e.member.get("/f/cats@" + e.host).text
    page = e.member.get("/f/cats@" + e.host + "/mod").text
    assert "its own server" in page and "<h2>Settings</h2>" not in page and "<h2>Bans</h2>" in page
    page = e.member.get(f"/t/{thread.id}").text
    assert "Delete thread" in page and "Merge" not in page
    # A report its server passes on shows up for them, and they can delete the post from it.
    e.send("Flag", thread.ap_id, e.mod, content="spam!!")
    report = e.db.query(Report).filter_by(thread_id=thread.id).one()
    assert "spam!!" in e.member.get("/reports").text
    e.member.post(f"/reports/{report.id}", data={"action": "delete", "csrf": e.mtok})
    e.db.expire_all()
    assert thread.deleted and report.status == "resolved"
    sent = json.loads(e.db.query(Delivery).filter_by(inbox=group.inbox).order_by(Delivery.id.desc()).first().payload)
    assert sent["type"] == "Delete" and sent["actor"] == e.author.ap_id and sent["object"] == thread.ap_id
    assert "summary" in sent     # Lemmy: a moderator's, not the author's
    # Reading the list itself (when following or refreshing) corrects ours.
    docs = {group.ap_id: {"type": "Group", "id": group.ap_id, "attributedTo": f"{base}/c/cats/moderators"},
            f"{base}/c/cats/moderators": {"type": "OrderedCollection", "orderedItems": [e.mod.ap_id]}}
    monkeypatch.setattr(inbox, "fetch_json", lambda db, url: docs[url])
    inbox.sync_moderators(e.db, group)
    e.db.commit()
    assert mine() == 0
    docs[f"{base}/c/cats/moderators"]["orderedItems"].append(e.author.ap_id)
    inbox.sync_moderators(e.db, group)
    e.db.commit()
    assert mine() == 1
    announce({**add, "type": "Remove", "target": f"{base}/c/cats/moderators"})
    assert mine() == 0
