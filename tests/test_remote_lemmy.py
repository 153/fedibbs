"""Activities shaped the way Lemmy sends them (0.19 and 1.0), fed straight to the inbox.

The remote users and community are created in the database, so nothing is fetched."""

import json

import pytest

L = "https://lemmy.example"
PUBLIC = "https://www.w3.org/ns/activitystreams#Public"
_n = 0


def _id(kind):
    global _n
    _n += 1
    return f"{L}/activities/{kind}/{_n}"


@pytest.fixture
def lemmy(make_client):
    """A Lemmy community (main) with a post and a comment by `alpha`, followed by a local user."""
    from fedibbs import services
    from fedibbs.db import SessionLocal
    from fedibbs.models import Subforum, Subscription, User, utcnow
    make_client()   # starts the app, which creates the database
    db = SessionLocal()
    stamp = str(_id("x").rsplit("/", 1)[1])
    users = {}
    for name in ("alpha", "mod", "admin"):
        u = User(username=f"{name}{stamp}", domain="lemmy.example", local=False, ap_id=f"{L}/u/{name}{stamp}",
                 inbox=f"{L}/u/{name}{stamp}/inbox", fetched_at=utcnow())
        db.add(u)
        users[name] = u
    group = Subforum(name=f"main{stamp}", domain="lemmy.example", local=False, ap_id=f"{L}/c/main{stamp}",
                     inbox=f"{L}/c/main{stamp}/inbox", fetched_at=utcnow())
    db.add(group)
    db.flush()
    reader = services.register(db, f"reader{stamp}", "password123")
    db.add(Subscription(subforum_id=group.id, user_id=reader.id, accepted=True))
    db.commit()

    class Env:
        pass
    env = Env()
    env.db, env.group, env.stamp = db, group, stamp
    env.alpha, env.mod, env.admin = users["alpha"], users["mod"], users["admin"]
    env.post_id, env.comment_id = f"{L}/post/{stamp}", f"{L}/comment/{stamp}"

    def send(act, signer=None):
        from fedibbs.ap import inbox
        signer = signer or (group if act["actor"] == group.ap_id else db.query(User).filter_by(ap_id=act["actor"]).one())
        inbox.handle(db, json.loads(json.dumps(act)), signer)

    def announce(inner):
        send({"type": "Announce", "id": _id("announce"), "actor": group.ap_id, "to": [PUBLIC],
              "cc": [f"{group.ap_id}/followers"], "object": inner})

    env.send, env.announce = send, announce
    announce({"type": "Create", "id": _id("create"), "actor": env.alpha.ap_id, "to": [PUBLIC], "cc": [group.ap_id],
              "audience": group.ap_id,
              "object": {"type": "Page", "id": env.post_id, "attributedTo": env.alpha.ap_id, "to": [group.ap_id, PUBLIC],
                         "audience": group.ap_id, "name": "A Lemmy post", "content": "<p>post</p>",
                         "mediaType": "text/html", "published": "2026-01-01T00:00:00Z"}})
    announce({"type": "Create", "id": _id("create"), "actor": env.alpha.ap_id, "to": [PUBLIC], "cc": [group.ap_id],
              "audience": group.ap_id,
              "object": {"type": "Note", "id": env.comment_id, "attributedTo": env.alpha.ap_id, "to": [PUBLIC],
                         "cc": [group.ap_id], "audience": group.ap_id, "inReplyTo": env.post_id,
                         "content": "<p>comment</p>", "mediaType": "text/html", "published": "2026-01-01T00:01:00Z"}})
    yield env
    db.close()


def _items(env):
    from fedibbs.models import Post, Thread
    env.db.expire_all()
    t = env.db.query(Thread).filter_by(ap_id=env.post_id).one()
    p = env.db.query(Post).filter_by(ap_id=env.comment_id).one()
    return t, p


def _block(env, *, target, actor, **extra):
    return {"type": "Block", "id": _id("block"), "actor": actor.ap_id, "to": [PUBLIC], "cc": [target],
            "target": target, "object": env.alpha.ap_id, "summary": "spam", **extra}


