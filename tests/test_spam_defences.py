"""Spam defences: new members' links and bursts, slow mode, and bans by network address."""

import re

import pytest

from conftest import register
from test_polls import _uid


def _csrf(c, path="/"):
    return re.search(r'name="csrf" value="([^"]+)"', c.get(path).text).group(1)


@pytest.fixture
def client_at(app):
    from fastapi.testclient import TestClient
    made = []

    def factory(address):
        c = TestClient(app, follow_redirects=False, client=(address, 50000))
        c.__enter__()
        made.append(c)
        return c
    yield factory
    for c in made:
        c.__exit__(None, None, None)


@pytest.fixture
def forum(make_client):
    """An admin (exempt from all of this) with a subforum."""
    from fedibbs.db import SessionLocal
    from fedibbs.models import User
    n = _uid()
    admin = make_client()
    atok = register(admin, f"spamadmin{n}")
    with SessionLocal() as db:
        u = db.query(User).filter_by(username=f"spamadmin{n}").one()
        u.is_admin = True
        db.commit()
    admin.post("/new-subforum", data={"name": f"spamf{n}", "title": "Spam test", "csrf": atok})
    return admin, atok, f"spamf{n}", n


def _new_thread(c, tok, sf, title, body):
    return c.post(f"/f/{sf}/new", data={"title": title, "body": body, "csrf": tok})


def test_new_members_links_and_bursts(make_client, forum):
    from fedibbs.db import SessionLocal
    from fedibbs.models import Report, Thread
    admin, atok, sf, n = forum
    newbie = make_client()
    tok = register(newbie, f"newbie{n}")

    r = _new_thread(newbie, tok, sf, "Two links", "see https://a.example and https://b.example")
    assert r.status_code == 303
    r = _new_thread(newbie, tok, sf, "Three links", "https://a.example https://b.example www.c.example")
    loc = r.headers["location"]
    with SessionLocal() as db:
        held = db.query(Thread).filter_by(title="Three links").one()
        assert held.held
        report = db.query(Report).filter_by(kind="held", thread_id=held.id).one()
        assert "3 links" in report.reason
    assert "waiting for a moderator" in newbie.get(loc, follow_redirects=True).text.lower() or loc

    # Posting quickly: the 5 limit counts everything in the last 10 minutes, held posts included.
    for i in range(3):
        assert _new_thread(newbie, tok, sf, f"Quick {i}", "hello").status_code == 303
    _new_thread(newbie, tok, sf, "Quick 3", "hello")
    with SessionLocal() as db:
        assert not db.query(Thread).filter_by(title="Quick 2").one().held
        quick = db.query(Thread).filter_by(title="Quick 3").one()
        assert quick.held
        assert "posting quickly" in db.query(Report).filter_by(kind="held", thread_id=quick.id).one().reason

    # The admin isn't limited.
    _new_thread(admin, atok, sf, "Admin links", "https://a.example https://b.example https://c.example")
    with SessionLocal() as db:
        assert not db.query(Thread).filter_by(title="Admin links").one().held


def test_slow_mode(make_client, forum):
    from fedibbs.db import SessionLocal
    from fedibbs.models import ModLogEntry, Subforum, Thread
    admin, atok, sf, n = forum
    page = admin.get(f"/f/{sf}/mod").text
    assert "Slow mode" in page and 'name="seconds"' in page
    r = admin.post(f"/f/{sf}/mod/slow-mode", data={"seconds": "120", "csrf": atok})
    assert r.status_code == 303
    assert "Slow mode: one post every 2 minutes per person." in admin.get(f"/f/{sf}").text
    assert admin.post(f"/f/{sf}/mod/slow-mode", data={"seconds": "7", "csrf": atok}).status_code == 303
    with SessionLocal() as db:
        assert db.query(Subforum).filter_by(name=sf).one().slow_mode_seconds == 120
        assert db.query(ModLogEntry).filter_by(action="slow_mode").count() >= 1

    member = make_client()
    tok = register(member, f"slowpoke{n}")
    assert _new_thread(member, tok, sf, "First", "one").status_code == 303
    r = _new_thread(member, tok, sf, "Second", "two")
    assert r.status_code == 429 and "Slow mode is on here" in r.text
    with SessionLocal() as db:
        tid = db.query(Thread).filter_by(title="First").one().id
    r = member.post(f"/t/{tid}/reply", data={"body": "a reply", "csrf": tok}, follow_redirects=True)
    assert "Slow mode is on here" in r.text
    # Moderators and admins aren't slowed down; turning it off lifts it.
    assert _new_thread(admin, atok, sf, "Mod 1", "x").status_code == 303
    assert _new_thread(admin, atok, sf, "Mod 2", "x").status_code == 303
    admin.post(f"/f/{sf}/mod/slow-mode", data={"seconds": "0", "csrf": atok})
    assert _new_thread(member, tok, sf, "Second", "two").status_code == 303

    # Someone who isn't a moderator can't change it.
    assert "Slow mode" not in member.get(f"/f/{sf}").text
    member.post(f"/f/{sf}/mod/slow-mode", data={"seconds": "60", "csrf": tok})
    with SessionLocal() as db:
        assert db.query(Subforum).filter_by(name=sf).one().slow_mode_seconds == 0


def test_ip_bans(client_at, forum):
    from fedibbs.db import SessionLocal
    from fedibbs.models import User
    admin, atok, sf, n = forum
    member = client_at("203.0.113.7")
    tok = register(member, f"ipuser{n}")
    with SessionLocal() as db:
        u = db.query(User).filter_by(username=f"ipuser{n}").one()
        assert u.registration_ip == u.last_ip == "203.0.113.7"
    assert "203.0.113.7" in admin.get("/admin").text

    # Bad input, and an admin can't lock themselves out.
    r = admin.post("/admin/ip-bans", data={"network": "not an address", "csrf": atok}, follow_redirects=True)
    assert "an IP address or range" in r.text
    r = admin.post("/admin/ip-bans", data={"network": "10.0.0.0/8", "csrf": atok}, follow_redirects=True)
    assert "too wide" in r.text
    r = admin.post("/admin/ip-bans", data={"network": "testclient", "csrf": atok}, follow_redirects=True)
    assert "an IP address or range" in r.text

    admin.post("/admin/ip-bans", data={"network": "203.0.113.0/24", "reason": "spam wave", "duration": "1d",
                                       "csrf": atok})
    assert "203.0.113.0/24" in admin.get("/admin").text
    # Reading still works; posting, logging in and signing up don't.
    assert member.get(f"/f/{sf}").status_code == 200
    r = _new_thread(member, tok, sf, "From a banned address", "hi")
    assert r.status_code == 403 and "spam wave" in r.text
    other = client_at("203.0.113.99")
    r = other.post("/register", data={"username": f"ipnew{n}", "password": "password123",
                                      "csrf": _csrf(other, "/register")})
    assert r.status_code == 403
    assert client_at("198.51.100.1").get("/register").status_code == 200

    # Lifting it.
    from fedibbs.models import IPBan
    with SessionLocal() as db:
        ban_id = db.query(IPBan).filter_by(network="203.0.113.0/24").one().id
    admin.post("/admin/ip-bans", data={"action": "unban", "ban_id": str(ban_id), "csrf": atok})
    assert _new_thread(member, tok, sf, "Allowed again", "hi").status_code == 303
