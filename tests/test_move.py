"""Moving threads between local subforums."""

from conftest import csrf_of, register


def test_move_thread(make_client):
    from fedibbs.db import session_scope
    from fedibbs.models import ModLogEntry, Report, Subforum, Thread, User
    admin, mod, member = make_client(), make_client(), make_client()
    atok = register(admin, "mv_admin")
    mtok = register(mod, "mv_mod")
    utok = register(member, "mv_member")
    with session_scope() as db:
        db.query(User).filter_by(username="mv_admin", local=True).one().is_admin = True
    for name in ("mvfrom", "mvto"):
        admin.post("/new-subforum", data={"name": name, "title": name.upper(), "csrf": atok})
    admin.post("/f/mvfrom/mod/moderators", data={"target": "mv_mod", "csrf": atok})
    thread = member.post("/f/mvfrom/new", data={"title": "Wrong place", "body": "oops", "csrf": utok}).headers["location"]
    tid = int(thread.split("/")[-1])
    member.post(f"{thread}/reply", data={"body": "a reply that comes along", "csrf": utok})
    member2 = make_client()
    register(member2, "mv_member2")
    member2.post(f"{thread}/report", data={"reason": "wrong subforum", "csrf": csrf_of(member2.get('/').text)})

    # Members can't move; a moderator of only the source has nowhere to move it to.
    member.post(f"{thread}/move", data={"to": _sf_id("mvto"), "csrf": utok})
    assert "Wrong place" in member.get("/f/mvfrom").text
    assert "Move thread" not in mod.get(thread).text
    mod.post(f"{thread}/move", data={"to": _sf_id("mvto"), "csrf": mtok})
    assert "Wrong place" in member.get("/f/mvfrom").text

    # An admin (moderator of both) moves it; replies and reports come along.
    assert "Move thread" in admin.get(thread).text
    admin.post(f"{thread}/move", data={"to": _sf_id("mvto"), "reason": "belongs there", "csrf": atok})
    assert "Wrong place" not in member.get("/f/mvfrom").text
    assert "Wrong place" in member.get("/f/mvto").text
    page = member.get(thread).text
    assert "MVTO" in page and "a reply that comes along" in page
    with session_scope() as db:
        sf_to = db.query(Subforum).filter_by(name="mvto", local=True).one()
        assert db.get(Thread, tid).subforum_id == sf_to.id
        assert {r.subforum_id for r in db.query(Report).filter_by(thread_id=tid)} == {sf_to.id}
        assert db.query(ModLogEntry).filter_by(action="move_thread").count() == 2
        for r in db.query(Report).filter_by(thread_id=tid):
            r.status = "dismissed"   # leave no open reports behind


def _sf_id(name):
    from fedibbs.db import session_scope
    from fedibbs.models import Subforum
    with session_scope() as db:
        return db.query(Subforum).filter_by(name=name, local=True).one().id