def test_community_ban_end_time_both_spellings(lemmy):
    from fedibbs.models import SubforumBan
    lemmy.announce(_block(lemmy, target=lemmy.group.ap_id, actor=lemmy.mod, removeData=False,
                          expires="2099-01-01T00:00:00Z"))                     # Lemmy 0.18-0.19
    ban = lemmy.db.query(SubforumBan).filter_by(user_id=lemmy.alpha.id).one()
    assert ban.expires_at.year == 2099
    lemmy.announce(_block(lemmy, target=lemmy.group.ap_id, actor=lemmy.mod, removeData=False,
                          endTime="2098-01-01T00:00:00Z"))                     # Lemmy 1.0
    lemmy.db.expire_all()
    assert lemmy.db.query(SubforumBan).filter_by(user_id=lemmy.alpha.id).one().expires_at.year == 2098
    t, p = _items(lemmy)
    assert not t.deleted and not p.deleted


def test_community_ban_remove_data(lemmy):
    lemmy.announce(_block(lemmy, target=lemmy.group.ap_id, actor=lemmy.mod, removeData=True))
    t, p = _items(lemmy)
    assert t.deleted and p.deleted


def test_site_ban_from_home_server(lemmy):
    block = _block(lemmy, target=f"{L}/", actor=lemmy.admin, removeData=True, endTime="2099-01-01T00:00:00Z")
    lemmy.send(block)
    t, p = _items(lemmy)
    assert t.deleted and p.deleted
    assert lemmy.alpha.is_suspended and lemmy.alpha.suspended_until.year == 2099
    lemmy.send({"type": "Undo", "id": _id("undo"), "actor": lemmy.admin.ap_id, "to": [PUBLIC], "object": block})
    lemmy.db.expire_all()
    assert not lemmy.alpha.is_suspended


def test_site_ban_from_another_server(lemmy):
    """Another server's ban only removes content in that server's communities, and suspends no one."""
    from fedibbs.models import User, utcnow
    other = User(username=f"oadmin{lemmy.stamp}", domain="other.example", local=False,
                 ap_id=f"https://other.example/u/admin{lemmy.stamp}", fetched_at=utcnow())
    lemmy.db.add(other)
    lemmy.db.commit()
    lemmy.send(_block(lemmy, target="https://other.example/", actor=other, removeData=True))
    t, p = _items(lemmy)
    assert not t.deleted and not p.deleted and not lemmy.alpha.is_suspended
    # Someone can't ban from a server they're not on.
    lemmy.send(_block(lemmy, target=f"{L}/", actor=other, removeData=True))
    t, p = _items(lemmy)
    assert not t.deleted and not lemmy.alpha.is_suspended


def test_resolve_closes_our_report(lemmy, make_client):
    """Lemmy 1.0 sends Resolve when a moderator handles a report we sent."""
    from fedibbs import services
    from fedibbs.models import Report, User
    reader = lemmy.db.query(User).filter_by(username=f"reader{lemmy.stamp}").one()
    t, _ = _items(lemmy)
    report, _new = services.report_content(lemmy.db, reader, t, "spam")
    assert report.sent_to == "lemmy.example"
    flag = {"type": "Flag", "id": report.ap_id, "actor": reader.ap_id, "object": t.ap_id, "to": [lemmy.group.ap_id]}
    lemmy.send({"type": "Resolve", "id": _id("resolve"), "actor": lemmy.mod.ap_id, "to": [lemmy.group.ap_id],
                "object": flag})
    lemmy.db.expire_all()
    assert lemmy.db.get(Report, report.id).status == "resolved"


def test_outgoing_temporary_ban_has_both_spellings(make_client):
    from fedibbs import services
    from fedibbs.db import SessionLocal
    from fedibbs.models import Delivery, Subscription, User, utcnow
    make_client()
    db = SessionLocal()
    mod = services.register(db, "lemmyban_mod", "password123")
    sf = services.create_subforum(db, mod, "lemmyban", "Bans", "")
    far = User(username="banme", domain="lemmy.example", local=False, ap_id=f"{L}/u/banme",
               inbox=f"{L}/u/banme/inbox", fetched_at=utcnow())
    db.add(far)
    db.flush()
    db.add(Subscription(subforum_id=sf.id, user_id=far.id, accepted=True))
    db.commit()
    services.ban_user(db, mod, sf, far, "spam", duration=list(services.DURATIONS)[1])
    blocks = [json.loads(d.payload) for d in db.query(Delivery).all()]
    blocks = [a.get("object", a) for a in blocks]
    block = next(b for b in blocks if isinstance(b, dict) and b.get("type") == "Block" and b.get("object") == far.ap_id)
    assert block["expires"] == block["endTime"]
    db.close()


