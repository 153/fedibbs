"""Subforums kept on this server: readable by everyone here, by members, or by some groups only."""

import json

from conftest import register
from test_polls import _uid, remote  # noqa: F401  (remote is a fixture)
from test_subforum_nesting import _admin, _new_sf, _sf


def _make(a, tok, name, visibility, groups=()):
    data = {"name": name, "title": name.title(), "description": "", "visibility": visibility, "csrf": tok}
    if groups:
        data["read_group_id"] = [str(g) for g in groups]
    r = a.post("/new-subforum", data=data)
    assert r.status_code == 303, r.text
    return _sf(name)


def _thread(c, tok, sf, title, body="x"):
    r = c.post(f"/f/{sf}/new", data={"title": title, "body": body, "csrf": tok})
    assert r.status_code == 303, r.text
    return int(r.headers["location"].rsplit("/", 1)[1])


def test_reading_levels(make_client, monkeypatch):
    from fedibbs.ap import outbound
    from fedibbs.db import SessionLocal
    from fedibbs.models import UserGroup
    sent = []
    monkeypatch.setattr(outbound, "enqueue", lambda db, act, signer, inboxes: sent.append(act) or 0)
    n = _uid()
    a = make_client()
    tok = _admin(a, f"privadmin{n}")
    staffer, member = make_client(), make_client()
    stok = register(staffer, f"staffer{n}")
    mtok = register(member, f"plain{n}")
    a.post("/admin/groups", data={"action": "create", "name": f"Staff {n}", "csrf": tok})
    with SessionLocal() as db:
        gid = db.query(UserGroup).filter_by(name=f"Staff {n}").one().id
    a.post(f"/admin/groups/{gid}/members", data={"action": "add", "names": f"staffer{n}", "csrf": tok})
    # Only admins choose who reads a subforum.
    r = member.post("/new-subforum", data={"name": f"sneaky{n}", "visibility": "members", "csrf": mtok})
    assert r.status_code == 400
    here = _make(a, tok, f"here{n}", "local")
    members = _make(a, tok, f"members{n}", "members")
    staff = _make(a, tok, f"staff{n}", "groups", [gid])
    assert here.visibility == "local" and staff.visibility == "groups"
    t_here = _thread(member, mtok, here.name, f"Local talk {n}", "findme")
    t_members = _thread(member, mtok, members.name, f"Members talk {n}", "findme")
    t_staff = _thread(staffer, stok, staff.name, f"Staff talk {n}", f"findme @plain{n}")
    assert member.post(f"/f/{staff.name}/new", data={"title": "x", "body": "x", "csrf": mtok}).status_code == 404
    assert not sent                                         # nothing went to other servers

    guest = make_client()
    home = guest.get("/").text
    assert f"/f/{here.name}" in home and f"/f/{members.name}\"" not in home and f"/f/{staff.name}" not in home
    assert f"Members talk {n}" not in home and f"Staff talk {n}" not in home and f"Local talk {n}" in home
    assert guest.get(f"/f/{here.name}").status_code == 200
    r = guest.get(f"/f/{members.name}")
    assert r.status_code == 303 and r.headers["location"].startswith("/login?next=")
    assert guest.get(f"/f/{staff.name}").status_code == 404
    for c, readable in ((guest, {t_here}), (member, {t_here, t_members}), (staffer, {t_here, t_members, t_staff}),
                        (a, {t_here, t_members, t_staff})):
        for t in (t_here, t_members, t_staff):
            assert (c.get(f"/t/{t}").status_code == 200) == (t in readable), (t, readable)
        found = c.get("/search", params={"q": "findme"}).text
        for t in (t_here, t_members, t_staff):
            assert (f'href="/t/{t}' in found) == (t in readable), ("search", t)
    # Feeds are for everyone, so members-only and group subforums have none.
    assert guest.get(f"/f/{here.name}/feed.atom").status_code == 200
    assert guest.get(f"/f/{members.name}/feed.atom").status_code == 403
    assert guest.get(f"/t/{t_staff}/feed.atom").status_code == 404
    # The mention in the staff thread doesn't reach someone who can't read it.
    assert f"Staff talk {n}" not in member.get("/notifications").text
    # Profiles don't list what the viewer can't read.
    profile = member.get(f"/u/staffer{n}").text
    assert f"Staff talk {n}" not in profile and f"Staff talk {n}" in a.get(f"/u/staffer{n}").text
    # None of them exist for other servers.
    for sf in (here, members, staff):
        assert guest.get("/.well-known/webfinger", params={"resource": f"acct:{sf.name}@testserver"}).status_code == 404
        assert guest.get(f"/f/{sf.name}/outbox").status_code == 404
    ap = {"Accept": "application/activity+json"}
    assert guest.get(f"/f/{here.name}", headers=ap).status_code == 404
    assert guest.get(f"/t/{t_here}", headers=ap).status_code == 404
    names = {s["name"] for s in json.loads(guest.get("/api/directory").text)["subforums"]}
    assert not names & {here.name, members.name, staff.name}
    # Back to public: it federates again.
    a.post(f"/f/{here.name}/mod/visibility", data={"visibility": "public", "csrf": tok})
    assert guest.get(f"/f/{here.name}", headers=ap).status_code == 200


def test_nesting_inherits_privacy(make_client):
    n = _uid()
    a = make_client()
    tok = _admin(a, f"nestpriv{n}")
    inner = make_client()
    itok = register(inner, f"insider{n}")
    members = _make(a, tok, f"club{n}", "members")
    assert _new_sf(a, tok, f"lounge{n}", members.id).status_code == 303
    from fedibbs import services
    from fedibbs.db import SessionLocal
    from fedibbs.models import Subforum
    with SessionLocal() as db:
        lounge = db.query(Subforum).filter_by(name=f"lounge{n}", local=True).one()
        assert lounge.visibility == "public" and not services.federates(lounge)
    t = _thread(inner, itok, f"lounge{n}", "Inside")
    guest = make_client()
    assert guest.get(f"/f/lounge{n}").status_code == 303 and guest.get(f"/t/{t}").status_code == 303
    assert inner.get(f"/t/{t}").status_code == 200
    assert guest.get(f"/f/lounge{n}", headers={"Accept": "application/activity+json"}).status_code == 404


def test_other_servers_cant_follow_or_post(make_client, remote):  # noqa: F811
    from fedibbs.models import Post, Subscription
    n = _uid()
    a = make_client()
    tok = _admin(a, f"fedpriv{n}")
    sf = _make(a, tok, f"quiet{n}", "local")
    t = _thread(a, tok, sf.name, "Shh")
    remote.send({"type": "Follow", "id": f"{remote.other.ap_id}#f{n}", "actor": remote.other.ap_id,
                 "object": sf.ap_id}, remote.other)
    assert remote.db.query(Subscription).filter_by(subforum_id=sf.id, user_id=remote.other.id).count() == 0
    note = {"id": f"https://other.example/c/{n}", "type": "Note", "attributedTo": remote.other.ap_id,
            "content": "<p>hello</p>", "inReplyTo": f"http://testserver/t/{t}", "to": ["https://www.w3.org/ns/activitystreams#Public"],
            "audience": sf.ap_id}
    import pytest
    from fedibbs.ap.inbox import InboxError
    with pytest.raises(InboxError, match="only on its own server"):
        remote.send({"type": "Create", "id": note["id"] + "/a", "actor": remote.other.ap_id, "object": note,
                     "to": note["to"]}, remote.other)
    remote.db.rollback()
    assert remote.db.query(Post).filter_by(thread_id=t).count() == 0
