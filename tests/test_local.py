"""Single-instance tests: forum features, moderation, AP serialization, signatures."""

import json
import re

from conftest import csrf_of, register

AP = {"Accept": "application/activity+json"}


def _thread_id(resp):
    m = re.match(r"/t/(\d+)", resp.headers["location"])
    assert m, resp.headers.get("location")
    return int(m.group(1))


def test_forum_flow_and_activitypub(make_client):
    alice = make_client()
    tok = register(alice, "alice")

    # First user becomes admin.
    assert "Admin" in alice.get("/").text

    r = alice.post("/new-subforum", data={"name": "general", "title": "General", "description": "Talk *here*",
                                          "csrf": tok})
    assert r.status_code == 303 and r.headers["location"] == "/f/general"

    r = alice.post("/f/general/new", data={"title": "Hello world", "body": "First **post**", "csrf": tok})
    assert r.status_code == 303
    tid = _thread_id(r)

    r = alice.post(f"/t/{tid}/reply", data={"body": "a reply", "csrf": tok})
    assert r.status_code == 303

    page = alice.get(f"/t/{tid}").text
    assert "<strong>post</strong>" in page and "a reply" in page

    # WebFinger for both users and subforums.
    wf = alice.get("/.well-known/webfinger", params={"resource": "acct:general@testserver"}).json()
    assert wf["links"][-1]["href"] == "http://testserver/f/general"
    wf = alice.get("/.well-known/webfinger", params={"resource": "acct:alice@testserver"}).json()
    assert wf["links"][-1]["href"] == "http://testserver/u/alice"

    group = alice.get("/f/general", headers=AP)
    assert group.headers["content-type"].startswith("application/activity+json")
    g = group.json()
    assert g["type"] == "Group" and "BEGIN PUBLIC KEY" in g["publicKey"]["publicKeyPem"]

    person = alice.get("/u/alice", headers=AP).json()
    assert person["type"] == "Person"

    page_obj = alice.get(f"/t/{tid}", headers=AP).json()
    assert page_obj["type"] == "Page" and page_obj["name"] == "Hello world"
    assert page_obj["audience"] == "http://testserver/f/general"

    outbox = alice.get("/f/general/outbox", headers=AP).json()
    assert outbox["orderedItems"][0]["object"]["object"]["id"] == page_obj["id"]

    mods = alice.get("/f/general/moderators").json()
    assert mods["orderedItems"] == ["http://testserver/u/alice"]

    ni = alice.get("/nodeinfo/2.1").json()
    assert ni["software"]["name"] == "fedibbs"


def test_csrf_required(make_client):
    c = make_client()
    register(c, "csrfuser")
    r = c.post("/new-subforum", data={"name": "nocsrf", "title": "x"})
    assert r.status_code == 403


def test_moderation(make_client):
    mod = make_client()
    mtok = register(mod, "moddy")
    mod.post("/new-subforum", data={"name": "modded", "title": "Modded", "csrf": mtok})

    user = make_client()
    utok = register(user, "rando")
    r = user.post("/f/modded/new", data={"title": "User thread", "body": "hi", "csrf": utok})
    tid = _thread_id(r)

    # Lock: normal users can no longer reply, mods can.
    mod.post(f"/t/{tid}/lock", data={"lock": "true", "csrf": mtok})
    r = user.post(f"/t/{tid}/reply", data={"body": "can I?", "csrf": utok})
    assert "locked" in user.get(f"/t/{tid}").text.lower()
    assert "can I?" not in user.get(f"/t/{tid}").text
    mod.post(f"/t/{tid}/reply", data={"body": "mod speaks", "csrf": mtok})
    assert "mod speaks" in user.get(f"/t/{tid}").text
    mod.post(f"/t/{tid}/lock", data={"lock": "false", "csrf": mtok})

    # Pin.
    mod.post(f"/t/{tid}/pin", data={"pin": "true", "csrf": mtok})
    featured = mod.get("/f/modded/featured").json()
    assert featured["totalItems"] == 1

    # Non-mods cannot lock.
    user.post(f"/t/{tid}/lock", data={"lock": "true", "csrf": utok})
    assert "Locked</span>" not in user.get(f"/t/{tid}").text

    # Ban: user can no longer post threads or replies.
    r = mod.post("/f/modded/mod/ban", data={"target": "rando", "reason": "spam", "csrf": mtok})
    assert r.status_code == 303
    r = user.post("/f/modded/new", data={"title": "again", "body": "x", "csrf": utok})
    assert r.status_code == 403
    r = user.post(f"/t/{tid}/reply", data={"body": "banned reply", "csrf": utok})
    assert "banned reply" not in mod.get(f"/t/{tid}").text

    # Mod deletes the thread; it shows in the modlog.
    mod.post(f"/t/{tid}/delete", data={"reason": "cleanup", "csrf": mtok})
    assert user.get(f"/t/{tid}").status_code == 410
    assert mod.get(f"/t/{tid}", headers=AP).json()["type"] == "Tombstone"
    log = mod.get("/modlog").text
    assert "cleanup" in log and "ban" in log

    # Unban.
    mod.post("/f/modded/mod/ban", data={"target": "rando", "action": "unban", "csrf": mtok})
    r = user.post("/f/modded/new", data={"title": "back", "body": "x", "csrf": utok})
    assert r.status_code == 303


