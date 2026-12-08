"""Bans and suspensions that end by themselves, and silencing."""

from datetime import timedelta

from conftest import csrf_of, register


def _admin(make_client, name):
    from fedibbs.db import session_scope
    from fedibbs.models import User
    c = make_client()
    tok = register(c, name)
    with session_scope() as db:
        db.query(User).filter_by(username=name, local=True).one().is_admin = True
    return c, tok


def _uid(name):
    from fedibbs.db import session_scope
    from fedibbs.models import User
    with session_scope() as db:
        return db.query(User).filter_by(username=name, local=True).one().id


def _age(model, **fields):
    """Move a row's end time into the past, as if the time had passed."""
    from fedibbs.db import session_scope
    from fedibbs.models import utcnow
    with session_scope() as db:
        row = db.query(model).filter_by(**fields).one()
        for attr in ("expires_at", "suspended_until", "silenced_until"):
            if getattr(row, attr, None) is not None:
                setattr(row, attr, utcnow() - timedelta(minutes=1))


def test_temporary_subforum_ban(make_client):
    from fedibbs.models import SubforumBan
    mod, mtok = _admin(make_client, "tb_mod")
    member = make_client()
    utok = register(member, "tb_member")
    mod.post("/new-subforum", data={"name": "tbforum", "title": "Temp bans", "csrf": mtok})

    r = mod.post("/f/tbforum/mod/ban", data={"target": "tb_member", "reason": "cool off", "duration": "3d",
                                             "csrf": mtok})
    assert "for 3 days" in mod.get(r.headers["location"]).text
    panel = mod.get("/f/tbforum/mod").text
    assert "cool off" in panel and "<time" in panel.split("cool off", 1)[1].split("</tr>", 1)[0]
    assert "until" in mod.get("/modlog").text     # the modlog says how long
    assert member.post("/f/tbforum/new", data={"title": "x", "body": "y", "csrf": utok}).status_code == 403
    assert mod.post("/f/tbforum/mod/ban", data={"target": "tb_member", "duration": "forever",
                                                "csrf": mtok}).status_code == 303   # unknown length: refused
    assert "Unknown duration" in mod.get("/f/tbforum/mod").text

    _age(SubforumBan, user_id=_uid("tb_member"))
    assert "ended" in mod.get("/f/tbforum/mod").text
    assert member.post("/f/tbforum/new", data={"title": "Back", "body": "again", "csrf": utok}).status_code == 303

    # Banning again (until lifted) reuses the row.
    mod.post("/f/tbforum/mod/ban", data={"target": "tb_member", "csrf": mtok})
    assert member.post("/f/tbforum/new", data={"title": "x", "body": "y", "csrf": utok}).status_code == 403


def test_temporary_suspension(make_client):
    from fedibbs.models import User
    admin, atok = _admin(make_client, "ts_admin")
    member = make_client()
    register(member, "ts_member")
    uid = _uid("ts_member")
    admin.post(f"/admin/users/{uid}", data={"action": "suspend", "duration": "1w", "reason": "spam", "csrf": atok})
    assert "Suspended" in admin.get("/admin", params={"q": "ts_member"}).text
    login = make_client()
    tok = csrf_of(login.get("/login").text)
    assert login.post("/login", data={"username": "ts_member", "password": "password123",
                                      "csrf": tok}).status_code == 403
    _age(User, id=uid)
    assert login.post("/login", data={"username": "ts_member", "password": "password123",
                                      "csrf": tok}).status_code == 303


def test_silence(make_client):
    from fedibbs.models import User
    admin, atok = _admin(make_client, "si_admin")
    member = make_client()
    utok = register(member, "si_member")
    other = make_client()
    register(other, "si_other")
    admin.post("/new-subforum", data={"name": "siforum", "title": "Silence", "csrf": atok})
    thread = admin.post("/f/siforum/new", data={"title": "Hi", "body": "x", "csrf": atok}).headers["location"]
    uid = _uid("si_member")

    admin.post(f"/admin/users/{uid}", data={"action": "silence", "duration": "1d", "csrf": atok})
    page = member.get(thread).text                            # can still read
    assert "Your account is silenced until" in page
    r = member.post(f"{thread}/reply", data={"body": "hello", "csrf": utok})
    assert "silenced" in member.get(r.headers["location"]).text and "<p>hello</p>" not in admin.get(thread).text
    assert member.post("/f/siforum/new", data={"title": "a", "body": "b", "csrf": utok}).status_code == 403
    member.post("/messages/si_other", data={"body": "psst", "csrf": utok})
    assert "psst" not in other.get("/messages/si_member").text
    assert "Silenced" in member.get("/u/si_member").text

    _age(User, id=uid)
    member.post(f"{thread}/reply", data={"body": "hello again", "csrf": utok})
    assert "<p>hello again</p>" in admin.get(thread).text

    # Until lifted, then lifted.
    admin.post(f"/admin/users/{uid}", data={"action": "silence", "csrf": atok})
    member.post(f"{thread}/reply", data={"body": "no", "csrf": utok})
    assert "<p>no</p>" not in admin.get(thread).text
    admin.post(f"/admin/users/{uid}", data={"action": "unsilence", "csrf": atok})
    member.post(f"{thread}/reply", data={"body": "yes", "csrf": utok})
    assert "<p>yes</p>" in admin.get(thread).text


def test_federated_temporary_ban():
    """A Block with `expires` (as Lemmy sends temporary bans) is stored as a ban that ends."""
    from fedibbs.ap import inbox
    from fedibbs.db import session_scope
    from fedibbs.models import Subforum, SubforumBan, User
    with session_scope() as db:
        group = Subforum(name="lemmyc", domain="lemmy.example", local=False, ap_id="https://lemmy.example/c/lemmyc",
                         title="Lemmy C")
        target = User(username="tb_fed", domain="testserver", local=True, ap_id="http://testserver/u/tb_fed")
        db.add_all([group, target])
        db.flush()
        inbox._apply_ban(db, group, {"object": target.ap_id, "expires": "2099-01-01T00:00:00Z",
                                     "summary": "temp"}, True)
        db.flush()
        ban = db.query(SubforumBan).filter_by(user_id=target.id).one()
        assert ban.expires_at.year == 2099 and ban.active
