"""User groups: badges, and subforums limited to some groups (who starts threads, replies, reads)."""

from conftest import register
from test_polls import _uid
from test_subforum_nesting import _admin, _new_sf


def _group_id(name):
    from fedibbs.db import SessionLocal
    from fedibbs.models import UserGroup
    with SessionLocal() as db:
        return db.query(UserGroup).filter_by(name=name).one().id


def test_groups_badges_and_posting_rules(make_client):
    n = _uid()
    a = make_client()
    tok = _admin(a, f"groupadmin{n}")
    m, o = make_client(), make_client()
    mtok = register(m, f"member{n}")
    otok = register(o, f"outsider{n}")
    # Only admins manage groups.
    assert o.get("/admin/groups").status_code == 403
    a.post("/admin/groups", data={"action": "create", "name": f"Regulars {n}", "colour": "green",
                                  "show_badge": "true", "csrf": tok})
    a.post("/admin/groups", data={"action": "create", "name": f"regulars {n}", "csrf": tok})
    assert "already a group called" in a.get("/admin/groups").text
    gid = _group_id(f"Regulars {n}")
    a.post(f"/admin/groups/{gid}/members", data={"action": "add", "names": f"member{n}, @nobody{n}", "csrf": tok})
    page = a.get(f"/admin/groups/{gid}").text
    assert f"Added member{n}." in page and f"No local user called @nobody{n}." in page
    # The badge shows on their profile and posts.
    badge = f'<span class="group-badge c-green">Regulars {n}</span>'
    assert badge in make_client().get(f"/u/member{n}").text
    _new_sf(a, tok, f"club{n}")
    r = m.post(f"/f/club{n}/new", data={"title": "Hello", "body": "x", "csrf": mtok})
    tid = int(r.headers["location"].rsplit("/", 1)[1])
    assert badge in make_client().get(f"/t/{tid}").text
    # Limit starting threads to the group: members and moderators can, others can't.
    a.post(f"/f/club{n}/mod/groups", data={"kind": "post", "group_id": [gid], "csrf": tok})
    r = o.post(f"/f/club{n}/new", data={"title": "Me too", "body": "x", "csrf": otok})
    assert r.status_code == 403 and f"Only members of Regulars {n} can start threads here." in r.text
    assert m.post(f"/f/club{n}/new", data={"title": "Again", "body": "x", "csrf": mtok}).status_code == 303
    assert a.post(f"/f/club{n}/new", data={"title": "Mod", "body": "x", "csrf": tok}).status_code == 303
    # Replies are still open to everyone until limited too.
    assert o.post(f"/t/{tid}/reply", data={"body": "hi", "csrf": otok}).status_code == 303
    a.post(f"/f/club{n}/mod/groups", data={"kind": "reply", "group_id": [gid], "csrf": tok})
    o.post(f"/t/{tid}/reply", data={"body": "hi again", "csrf": otok})
    assert "hi again" not in make_client().get(f"/t/{tid}").text
    # Hiding the badge, removing a member, deleting the group (which lifts the limits).
    a.post("/admin/groups", data={"action": "update", "group_id": str(gid), "name": f"Regulars {n}",
                                  "colour": "green", "csrf": tok})
    assert badge not in make_client().get(f"/u/member{n}").text
    from fedibbs.db import SessionLocal
    from fedibbs.models import User
    with SessionLocal() as db:
        mid = db.query(User).filter_by(username=f"member{n}", local=True).one().id
    a.post(f"/admin/groups/{gid}/members", data={"action": "remove", "user_id": str(mid), "csrf": tok})
    assert m.post(f"/f/club{n}/new", data={"title": "Out", "body": "x", "csrf": mtok}).status_code == 403
    a.post("/admin/groups", data={"action": "delete", "group_id": str(gid), "csrf": tok})
    assert m.post(f"/f/club{n}/new", data={"title": "Open again", "body": "x", "csrf": mtok}).status_code == 303
