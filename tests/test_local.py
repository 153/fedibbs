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


def _png(w=300, h=200, color=(200, 30, 30)):
    import io
    from PIL import Image
    buf = io.BytesIO()
    Image.new("RGB", (w, h), color).save(buf, "PNG")
    return buf.getvalue()


def test_live_preview(make_client):
    c = make_client()
    tok = register(c, "previewer")

    r = c.post("/preview", data={"body": "Hi **there**\n\n<script>alert(1)</script>", "csrf": tok})
    assert r.status_code == 200
    assert "<strong>there</strong>" in r.text and "<script" not in r.text
    assert c.post("/preview", data={"body": "   ", "csrf": tok}).text == ""

    # CSRF required; anonymous users are sent to log in.
    assert c.post("/preview", data={"body": "x"}).status_code == 403
    anon = make_client()
    anon_tok = csrf_of(anon.get("/login").text)
    assert anon.post("/preview", data={"body": "x", "csrf": anon_tok}).status_code == 303

    # Editors carry the preview hook; the script is allowed by the CSP.
    r = c.post("/new-subforum", data={"name": "previews", "title": "Previews", "csrf": tok})
    page = c.get("/f/previews/new")
    assert 'data-preview="body-preview"' in page.text and "/static/site.js" in page.text
    assert "script-src 'self'" in page.headers["content-security-policy"]


def test_avatar_upload_display_federate_remove(make_client):
    c = make_client()
    tok = register(c, "picuser")

    r = c.post("/settings/avatar", data={"csrf": tok}, files={"avatar": ("me.png", _png(), "image/png")})
    assert r.status_code == 303
    profile = c.get("/u/picuser").text
    m = re.search(r'src="(/avatars/\d+\.png)"', profile)
    assert m, "avatar not shown on profile"

    img = c.get(m.group(1))
    assert img.headers["content-type"] == "image/png" and "immutable" in img.headers["cache-control"]
    import io
    from PIL import Image
    assert Image.open(io.BytesIO(img.content)).size == (128, 128)

    person = c.get("/u/picuser", headers=AP).json()
    assert person["icon"]["url"] == "http://testserver" + m.group(1)

    # Replacing deletes the old image.
    c.post("/settings/avatar", data={"csrf": tok}, files={"avatar": ("b.png", _png(color=(0, 0, 255)), "image/png")})
    assert c.get(m.group(1)).status_code == 404

    # Non-images are rejected with a message, and nothing changes.
    r = c.post("/settings/avatar", data={"csrf": tok}, files={"avatar": ("x.png", b"not an image", "image/png")})
    assert r.status_code == 303
    assert "readable image" in c.get("/settings").text

    r = c.post("/settings/avatar", data={"csrf": tok, "action": "remove"})
    assert r.status_code == 303
    assert "/avatars/" not in c.get("/u/picuser").text
    assert "icon" not in c.get("/u/picuser", headers=AP).json()


def test_remote_actor_icon_parsing():
    from fedibbs.ap.fetch import _image_url
    assert _image_url({"type": "Image", "url": "https://x.example/a.png"}) == "https://x.example/a.png"
    assert _image_url([{"type": "Image", "url": "https://x.example/b.png"}]) == "https://x.example/b.png"
    assert _image_url({"url": {"type": "Link", "href": "https://x.example/c.png"}}) == "https://x.example/c.png"
    assert _image_url("javascript:alert(1)") is None
    assert _image_url(None) is None


def test_old_database_gets_new_columns(tmp_path):
    import sqlite3
    from sqlalchemy import create_engine, inspect
    import fedibbs.db as dbmod

    path = tmp_path / "old.db"
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE users (id INTEGER PRIMARY KEY, username VARCHAR(64))")
    con.commit()
    con.close()

    old_engine = dbmod.engine
    dbmod.engine = create_engine(f"sqlite:///{path}")
    try:
        dbmod._add_missing_columns()
        cols = {c["name"] for c in inspect(dbmod.engine).get_columns("users")}
    finally:
        dbmod.engine.dispose()
        dbmod.engine = old_engine
    assert "avatar_url" in cols


def test_markdown_and_bbcode_rendering():
    from fedibbs.content import render
    md = render("~~gone~~ ||secret||\n\n> @alice\n> hi", "markdown")
    assert "<del>gone</del>" in md and '<span class="spoiler">secret</span>' in md
    assert 'class="quote-author"><a href="/u/alice"' in md and "wrote:" in md
    assert "<details" in render("::: spoiler Plot\nhidden\n:::", "markdown")

    bb = render("[b]b[/b] [s]s[/s] [quote=bob]q[/quote] [spoiler=T]x[/spoiler] [url=javascript:x]y[/url]", "bbcode")
    assert "<strong>b</strong>" in bb and "<del>s</del>" in bb
    assert '<a href="/u/bob"' in bb and "<summary>T</summary>" in bb
    assert "javascript" not in bb
    assert "&lt;script&gt;" in render("<script>alert(1)</script>", "bbcode")
    assert "<strong>" not in render("[code][b]x[/b][/code]", "bbcode")
    assert render("[b]open", "bbcode") == "[b]open"


def test_bbcode_posts_quotes_and_guide(make_client):
    c = make_client()
    tok = register(c, "bbuser")
    c.post("/new-subforum", data={"name": "bb", "title": "BB", "csrf": tok})

    r = c.post("/f/bb/new", data={"title": "T", "body": "[b]hello[/b] world", "format": "bbcode", "csrf": tok})
    tid = _thread_id(r)
    page = c.get(f"/t/{tid}").text
    assert "<strong>hello</strong>" in page
    # The last-used syntax is remembered.
    assert 'value="bbcode" checked' in page

    # Federation: BBCode posts don't claim a Markdown source.
    obj = c.get(f"/t/{tid}", headers=AP).json()
    assert "source" not in obj and "<strong>hello</strong>" in obj["content"]

    # Quoting the OP in the same syntax reuses its source...
    q = c.get(f"/t/{tid}/quote", params={"which": "op", "format": "bbcode"}).text
    assert q == "[quote=bbuser]\n[b]hello[/b] world\n[/quote]\n\n"
    # ...and in the other syntax quotes its plain text.
    q = c.get(f"/t/{tid}/quote", params={"which": "op", "format": "markdown"}).text
    assert q == "> @bbuser\n> hello world\n\n"
    # Without JS, ?quote= pre-fills the reply box.
    assert "[quote=bbuser]" in c.get(f"/t/{tid}", params={"quote": "op"}).text

    r = c.post(f"/t/{tid}/reply",
               data={"body": "> @bbuser\n> hi\n\nyes ~~no~~", "format": "markdown", "csrf": tok})
    page = c.get(r.headers["location"]).text
    assert "<del>no</del>" in page and "wrote:" in page
    pid = int(re.search(r'data-quote="(\d+)"', page).group(1))
    q = c.get(f"/t/{tid}/quote", params={"which": str(pid), "format": "markdown"}).text
    assert q.startswith("> @bbuser\n> > @bbuser")
    assert c.get(f"/t/{tid}/quote", params={"which": "99999"}).status_code == 404

    # Edit keeps the post's own syntax selected.
    assert 'value="bbcode" checked' in c.get(f"/t/{tid}/edit").text

    # Preview honours the selected syntax.
    r = c.post("/preview", data={"body": "[b]x[/b]", "format": "bbcode", "csrf": tok})
    assert "<strong>x</strong>" in r.text

    guide = c.get("/help/formatting")
    assert guide.status_code == 200
    assert 'id="markdown"' in guide.text and 'id="bbcode"' in guide.text and "<del>" in guide.text