def test_admin_domain_block_and_suspend(make_client):
    # The very first user in this test DB was 'alice' (admin) unless tests run alone.
    from fedibbs.db import SessionLocal
    from fedibbs.models import InstanceBlock, User
    from sqlalchemy import select

    admin = make_client()
    atok = register(admin, "boss")
    with SessionLocal() as db:
        u = db.scalar(select(User).where(User.username == "boss"))
        u.is_admin = True
        db.commit()
    victim = make_client()
    register(victim, "victim")

    admin.post("/admin/blocks", data={"domain": "evil.example", "reason": "spam", "csrf": atok})
    with SessionLocal() as db:
        assert db.scalar(select(InstanceBlock).where(InstanceBlock.domain == "evil.example"))
        vid = db.scalar(select(User.id).where(User.username == "victim"))

    admin.post(f"/admin/users/{vid}", data={"action": "suspend", "csrf": atok})
    with SessionLocal() as db:
        assert db.get(User, vid).is_suspended

    # Blocked domains are refused at the inbox before any signature work.
    r = admin.post("/inbox", content=json.dumps({"type": "Create", "actor": "https://evil.example/u/x"}))
    assert r.status_code == 403


def test_unsigned_inbox_rejected(make_client):
    c = make_client()
    r = c.post("/inbox", content=json.dumps({"type": "Follow", "id": "https://x.example/1",
                                             "actor": "http://testserver/u/nobody", "object": "x"}))
    assert r.status_code in (400, 401)


def test_signature_roundtrip():
    from starlette.datastructures import Headers

    from fedibbs.ap.signatures import SignatureError, sign_request, verify_request
    from fedibbs.security import generate_keypair

    priv, pub = generate_keypair()
    body = b'{"type":"Follow"}'
    hdrs = sign_request("POST", "https://a.example/inbox?x=1", "https://b.example/u/z#main-key", priv,
                        body=body, extra_headers={"Content-Type": "application/activity+json"})
    key_id = verify_request("POST", "/inbox?x=1", Headers(hdrs), body, lambda k, r: pub)
    assert key_id == "https://b.example/u/z#main-key"

    try:
        verify_request("POST", "/inbox?x=1", Headers(hdrs), body + b" ", lambda k, r: pub)
        raise AssertionError("tampered body accepted")
    except SignatureError:
        pass
    other_priv, other_pub = generate_keypair()
    try:
        verify_request("POST", "/inbox?x=1", Headers(hdrs), body, lambda k, r: other_pub)
        raise AssertionError("wrong key accepted")
    except SignatureError:
        pass


def test_markdown_is_sanitized():
    from fedibbs.content import render_markdown, sanitize_html

    assert "<script" not in render_markdown("<script>alert(1)</script>")
    out = sanitize_html('<p onclick="x">hi <a href="javascript:alert(1)">l</a></p>')
    assert "onclick" not in out and "javascript" not in out
