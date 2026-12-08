"""Changing passwords, admin-made reset links, and limits on wrong passwords."""

import re

from conftest import csrf_of, register


def _login(client, username, password):
    tok = csrf_of(client.get("/login").text)
    return client.post("/login", data={"username": username, "password": password, "csrf": tok})


def _logged_in(client) -> bool:
    return client.get("/settings").status_code == 200


def test_change_password_logs_out_other_sessions(make_client):
    a, other = make_client(), make_client()
    tok = register(a, "pwchange")
    assert _login(other, "pwchange", "password123").status_code == 303 and _logged_in(other)

    def change(current, new, confirm):
        return a.post("/settings/password", data={"current": current, "new": new, "confirm": confirm, "csrf": tok})

    assert change("wrong-password", "newpassword1", "newpassword1").status_code == 400
    assert change("password123", "newpassword1", "different11").status_code == 400
    assert change("password123", "short", "short").status_code == 400
    r = change("password123", "newpassword1", "newpassword1")
    assert r.status_code == 303
    assert _logged_in(a)            # this session stays logged in
    assert not _logged_in(other)    # the other one was logged out
    assert _login(make_client(), "pwchange", "password123").status_code == 400
    assert _login(make_client(), "pwchange", "newpassword1").status_code == 303


def _admin_and_user(make_client, admin_name, user_name):
    from fedibbs.db import session_scope
    from fedibbs.models import User
    admin, member = make_client(), make_client()
    admin_tok = register(admin, admin_name)
    register(member, user_name)
    with session_scope() as db:
        db.query(User).filter_by(username=admin_name, local=True).one().is_admin = True
        uid = db.query(User).filter_by(username=user_name, local=True).one().id
    return admin, admin_tok, member, uid


def _make_link(admin, admin_tok, uid) -> str:
    r = admin.post(f"/admin/users/{uid}/reset-link", data={"csrf": admin_tok})
    assert r.status_code == 200 and r.headers["cache-control"] == "no-store"
    m = re.search(r'value="(http://testserver/reset/[^"]+)"', r.text)
    assert m, r.text
    return m.group(1).removeprefix("http://testserver")


def test_admin_reset_link(make_client):
    admin, admin_tok, member, uid = _admin_and_user(make_client, "resetadmin", "forgetful")
    assert "Reset link" in admin.get("/admin").text

    # Only admins can make links.
    member_tok = csrf_of(member.get("/").text)
    assert member.post(f"/admin/users/{uid}/reset-link", data={"csrf": member_tok}).status_code == 403

    first = _make_link(admin, admin_tok, uid)
    path = _make_link(admin, admin_tok, uid)       # a new link cancels the first
    visitor = make_client()
    assert visitor.get(first).status_code == 404

    page = visitor.get(path)
    assert page.status_code == 200 and "forgetful" in page.text
    assert page.headers["referrer-policy"] == "no-referrer"
    tok = csrf_of(page.text)
    assert visitor.post(path, data={"new": "brandnew99", "confirm": "nope", "csrf": tok}).status_code == 400
    r = visitor.post(path, data={"new": "brandnew99", "confirm": "brandnew99", "csrf": tok})
    assert r.status_code == 303
    assert _logged_in(visitor)       # logged in as the user
    assert not _logged_in(member)    # their old session was logged out

    # The link works once.
    assert make_client().get(path).status_code == 404
    tok = csrf_of(visitor.get("/").text)   # logging in started a new session with a new token
    assert visitor.post(path, data={"new": "another999", "confirm": "another999", "csrf": tok}).status_code == 404
    assert _login(make_client(), "forgetful", "brandnew99").status_code == 303


def test_reset_links_expire_and_are_cancelled_by_a_password_change(make_client):
    from datetime import timedelta
    from fedibbs.db import session_scope
    from fedibbs.models import PasswordReset
    admin, admin_tok, member, uid = _admin_and_user(make_client, "resetadmin2", "expiring")

    path = _make_link(admin, admin_tok, uid)
    with session_scope() as db:
        reset = db.query(PasswordReset).filter_by(user_id=uid, used_at=None).one()
        assert path.split("/")[-1] not in reset.token_hash   # only a hash is stored
        reset.expires_at = reset.expires_at - timedelta(days=30)
    assert make_client().get(path).status_code == 404

    path = _make_link(admin, admin_tok, uid)
    member_tok = csrf_of(member.get("/settings").text)
    member.post("/settings/password", data={"current": "password123", "new": "changed123",
                                            "confirm": "changed123", "csrf": member_tok})
    assert make_client().get(path).status_code == 404


def test_reset_link_from_the_command_line(make_client, capsys):
    from fedibbs.cli import main
    register(make_client(), "clireset")
    assert main(["reset-link", "clireset"]) == 0
    link = re.search(r"http://testserver(/reset/\S+)", capsys.readouterr().out).group(1)
    assert make_client().get(link).status_code == 200
    assert main(["reset-link", "nobody_here"]) == 1


def test_wrong_passwords_are_limited(make_client):
    register(make_client(), "guessme")
    c = make_client()
    for _ in range(5):
        assert _login(c, "guessme", "wrong-guess").status_code == 400
    r = _login(c, "guessme", "password123")       # even the right password waits now
    assert r.status_code == 429 and "Try again in 15 minutes" in r.text
    assert int(r.headers["retry-after"]) > 0

    # Other accounts can still log in from the same address until it has failed 20 times in all.
    register(make_client(), "bystander")
    assert _login(c, "bystander", "password123").status_code == 303
    for i in range(15):
        assert _login(make_client(), f"nobody{i}", "x").status_code == 400
    assert _login(make_client(), "bystander", "password123").status_code == 429


def test_wrong_current_password_is_limited(make_client):
    c = make_client()
    tok = register(c, "pwguess")
    for _ in range(5):
        r = c.post("/settings/password", data={"current": "nope-nope", "new": "newpassword1",
                                               "confirm": "newpassword1", "csrf": tok})
        assert r.status_code == 400
    r = c.post("/settings/password", data={"current": "password123", "new": "newpassword1",
                                           "confirm": "newpassword1", "csrf": tok})
    assert r.status_code == 429