def test_nsfw_posts_are_marked(lemmy):
    from fedibbs.models import Thread
    post_id = f"{L}/post/nsfw{lemmy.stamp}"
    lemmy.announce({"type": "Create", "id": _id("create"), "actor": lemmy.alpha.ap_id, "to": [PUBLIC],
                    "cc": [lemmy.group.ap_id], "audience": lemmy.group.ap_id,
                    "object": {"type": "Page", "id": post_id, "attributedTo": lemmy.alpha.ap_id,
                               "to": [lemmy.group.ap_id, PUBLIC], "audience": lemmy.group.ap_id,
                               "name": "Spicy", "content": "<p>x</p>", "sensitive": True,
                               "published": "2026-01-02T00:00:00Z"}})
    lemmy.db.expire_all()
    assert lemmy.db.query(Thread).filter_by(ap_id=post_id).one().nsfw is True
    t, _ = _items(lemmy)
    assert t.nsfw is False


def test_an_admins_nsfw_decision_outlasts_updates(lemmy):
    from fedibbs import services
    from fedibbs.models import Thread, User
    post_id = f"{L}/post/mislabeled{lemmy.stamp}"

    def page(sensitive):
        return {"type": "Page", "id": post_id, "attributedTo": lemmy.alpha.ap_id,
                "to": [lemmy.group.ap_id, PUBLIC], "audience": lemmy.group.ap_id, "name": "Mislabeled",
                "content": "<p>x</p>", "sensitive": sensitive, "published": "2026-01-03T00:00:00Z"}

    lemmy.announce({"type": "Create", "id": _id("create"), "actor": lemmy.alpha.ap_id, "to": [PUBLIC],
                    "cc": [lemmy.group.ap_id], "audience": lemmy.group.ap_id, "object": page(True)})
    admin = services.register(lemmy.db, f"nsfwadmin{lemmy.stamp}", "password123")
    admin.is_admin = True
    lemmy.db.commit()
    thread = lemmy.db.query(Thread).filter_by(ap_id=post_id).one()
    services.set_thread_nsfw(lemmy.db, admin, thread, False)

    lemmy.announce({"type": "Update", "id": _id("update"), "actor": lemmy.alpha.ap_id, "to": [PUBLIC],
                    "cc": [lemmy.group.ap_id], "audience": lemmy.group.ap_id, "object": page(True)})
    lemmy.db.expire_all()
    thread = lemmy.db.query(Thread).filter_by(ap_id=post_id).one()
    assert thread.nsfw is False and thread.nsfw_admin == "off"
    services.set_thread_nsfw(lemmy.db, admin, thread, True)
    lemmy.announce({"type": "Update", "id": _id("update"), "actor": lemmy.alpha.ap_id, "to": [PUBLIC],
                    "cc": [lemmy.group.ap_id], "audience": lemmy.group.ap_id, "object": page(False)})
    lemmy.db.expire_all()
    assert lemmy.db.query(Thread).filter_by(ap_id=post_id).one().nsfw is True


def test_quoting_a_lemmy_comment_replies_to_it(lemmy, make_client):
    """Quoting a comment threads the reply under it on Lemmy, not under the post."""
    from conftest import register
    from fedibbs.ap.serialize import post_object
    from fedibbs.models import Post
    t, comment = _items(lemmy)
    c = make_client()
    register(c, f"quoter{lemmy.stamp}")
    page = c.get(f"/t/{t.id}?quote={comment.id}").text
    assert f'name="parent_id" value="{comment.id}"' in page
    tok = page.split('name="csrf" value="', 1)[1].split('"', 1)[0]
    r = c.post(f"/t/{t.id}/reply", data={"body": "> quoted\n\nagreed", "parent_id": comment.id, "csrf": tok})
    assert r.status_code == 303
    lemmy.db.expire_all()
    mine = lemmy.db.query(Post).filter_by(thread_id=t.id, local=True).one()
    assert post_object(mine)["inReplyTo"] == lemmy.comment_id
    # Quoting the opening post is a reply to the post itself.
    assert 'name="parent_id"' not in c.get(f"/t/{t.id}?quote=op").text
