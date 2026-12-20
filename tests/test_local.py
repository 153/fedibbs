"""Single-instance tests: forum features, moderation, AP serialization, signatures."""

import html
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


def test_markdown_and_bbcode_rendering():
    from fedibbs.content import render
    md = render("~~gone~~ ||secret||\n\n> @alice\n> hi", "markdown")
    assert "<del>gone</del>" in md and '<span class="spoiler">secret</span>' in md
    assert 'class="quote-author"><a href="http://testserver/u/alice"' in md and "wrote:" in md
    assert "<details" in render("::: spoiler Plot\nhidden\n:::", "markdown")

    bb = render("[b]b[/b] [s]s[/s] [quote=bob]q[/quote] [spoiler=T]x[/spoiler] [url=javascript:x]y[/url]", "bbcode")
    assert "<strong>b</strong>" in bb and "<del>s</del>" in bb
    assert '<a href="http://testserver/u/bob"' in bb and "<summary>T</summary>" in bb
    assert "javascript" not in bb
    assert "&lt;script&gt;" in render("<script>alert(1)</script>", "bbcode")
    assert "<strong>" not in render("[code][b]x[/b][/code]", "bbcode")
    assert render("[b]open", "bbcode") == "[b]open"


def test_markdown_is_commonmark():
    """Markdown follows CommonMark, as Lemmy and Mbin render it, so a post looks the same there."""
    from fedibbs.content import render
    flat = lambda html: re.sub(r"\s+", "", html)
    # Nested lists indented to the item's text: two spaces after "-", three after "1.".
    assert flat(render("- a\n  - b\n- c", "markdown")) == "<ul><li>a<ul><li>b</li></ul></li><li>c</li></ul>"
    assert flat(render("1. a\n   1. b\n2. c", "markdown")) == "<ol><li>a<ol><li>b</li></ol></li><li>c</li></ol>"
    # A list may start straight after a line of text.
    assert flat(render("Shopping:\n- milk", "markdown")) == "<p>Shopping:</p><ul><li>milk</li></ul>"
    # Formatting inside an inline spoiler; lone pipes and code are left alone.
    assert '<span class="spoiler">the <em>butler</em></span>' in render("||the *butler*||", "markdown")
    assert render("a || b", "markdown") == "<p>a || b</p>"
    assert render("`||x||`", "markdown") == "<p><code>||x||</code></p>"
    # Block spoilers: Markdown inside, the title escaped, "Spoiler" when there is none.
    sp = render("::: spoiler <b>End</b>\n**they** lived\n:::", "markdown")
    assert "<summary>&lt;b&gt;End&lt;/b&gt;</summary>" in sp and "<strong>they</strong>" in sp
    assert "<summary>Spoiler</summary>" in render("::: spoiler\nx\n:::", "markdown")
    # Enter is a line break; tables work.
    assert "<br>" in render("one\ntwo", "markdown")
    assert "<td>1</td>" in render("a | b\n--|--\n1 | 2", "markdown")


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
    assert "CommonMark" in guide.text and "<li>fruit\n<ul>" in guide.text


def _unread(client) -> int:
    m = re.search(r'class="badge">(\d+)<', client.get("/").text)
    return int(m.group(1)) if m else 0


def test_notifications_and_thread_subscriptions(make_client):
    owner, poster = make_client(), make_client()
    otok = register(owner, "nowner")
    ptok = register(poster, "nposter")
    owner.post("/new-subforum", data={"name": "notes", "title": "Notes", "csrf": otok})

    # Subscribing is off by default: the box is unchecked and nothing is subscribed.
    form = owner.get("/f/notes/new").text
    assert 'name="subscribe" value="true">' in form
    tid = _thread_id(owner.post("/f/notes/new", data={"title": "Plans", "body": "Ideas?", "csrf": otok}))
    assert "Subscribe to replies" in owner.get(f"/t/{tid}").text

    # A plain reply to an unsubscribed thread notifies nobody.
    poster.post(f"/t/{tid}/reply", data={"body": "plain reply", "csrf": ptok})
    assert _unread(owner) == 0

    # @mention -> mention notification, and the mention is a link.
    poster.post(f"/t/{tid}/reply", data={"body": "what do you think @nowner?", "csrf": ptok})
    assert _unread(owner) == 1
    page = owner.get("/notifications").text
    assert "mentioned you in" in page and "Plans" in page
    assert 'class="mention">@nowner</a>' in owner.get(f"/t/{tid}").text

    # Quoting (even with an @mention inside) -> one "quote" notification, not two.
    poster.post(f"/t/{tid}/reply", data={"body": "> @nowner\n> Ideas?\n\nyes @nowner", "csrf": ptok})
    assert _unread(owner) == 2
    assert "quoted you in" in owner.get("/notifications").text

    # Subscribe by ticking the box while replying; then every new reply notifies.
    owner.post(f"/t/{tid}/reply", data={"body": "my reply", "subscribe": "true", "csrf": otok})
    assert "Notify me of new replies" in owner.get(f"/t/{tid}").text
    assert 'name="subscribe" value="true" checked' in owner.get(f"/t/{tid}").text
    poster.post(f"/t/{tid}/reply", data={"body": "another plain reply", "csrf": ptok})
    assert _unread(owner) == 3
    assert "replied in" in owner.get("/notifications").text

    # Your own posts never notify you.
    owner.post(f"/t/{tid}/reply", data={"body": "talking to myself @nowner", "subscribe": "true", "csrf": otok})
    assert _unread(owner) == 3

    # Editing a post doesn't notify again.
    page = owner.get(f"/t/{tid}").text
    pid = re.findall(r'data-quote="(\d+)"', page)[2]
    poster.post(f"/p/{pid}/edit", data={"body": "> @nowner\n> Ideas?\n\nedited", "csrf": ptok})
    assert _unread(owner) == 3

    # Opening a notification marks it read and goes to the post.
    nid = re.search(r'href="/notifications/(\d+)"', owner.get("/notifications").text).group(1)
    r = owner.get(f"/notifications/{nid}")
    assert r.status_code == 303 and r.headers["location"].startswith("/p/")
    assert _unread(owner) == 2
    assert poster.get(f"/notifications/{nid}").status_code == 404   # not yours

    # Mark all as read.
    owner.post("/notifications/read-all", data={"csrf": otok})
    assert _unread(owner) == 0 and "Mark all as read" not in owner.get("/notifications").text

    # Unsubscribe with the button: replies stop notifying.
    owner.post(f"/t/{tid}/subscribe", data={"on": "false", "csrf": otok})
    poster.post(f"/t/{tid}/reply", data={"body": "nobody hears this", "csrf": ptok})
    assert _unread(owner) == 0

    # Notifications about deleted posts disappear.
    poster.post(f"/t/{tid}/reply", data={"body": "hey @nowner", "csrf": ptok})
    assert _unread(owner) == 1
    last = re.findall(r'id="p(\d+)"', poster.get(f"/t/{tid}").text)[-1]
    poster.post(f"/p/{last}/delete", data={"csrf": ptok})
    assert _unread(owner) == 0

    # Mention tags are published for federation.
    poster.post(f"/t/{tid}/reply", data={"body": "cc @nowner", "csrf": ptok})
    last = re.findall(r'id="p(\d+)"', poster.get(f"/t/{tid}").text)[-1]
    note = poster.get(f"/p/{last}", headers=AP).json()
    assert {"type": "Mention", "href": "http://testserver/u/nowner", "name": "@nowner"} in note["tag"]


def test_remote_content_notifies_local_users(make_client):
    from fedibbs import services
    from fedibbs.db import SessionLocal
    from fedibbs.models import Notification, Post, Thread, User

    c = make_client()
    tok = register(c, "rlocal")
    c.post("/new-subforum", data={"name": "rsf", "title": "R", "csrf": tok})
    tid = _thread_id(c.post("/f/rsf/new", data={"title": "T", "body": "x", "csrf": tok}))
    with SessionLocal() as db:
        remote = User(username="far", domain="far.example", local=False, ap_id="https://far.example/u/far")
        db.add(remote)
        db.flush()
        me = db.scalar(__import__("sqlalchemy").select(User).where(User.username == "rlocal"))
        # Mastodon-style mention link to our user, and a fedibbs quote header naming us with our domain.
        html = ('<p><span class="h-card"><a href="http://testserver/u/rlocal" class="u-url mention">@<span>rlocal'
                '</span></a></span> hi</p>')
        p1 = Post(thread_id=tid, author_id=remote.id, local=False, ap_id="https://far.example/p/1", content_html=html)
        quote = ('<blockquote><span class="quote-author"><a href="https://far.example/u/rlocal@testserver">'
                 'rlocal@testserver</a> wrote:</span>x</blockquote>')
        p2 = Post(thread_id=tid, author_id=remote.id, local=False, ap_id="https://far.example/p/2", content_html=quote)
        # A bare "rlocal" in a remote quote means *their* rlocal, not ours.
        other = ('<blockquote><span class="quote-author"><a href="https://far.example/u/rlocal">rlocal</a> wrote:'
                 '</span>x</blockquote>')
        p3 = Post(thread_id=tid, author_id=remote.id, local=False, ap_id="https://far.example/p/3", content_html=other)
        db.add_all([p1, p2, p3])
        db.flush()
        assert services.notify_for(db, p1, new=True) == 1
        assert services.notify_for(db, p2, new=True) == 1
        assert services.notify_for(db, p3, new=True) == 0
        kinds = sorted(n.kind for n in db.scalars(
            __import__("sqlalchemy").select(Notification).where(Notification.user_id == me.id)))
        assert kinds == ["mention", "quote"]
        db.rollback()


def test_timestamp_preference(make_client):
    c = make_client()
    tok = register(c, "clock")
    c.post("/new-subforum", data={"name": "clocks", "title": "Clock", "csrf": tok})
    tid = _thread_id(c.post("/f/clocks/new", data={"title": "Time", "body": "x", "csrf": tok}))

    assert "just now" in c.get(f"/t/{tid}").text
    assert 'value="relative" checked' in c.get("/settings").text

    c.post("/settings/display", data={"time_format": "absolute", "csrf": tok})
    page = c.get(f"/t/{tid}").text
    assert re.search(r">\d{4}-\d\d-\d\d \d\d:\d\d</time>", page)
    assert 'title="just now"' in page
    assert 'value="absolute" checked' in c.get("/settings").text

    c.post("/settings/display", data={"time_format": "relative", "csrf": tok})
    assert ">just now</time>" in c.get(f"/t/{tid}").text


def test_recent_activity_shows_only_local_subforums(make_client):
    from fedibbs.db import SessionLocal
    from fedibbs.models import Subforum, Thread, User

    c = make_client()
    tok = register(c, "homer")
    c.post("/new-subforum", data={"name": "hometown", "title": "Hometown", "csrf": tok})
    c.post("/f/hometown/new", data={"title": "Local news thread", "body": "x", "csrf": tok})
    with SessionLocal() as db:
        far = User(username="faraway", domain="away.example", local=False, ap_id="https://away.example/u/faraway")
        sf = Subforum(name="abroad", domain="away.example", local=False, ap_id="https://away.example/c/abroad",
                      title="Abroad")
        db.add_all([far, sf])
        db.flush()
        db.add(Thread(subforum_id=sf.id, author_id=far.id, local=False, title="Remote news thread",
                      ap_id="https://away.example/post/1"))
        db.commit()

    home = c.get("/").text
    assert "Local news thread" in home
    assert "Remote news thread" not in home


def test_change_url_rewrites_old_address():
    from sqlalchemy import select
    from fedibbs.db import SessionLocal, init_db
    from fedibbs.maintenance import MaintenanceError, change_url
    from fedibbs.models import Subforum, Thread, User

    init_db()
    old = "http://oldhost:8000"
    with SessionLocal() as db:
        u = User(username="olduser", domain="oldhost:8000", local=True, ap_id=f"{old}/u/olduser",
                 url=f"{old}/u/olduser", inbox=f"{old}/u/olduser/inbox", shared_inbox=f"{old}/inbox")
        sf = Subforum(name="oldgeneral", domain="oldhost:8000", local=True, ap_id=f"{old}/f/oldgeneral",
                      url=f"{old}/f/oldgeneral", inbox=f"{old}/f/oldgeneral/inbox",
                      followers_url=f"{old}/f/oldgeneral/followers", title="Old")
        far = User(username="stranger", domain="far.example", local=False, ap_id="https://far.example/u/stranger")
        db.add_all([u, sf, far])
        db.flush()
        t = Thread(subforum_id=sf.id, author_id=u.id, local=True, title="Old thread", ap_id=f"{old}/t/9001",
                   content_html=f'<p><a href="{old}/u/olduser" class="mention">@olduser</a> '
                                f'and <a href="http://oldhost:80001/x">not ours</a></p>')
        db.add(t)
        db.commit()
        ids = (u.id, sf.id, t.id, far.id)

    # Dry run reports but changes nothing.
    preview = change_url(old, dry_run=True)
    assert preview["subforums.domain"] == 1 and preview["users.domain"] == 1
    with SessionLocal() as db:
        assert db.get(Subforum, ids[1]).domain == "oldhost:8000"

    change_url(old)
    with SessionLocal() as db:
        u, sf, t, far = db.get(User, ids[0]), db.get(Subforum, ids[1]), db.get(Thread, ids[2]), db.get(User, ids[3])
        assert sf.domain == "testserver" and sf.ap_id == "http://testserver/f/oldgeneral"
        assert sf.followers_url == "http://testserver/f/oldgeneral/followers"
        assert u.domain == "testserver" and u.inbox == "http://testserver/u/olduser/inbox"
        assert u.shared_inbox == "http://testserver/inbox"
        assert t.ap_id == "http://testserver/t/9001"
        assert 'href="http://testserver/u/olduser"' in t.content_html
        assert "http://oldhost:80001/x" in t.content_html          # a different address is left alone
        assert far.ap_id == "https://far.example/u/stranger"       # remote users untouched

    # Running it again finds nothing; bad input is refused.
    assert change_url(old) == {}
    for bad in ("not a url", "http://testserver", "http://oldhost:8000/some/path"):
        try:
            change_url(bad)
            raise AssertionError(f"accepted {bad!r}")
        except MaintenanceError:
            pass


def test_signup_captcha(make_client, monkeypatch):
    from fedibbs import captcha
    from fedibbs.config import settings
    monkeypatch.setattr(settings, "captcha", True)

    c = make_client()

    def form():
        page = c.get("/register").text
        cid = re.search(r'src="/captcha/([^"]+)\.png"', page).group(1)
        return csrf_of(page), cid, captcha._pending[cid][0]

    tok, cid, answer = form()
    img = c.get(f"/captcha/{cid}.png")
    assert img.status_code == 200 and img.headers["content-type"] == "image/png"
    assert img.headers["cache-control"] == "no-store"
    assert answer not in c.cookies.get("fedibbs_session", "")      # the answer never goes to the browser

    data = {"username": "captchauser", "password": "password123", "csrf": tok}

    # Missing or wrong answers are refused, and that challenge is used up.
    r = c.post("/register", data={**data, "captcha": "WRONG"})
    assert r.status_code == 400 and "match the image" in r.text and 'value="captchauser"' in r.text
    assert c.get(f"/captcha/{cid}.png").status_code == 404
    tok, cid, answer = form()
    r = c.post("/register", data={**data, "csrf": tok})
    assert r.status_code == 400

    # Right answer (any case, stray spaces) signs you up.
    tok, cid, answer = form()
    r = c.post("/register", data={**data, "csrf": tok, "captcha": f" {answer.lower()} "})
    assert r.status_code == 303
    assert "Welcome, captchauser" in c.get("/").text

    # A solved challenge can't be replayed for another account.
    other = make_client()
    tok2 = csrf_of(other.get("/register").text)
    other.cookies.set("fedibbs_session", c.cookies.get("fedibbs_session"))
    r = other.post("/register", data={"username": "replayer", "password": "password123",
                                      "csrf": tok2, "captcha": answer})
    assert r.status_code in (400, 403)


def test_captcha_expiry_and_limits(monkeypatch):
    from fedibbs import captcha
    cid = captcha.new_challenge()
    answer = captcha._pending[cid][0]
    assert set(answer) <= set(captcha.ALPHABET) and len(answer) == captcha.LENGTH
    assert not set(answer) & set("01ILOQ8B")
    t = captcha.time.monotonic()
    monkeypatch.setattr(captcha.time, "monotonic", lambda: t + captcha.TTL_SECONDS + 1)
    assert captcha.image_png(cid) is None
    assert not captcha.check(cid, answer)                        # expired
    monkeypatch.undo()

    monkeypatch.setattr(captcha, "MAX_PENDING", 10)
    ids = [captcha.new_challenge() for _ in range(25)]
    assert len(captcha._pending) <= 10 and ids[-1] in captcha._pending and ids[0] not in captcha._pending
    assert not captcha.check(None, "x") and not captcha.check("nope", "x")


def test_atom_feeds(make_client):
    import xml.etree.ElementTree as ET
    A = "{http://www.w3.org/2005/Atom}"

    c = make_client()
    tok = register(c, "feeder")
    c.post("/new-subforum", data={"name": "feedsf", "title": "Feed & Co", "csrf": tok})
    first = _thread_id(c.post("/f/feedsf/new", data={"title": "First <thread>", "body": "Hello **world**",
                                                     "csrf": tok}))
    second = _thread_id(c.post("/f/feedsf/new", data={"title": "Second", "body": "bye\x01", "csrf": tok}))
    gone = _thread_id(c.post("/f/feedsf/new", data={"title": "Gone", "body": "x", "csrf": tok}))
    c.post(f"/t/{gone}/delete", data={"csrf": tok})

    # Subforum feed: newest threads first, deleted ones left out, valid XML.
    r = c.get("/f/feedsf/feed.atom")
    assert r.status_code == 200 and r.headers["content-type"].startswith("application/atom+xml")
    feed = ET.fromstring(r.content)
    assert feed.tag == A + "feed"
    assert feed.get("{http://www.w3.org/XML/1998/namespace}base") == "http://testserver/"
    assert feed.find(A + "title").text.startswith("Feed & Co")
    assert feed.find(A + "link[@rel='self']").get("href") == "http://testserver/f/feedsf/feed.atom"
    entries = feed.findall(A + "entry")
    assert [e.find(A + "title").text for e in entries] == ["Second", "First <thread>"]
    assert entries[1].find(A + "id").text == f"http://testserver/t/{first}"
    assert entries[1].find(A + "content").get("type") == "html"
    assert "<strong>world</strong>" in entries[1].find(A + "content").text
    assert entries[1].find(A + "author/" + A + "name").text == "feeder"
    assert "\x01" not in r.text

    # Readers polling an unchanged feed get 304.
    etag = r.headers["etag"]
    assert c.get("/f/feedsf/feed.atom", headers={"If-None-Match": etag}).status_code == 304

    # Thread feed: replies newest first, then the opening post; deleted replies left out.
    c.post(f"/t/{first}/reply", data={"body": "reply one", "csrf": tok})
    c.post(f"/t/{first}/reply", data={"body": "reply two", "csrf": tok})
    c.post(f"/t/{first}/reply", data={"body": "reply removed", "csrf": tok})
    removed = re.findall(r'id="p(\d+)"', c.get(f"/t/{first}").text)[-1]
    c.post(f"/p/{removed}/delete", data={"csrf": tok})
    r = c.get(f"/t/{first}/feed.atom")
    feed = ET.fromstring(r.content)
    contents = [e.find(A + "content").text for e in feed.findall(A + "entry")]
    assert "reply two" in contents[0] and "reply one" in contents[1] and "Hello" in contents[-1]
    assert not any("reply removed" in x for x in contents)
    assert feed.findall(A + "entry")[-1].find(A + "id").text == f"http://testserver/t/{first}"
    assert c.get(f"/t/{first}/feed.atom", headers={"If-None-Match": etag}).status_code == 200

    # The subforum feed changed too (no stale 304), deleted/unknown things are refused.
    assert c.get(f"/t/{gone}/feed.atom").status_code == 410
    assert c.get("/t/999999/feed.atom").status_code == 404
    assert c.get("/f/nosuchforum/feed.atom").status_code == 404

    # Pages advertise their feeds to feed readers and show a link.
    page = c.get("/f/feedsf").text
    assert '<link rel="alternate" type="application/atom+xml"' in page and 'href="/f/feedsf/feed.atom"' in page
    page = c.get(f"/t/{first}").text
    assert f'href="/t/{first}/feed.atom"' in page and "Atom feed" in page


def test_pagination_of_subforums_threads_and_profiles(make_client):
    c = make_client()
    tok = register(c, "pager")
    c.post("/new-subforum", data={"name": "pages", "title": "Pages", "csrf": tok})
    tids = [_thread_id(c.post("/f/pages/new", data={"title": f"Thread {i}", "body": "x", "csrf": tok}))
            for i in range(12)]

    # Subforum: 10 threads per page, most recent activity first.
    page1 = c.get("/f/pages").text
    assert page1.count('class="thread-row') == 10
    assert "Thread 11" in page1 and "Thread 1<" not in page1
    assert 'href="/f/pages?page=2"' in page1
    page2 = c.get("/f/pages?page=2").text
    assert page2.count('class="thread-row') == 2 and "Thread 0<" in page2
    assert c.get("/f/pages?page=99").text.count('class="thread-row') == 2   # clamped to the last page

    # Thread: 10 posts per page, the opening post being the first of page 1.
    tid = tids[0]
    replies = []
    for i in range(20):
        r = c.post(f"/t/{tid}/reply", data={"body": f"reply number {i}", "csrf": tok})
        replies.append(int(r.headers["location"].rsplit("#p", 1)[1]))
        expected_page = (i + 1) // 10 + 1
        assert r.headers["location"].startswith(f"/t/{tid}?page={expected_page}#")
    t1 = c.get(f"/t/{tid}").text
    assert 'id="op"' in t1 and t1.count('class="post"') + t1.count('class="post ') == 10
    assert "reply number 8<" in t1 and "reply number 9<" not in t1
    t2 = c.get(f"/t/{tid}?page=2").text
    assert 'id="op"' not in t2 and "reply number 9<" in t2 and "reply number 18<" in t2
    assert t2.count('<article class="post') == 10
    t3 = c.get(f"/t/{tid}?page=3").text
    assert t3.count('<article class="post') == 1 and "reply number 19<" in t3
    # Permalinks land on the right page.
    assert c.get(f"/p/{replies[8]}").headers["location"] == f"/t/{tid}?page=1#p{replies[8]}"
    assert c.get(f"/p/{replies[9]}").headers["location"] == f"/t/{tid}?page=2#p{replies[9]}"
    assert c.get(f"/p/{replies[19]}").headers["location"] == f"/t/{tid}?page=3#p{replies[19]}"

    # Profile: threads and replies together, newest first, 10 per page; deleted ones left out.
    c.post(f"/p/{replies[19]}/delete", data={"csrf": tok})
    c.post(f"/t/{tids[1]}/delete", data={"csrf": tok})
    prof = c.get("/u/pager").text
    assert "30 posts (11 threads)" in prof     # 12 threads + 20 replies - 2 deleted
    assert prof.count('class="activity-item') == 10
    assert prof.index("reply number 18") < prof.index("reply number 17")
    assert "reply number 19" not in prof
    last = c.get("/u/pager?page=3").text
    assert last.count('class="activity-item') == 10 and "Replied" not in last and "Thread 0<" in last
    assert c.get("/u/pager?page=9").headers["location"] == "/u/pager?page=3"


def test_signatures(make_client):
    c = make_client()
    tok = register(c, "signer")
    c.post("/new-subforum", data={"name": "sigs", "title": "Sigs", "csrf": tok})
    tid = _thread_id(c.post("/f/sigs/new", data={"title": "Hi", "body": "opening", "csrf": tok}))
    c.post(f"/t/{tid}/reply", data={"body": "a reply", "csrf": tok})

    r = c.post("/settings/signature", data={"body": "[b]Signed[/b], [url=https://example.com]site[/url]",
                                            "format": "bbcode", "csrf": tok})
    assert r.status_code == 303
    page = c.get(f"/t/{tid}").text
    assert page.count('<div class="signature content"><strong>Signed</strong>') == 2   # OP and reply
    settings_page = c.get("/settings").text
    assert "[b]Signed[/b]" in settings_page and 'value="bbcode" checked' in settings_page

    # Visitors see it too; profiles don't repeat it on every item.
    anon = make_client()
    assert "<strong>Signed</strong>" in anon.get(f"/t/{tid}").text
    assert "<strong>Signed</strong>" not in c.get("/u/signer").text

    # Script is stripped like in posts, and over-long signatures are refused without losing the draft.
    c.post("/settings/signature", data={"body": "<script>alert(1)</script>ok", "csrf": tok})
    assert "<script>alert" not in c.get(f"/t/{tid}").text
    r = c.post("/settings/signature", data={"body": "y" * 501, "csrf": tok})
    assert r.status_code == 400 and "at most 500" in r.text and "y" * 501 in r.text

    # Other servers get it from the profile (not baked into each post).
    assert "ok" not in json.dumps(c.get(f"/t/{tid}", headers=AP).json()).replace("opening", "")
    actor = c.get("/u/signer", headers=AP).json()
    # (In CommonMark a line starting with <script> is a raw HTML block, so "ok" gets no <p>.)
    assert actor["signature"].strip() == "ok"
    assert {"fedibbs": "https://github.com/153/fedibbs/ns#", "signature": "fedibbs:signature"}.items()         <= actor["@context"][2].items()

    c.post("/settings/signature", data={"body": "  ", "csrf": tok})
    assert 'class="signature' not in c.get(f"/t/{tid}").text
    assert "signature" not in c.get("/u/signer", headers=AP).json()


def test_bio_is_loaded_for_editing(make_client):
    from sqlalchemy import select, update

    from fedibbs.db import SessionLocal
    from fedibbs.models import User

    def box(page):
        return html.unescape(re.search(r'<textarea name="bio"[^>]*>(.*?)</textarea>', page, re.S).group(1))

    c = make_client()
    tok = register(c, "biographer")
    assert box(c.get("/settings").text) == ""
    bio = "I like **chess** & <tea>.\n\n- one\n- two"
    c.post("/settings", data={"display_name": "Bea", "bio": bio.replace("\n", "\r\n"), "csrf": tok})
    assert box(c.get("/settings").text) == bio
    assert "<strong>chess</strong>" in c.get("/u/biographer").text

    # A bio from before its source was kept is turned back into Markdown, and saving the form
    # without touching it leaves it alone.
    old = '<p>Old <em>bio</em>, <a href="https://example.com/">my site</a></p>'
    with SessionLocal() as db:
        db.execute(update(User).where(User.username == "biographer").values(bio=old, bio_source=None))
        db.commit()
    text = box(c.get("/settings").text)
    assert text == "Old *bio*, [my site](https://example.com/)"
    c.post("/settings", data={"display_name": "Beatrix", "bio": text, "csrf": tok})
    with SessionLocal() as db:
        user = db.scalar(select(User).where(User.username == "biographer"))
        assert (user.display_name, user.bio) == ("Beatrix", old)

    c.post("/settings", data={"display_name": "Beatrix", "bio": "", "csrf": tok})
    assert box(c.get("/settings").text) == ""
    assert "my site" not in c.get("/u/biographer").text


def test_html_to_markdown_round_trips():
    from fedibbs.content import html_to_markdown, render_markdown
    for source in ("plain", "a **b** *c* ~~d~~ `e_f*`", "one\n\ntwo", "line\\\nbreak", "soft\nbreak",
                   "## Head\n\ntext", "- a\n- b\n  - c\n- d", "1. a\n2. b", "> quoted\n>\n> more\n\nafter",
                   "```\nx = 1\n\n*y*\n```", "![alt](https://example.com/a.png)", "<https://example.com/a_b>",
                   "[x *y*](https://example.com)", "snake_case 2 \\* 3 \\<b>", "a\n\n---\n\nb",
                   "*a*\n**b**", "1\\. not a list", "\\# not a heading", "- a\n\n  - b\n\n- c"):
        rendered = render_markdown(source)
        again = render_markdown(html_to_markdown(rendered))
        assert re.sub(r"\s+", " ", again) == re.sub(r"\s+", " ", rendered), source


def test_remote_signature_parsing():
    from fedibbs.ap.fetch import _signature
    assert _signature('<p>hi <a href="https://x.example">site</a></p><script>bad()</script>') ==         '<p>hi <a href="https://x.example" rel="nofollow noopener noreferrer">site</a></p>'
    assert _signature("<img src=x onerror=alert(1)>") in (None, '<img src="x">')
    assert _signature(None) is None and _signature(42) is None and _signature("  ") is None
    assert _signature("x" * 5001) is None


def test_private_messages(make_client):
    alice, bob, carol = make_client(), make_client(), make_client()
    atok = register(alice, "pm_alice")
    btok = register(bob, "pm_bob")
    ctok = register(carol, "pm_carol")

    assert "Send a private message" in alice.get("/u/pm_bob").text
    assert "Send a private message" not in alice.get("/u/pm_alice").text
    assert make_client().get("/messages").status_code in (302, 303, 307)   # login required

    r = alice.post("/messages/pm_bob", data={"body": "Hi **Bob**", "csrf": atok})
    assert r.status_code == 303 and r.headers["location"].startswith("/messages/pm_bob#m")
    alice.post("/messages/pm_bob", data={"body": "[i]second[/i]", "format": "bbcode", "csrf": atok})

    # Bob sees an unread badge and the conversation; opening it marks it read.
    home = bob.get("/").text
    assert re.search(r'href="/messages"[^>]*aria-label="Private messages, 2 unread">.*?<span class="badge">2</span>', home, re.S)
    inbox = bob.get("/messages").text
    assert "pm_alice" in inbox and "2 new" in inbox and "second" in inbox
    convo = bob.get("/messages/pm_alice").text
    assert "<strong>Bob</strong>" in convo and "<em>second</em>" in convo
    assert '<span class="badge">' not in bob.get("/messages").text
    assert "· read" in alice.get("/messages/pm_bob").text

    bob.post("/messages/pm_alice", data={"body": "hello back", "csrf": btok})
    assert "You: hello back" in bob.get("/messages").text

    # Carol can't see their conversation; her own is empty.
    cc = carol.get("/messages/pm_alice").text
    assert "No messages with" in cc and "Bob</strong>" not in cc and "pm_bob" not in carol.get("/messages").text

    # Not to yourself, not empty, not to unknown users; CSRF required.
    assert alice.get("/messages/pm_alice").headers["location"] == "/messages"
    r = alice.post("/messages/pm_alice", data={"body": "me", "csrf": atok})
    assert r.status_code == 303 and "yourself" in alice.get("/messages").text
    alice.post("/messages/pm_bob", data={"body": "  ", "csrf": atok})
    assert "cannot be empty" in alice.get("/messages/pm_bob").text
    assert alice.post("/messages/nobody", data={"body": "x", "csrf": atok}).status_code == 404
    assert alice.post("/messages/pm_bob", data={"body": "x"}).status_code == 403
    assert alice.get("/messages?to=pm_carol").headers["location"] == "/messages/pm_carol"

    # Deleting hides it from one side only.
    alice.post("/messages/pm_bob/delete", data={"csrf": atok})
    assert 'href="/messages/pm_bob"' not in alice.get("/messages").text
    assert "hello back" in bob.get("/messages/pm_alice").text
    bob.post("/messages/pm_alice", data={"body": "are you there?", "csrf": btok})
    ac = alice.get("/messages/pm_bob").text
    assert "are you there?" in ac and "hello back" not in ac


def test_drafts_for_threads_replies_and_messages(make_client):
    c = make_client()
    tok = register(c, "drafter")
    friend = make_client()
    register(friend, "draftfriend")
    c.post("/new-subforum", data={"name": "drafts", "title": "Drafts", "csrf": tok})
    assert "You have a draft" not in c.get("/f/drafts/new").text
    assert 'Drafts <span class="count">' not in c.get("/").text

    # New thread: save, come back, load it.
    r = c.post("/f/drafts/new", data={"title": "Half done", "body": "To be **continued**", "action": "draft",
                                      "csrf": tok})
    assert r.status_code == 303 and r.headers["location"] == "/f/drafts/new?draft=1"
    loaded = c.get("/f/drafts/new?draft=1").text
    assert "editing your draft" in loaded and 'value="Half done"' in loaded and "To be **continued**" in loaded
    later = c.get("/f/drafts/new").text
    assert "You have a draft saved" in later and 'href="/f/drafts/new?draft=1"' in later
    assert "Half done" not in later        # not loaded until asked
    assert 'Drafts <span class="count">1</span>' in later
    listing = c.get("/drafts").text
    assert "New thread in Drafts" in listing and "Half done" in listing
    # Nothing to save -> error, no draft.
    r = c.post("/f/drafts/new", data={"title": "", "body": "  ", "action": "draft", "csrf": tok})
    assert r.status_code == 400 and "nothing to save" in r.text
    # Posting the thread removes the draft.
    tid = _thread_id(c.post("/f/drafts/new", data={"title": "Half done", "body": "Done now", "csrf": tok}))
    assert 'Drafts <span class="count">' not in c.get("/").text

    # Reply: saved, offered, loaded, discarded.
    r = c.post(f"/t/{tid}/reply", data={"body": "a reply in progress", "action": "draft", "format": "bbcode",
                                        "csrf": tok})
    assert r.headers["location"] == f"/t/{tid}?page=1&draft=1#reply"
    page = c.get(f"/t/{tid}").text
    assert "You have a draft saved" in page and "a reply in progress" not in page
    page = c.get(f"/t/{tid}?draft=1").text
    assert ">a reply in progress</textarea>" in page and 'value="bbcode" checked' in page
    r = c.post("/drafts/discard", data={"key": f"reply:{tid}", "next": f"/t/{tid}#reply", "csrf": tok})
    assert r.headers["location"] == f"/t/{tid}#reply"
    assert "You have a draft" not in c.get(f"/t/{tid}").text
    # Open redirects are refused.
    r = c.post("/drafts/discard", data={"key": "x", "next": "//evil.example", "csrf": tok})
    assert r.headers["location"] == "/drafts"

    # A reply that fails to post is kept as a draft rather than lost.
    r = c.post(f"/t/{tid}/reply", data={"body": "keep me", "csrf": tok},
               files={"attachment": ("evil.exe", b"MZ...", "application/octet-stream")})
    assert "draft=1" in r.headers["location"]
    assert ">keep me</textarea>" in c.get(r.headers["location"]).text

    # Private message drafts.
    r = c.post("/messages/draftfriend", data={"body": "Dear friend,", "action": "draft", "csrf": tok})
    assert r.headers["location"] == "/messages/draftfriend?draft=1#compose"
    assert ">Dear friend,</textarea>" in c.get("/messages/draftfriend?draft=1").text
    assert "Message to draftfriend" in c.get("/drafts").text
    c.post("/messages/draftfriend", data={"body": "Dear friend, hi", "csrf": tok})
    assert "Message to draftfriend" not in c.get("/drafts").text
    # Drafts are private to their owner.
    assert "keep me" not in friend.get("/drafts").text


def _jpeg_with_gps() -> bytes:
    import io
    from PIL import Image
    img = Image.new("RGB", (40, 30), (200, 30, 30))
    exif = Image.Exif()
    exif[0x010F] = "SpyCam"                       # camera make
    exif[0x8825] = {1: "N", 2: (51.0, 30.0, 0.0)}  # GPS info
    buf = io.BytesIO()
    img.save(buf, "JPEG", exif=exif)
    return buf.getvalue()


def test_post_attachments(make_client, monkeypatch):
    import io
    from PIL import Image
    from fedibbs.config import settings

    c = make_client()
    tok = register(c, "attacher")
    c.post("/new-subforum", data={"name": "files", "title": "Files", "csrf": tok})
    form = c.get("/f/files/new").text
    assert 'enctype="multipart/form-data"' in form and 'name="attachment"' in form
    assert "JPG, JPEG, PNG, GIF or WEBP, up to 2 MB" in form

    raw = _jpeg_with_gps()
    assert Image.open(io.BytesIO(raw)).getexif().get(0x8825)
    r = c.post("/f/files/new", data={"title": "Photo", "body": "look", "csrf": tok},
               files={"attachment": ("My Holiday!.JPG", raw, "image/jpeg")})
    assert r.status_code == 303, r.text
    tid = _thread_id(r)
    page = c.get(f"/t/{tid}").text
    m = re.search(r'<img src="(/uploads/(\d+)/My_Holiday\.jpg)"', page)
    assert m, page
    img = c.get(m.group(1))
    assert img.status_code == 200 and img.headers["content-type"] == "image/jpeg"
    assert "sandbox" in img.headers["content-security-policy"]
    exif = Image.open(io.BytesIO(img.content)).getexif()
    assert not exif.get(0x8825) and not exif.get(0x010F)      # metadata stripped
    assert c.get(f"/uploads/{m.group(2)}/other.jpg").headers["location"] == m.group(1)

    # Federated as an attachment.
    obj = c.get(f"/t/{tid}", headers=AP).json()
    assert obj["attachment"] == [{"type": "Image", "url": "http://testserver" + m.group(1),
                                  "mediaType": "image/jpeg", "name": "My_Holiday.jpg"}]
    # And in the Atom feed.
    assert "http://testserver" + m.group(1) in c.get("/f/files/feed.atom").text

    # A reply can be just an attachment; a PNG named .jpg keeps its real type.
    png = io.BytesIO()
    Image.new("RGBA", (5, 5)).save(png, "PNG")
    r = c.post(f"/t/{tid}/reply", data={"body": "", "csrf": tok},
               files={"attachment": ("pic.jpg", png.getvalue(), "image/jpeg")})
    assert "#p" in r.headers["location"], r.headers["location"]
    pid = int(r.headers["location"].rsplit("#p", 1)[1])
    reply_obj = c.get(f"/p/{pid}", headers=AP).json()
    assert reply_obj["attachment"][0]["mediaType"] == "image/png" and reply_obj["attachment"][0]["name"] == "pic.png"

    def refused(name, data, message):
        r = c.post("/f/files/new", data={"title": "Bad", "body": "x", "csrf": tok},
                   files={"attachment": (name, data, "application/octet-stream")})
        assert r.status_code == 400 and message in r.text, (name, r.text[-500:])
        assert 'value="Bad"' in r.text   # what they wrote is still there

    refused("virus.exe", b"MZ", "kind of file isn")
    refused("fake.png", b"<script>alert(1)</script>", "valid image")
    monkeypatch.setattr(settings, "upload_max_mb", 100 / (1024 * 1024))
    refused("big.jpg", raw, "too big")
    monkeypatch.setattr(settings, "upload_max_mb", 2)

    # Other types the admin allows are only ever downloads.
    monkeypatch.setattr(settings, "upload_types", ["jpg", "txt", "html"])
    for name in ("notes.txt", "page.html"):
        r = c.post(f"/t/{tid}/reply", data={"body": "file", "csrf": tok},
                   files={"attachment": (name, b"<script>alert(1)</script>", "text/html")})
        pid = int(r.headers["location"].rsplit("#p", 1)[1])
        url = c.get(f"/p/{pid}", headers=AP).json()["attachment"][0]["url"].replace("http://testserver", "")
        f = c.get(url)
        assert f.headers["content-disposition"].startswith("attachment;")
        assert not f.headers["content-type"].startswith("text/html")
        assert f'class="file" href="{url}"' in c.get(f"/p/{pid}", follow_redirects=True).text
    monkeypatch.setattr(settings, "upload_types", [])
    assert 'name="attachment"' not in c.get("/f/files/new").text
    monkeypatch.setattr(settings, "upload_types", ["jpg", "jpeg", "png", "gif", "webp"])

    # Editing: remove the attachment (the file goes too).
    form = c.get(f"/t/{tid}/edit").text
    att_id = re.search(r'name="remove_attachment" value="(\d+)"', form).group(1)
    c.post(f"/t/{tid}/edit", data={"title": "Photo", "body": "look", "remove_attachment": att_id, "csrf": tok})
    assert m.group(1) not in c.get(f"/t/{tid}").text
    assert c.get(m.group(1)).status_code == 404
    assert "attachment" not in c.get(f"/t/{tid}", headers=AP).json()


def test_remote_attachment_parsing():
    from fedibbs.ap.inbox import _attachments
    mastodon = {"attachment": [{"type": "Document", "mediaType": "image/png", "url": "https://m.example/a.png",
                                "name": "alt text"},
                               {"type": "Document", "mediaType": "image/jpeg", "url": "https://m.example/b.jpg"}]}
    assert _attachments(mastodon) == [("https://m.example/a.png", "image/png", "alt text"),
                                      ("https://m.example/b.jpg", "image/jpeg", None)]
    lemmy_link = {"attachment": [{"type": "Link", "href": "https://news.example/story"}]}
    assert _attachments(lemmy_link) == [("https://news.example/story", None, None)]
    assert _attachments({"attachment": [{"type": "Image", "url": "javascript:alert(1)"}]}) == []
    assert _attachments({"attachment": "nonsense"}) == []
    assert _attachments({"attachment": {"type": "Image", "url": [{"href": "https://x.example/i"}]}}) ==         [("https://x.example/i", "image/*", None)]


def test_youtube_embeds(make_client):
    from fedibbs.content import youtube_embed_url as yt
    base = "https://www.youtube-nocookie.com/embed/"
    assert yt('<a href="https://www.youtube.com/watch?v=dQw4w9WgXcQ">x</a>') == base + "dQw4w9WgXcQ"
    assert yt('<a href="https://www.youtube.com/watch?feature=share&amp;v=dQw4w9WgXcQ&amp;t=90">') == \
        base + "dQw4w9WgXcQ?start=90"
    assert yt("see https://youtu.be/dQw4w9WgXcQ?t=1m30s now") == base + "dQw4w9WgXcQ?start=90"
    assert yt("https://m.youtube.com/shorts/abcdefghijk") == base + "abcdefghijk"
    assert yt("https://www.youtube.com/watch?v=tooLongIdHere1") is None
    assert yt("https://notyoutube.com/watch?v=dQw4w9WgXcQ") is None
    assert yt("no video") is None and yt(None) is None

    c = make_client()
    tok = register(c, "tuber")
    c.post("/new-subforum", data={"name": "videos", "title": "Videos", "csrf": tok})
    tid = _thread_id(c.post("/f/videos/new", data={
        "title": "Two videos", "csrf": tok,
        "body": "First <https://youtu.be/aaaaaaaaaaa> then [second](https://www.youtube.com/watch?v=bbbbbbbbbbb)"}))
    r = c.get(f"/t/{tid}")
    assert r.text.count("<iframe") == 1 and base + "aaaaaaaaaaa" in r.text   # one per post: the first
    assert "frame-src https://www.youtube-nocookie.com" in r.headers["content-security-policy"]
    c.post(f"/t/{tid}/reply", data={"body": "[url]https://youtu.be/ccccccccccc[/url]", "format": "bbcode",
                                    "csrf": tok})
    assert base + "ccccccccccc" in c.get(f"/t/{tid}").text


def test_page_size_and_signature_settings(make_client, monkeypatch):
    from fedibbs import config
    from fedibbs.config import settings

    # Parsing: numbers are kept in range, junk is a clear error.
    monkeypatch.setenv("FEDIBBS_POSTS_PER_PAGE", "1")
    assert config.Settings().posts_per_page == 2
    monkeypatch.setenv("FEDIBBS_POSTS_PER_PAGE", "lots")
    try:
        config.Settings()
        raise AssertionError("should have refused")
    except SystemExit as e:
        assert "FEDIBBS_POSTS_PER_PAGE" in str(e) and "whole number" in str(e)
    monkeypatch.delenv("FEDIBBS_POSTS_PER_PAGE")
    fresh = config.Settings({})
    assert fresh.threads_per_page == 10 and fresh.signature_max_length == 500 and fresh.login_days == 0
    assert fresh.upload_max_bytes == 2 * 1024 * 1024

    monkeypatch.setattr(settings, "threads_per_page", 2)
    monkeypatch.setattr(settings, "posts_per_page", 3)
    monkeypatch.setattr(settings, "profile_posts_per_page", 4)
    c = make_client()
    tok = register(c, "sizer")
    c.post("/new-subforum", data={"name": "sizes", "title": "Sizes", "csrf": tok})
    tids = [_thread_id(c.post("/f/sizes/new", data={"title": f"T{i}", "body": "x", "csrf": tok})) for i in range(3)]
    assert c.get("/f/sizes").text.count('class="thread-row') == 2
    assert c.get("/f/sizes?page=2").text.count('class="thread-row') == 1
    for i in range(4):
        r = c.post(f"/t/{tids[0]}/reply", data={"body": f"r{i}", "csrf": tok})
    # 5 posts at 3 per page: OP + 2 replies, then 2 replies.
    assert r.headers["location"].startswith(f"/t/{tids[0]}?page=2#")
    assert c.get(f"/t/{tids[0]}").text.count('<article class="post') == 3
    assert c.get("/u/sizer").text.count('class="activity-item') == 4

    # Signature length limit, and turning signatures off.
    monkeypatch.setattr(settings, "signature_max_length", 10)
    assert "Up to 10 characters" in c.get("/settings").text
    r = c.post("/settings/signature", data={"body": "12345678901", "csrf": tok})
    assert r.status_code == 400 and "at most 10" in r.text
    c.post("/settings/signature", data={"body": "short sig", "csrf": tok})
    assert "short sig" in c.get(f"/t/{tids[0]}").text
    monkeypatch.setattr(settings, "signature_max_length", 0)
    assert 'id="signature"' not in c.get("/settings").text
    assert "short sig" not in c.get(f"/t/{tids[0]}").text
    assert "signature" not in c.get("/u/sizer", headers=AP).json()
    r = c.post("/settings/signature", data={"body": "again", "csrf": tok})
    assert r.status_code == 403


def _make_admin(client, username):
    from fedibbs.db import SessionLocal
    from fedibbs.models import User
    from sqlalchemy import select
    tok = register(client, username)
    with SessionLocal() as db:
        db.scalar(select(User).where(User.username == username)).is_admin = True
        db.commit()
    return tok


def test_config_file_editing_keeps_comments():
    import tomllib
    from fedibbs.config import updated_text
    original = '''# fedibbs configuration.
name = "Old # name"   # shown in the header
open_signups = true
upload_types = [
  "jpg",  # photos
  "png",
]
# threads_per_page = 99
port = 8000

[extra]
threads_per_page = 5
'''
    new = updated_text(original, {"name": 'New "quoted" name', "open_signups": False,
                                  "upload_types": ["gif"], "threads_per_page": 25})
    parsed = tomllib.loads(new)
    assert parsed["name"] == 'New "quoted" name' and parsed["open_signups"] is False
    assert parsed["upload_types"] == ["gif"] and parsed["threads_per_page"] == 25
    assert parsed["extra"]["threads_per_page"] == 5 and parsed["port"] == 8000   # others untouched
    assert "# shown in the header" in new and "# fedibbs configuration." in new
    assert "# threads_per_page = 99" in new                                     # comments untouched
    assert new.index("threads_per_page = 25") < new.index("[extra]")            # added at top level


def test_admin_settings_page(make_client, monkeypatch, tmp_path):
    import tomllib
    from fedibbs import config
    from fedibbs.config import settings

    path = tmp_path / "config.toml"
    path.write_text('# my settings\nname = "Test BBS"  # header name\nthreads_per_page = 10\n', encoding="utf-8")
    monkeypatch.setattr(config, "CONFIG_PATH", path)
    for opt in config.OPTIONS:                      # put everything back afterwards
        if opt.live:
            monkeypatch.setattr(settings, opt.attr, getattr(settings, opt.attr))

    anon, member, admin = make_client(), make_client(), make_client()
    atok = _make_admin(admin, "settingsadmin")
    mtok = register(member, "notadmin")
    with __import__("fedibbs.db", fromlist=["SessionLocal"]).SessionLocal() as db:   # not the first-user admin
        from fedibbs.models import User
        from sqlalchemy import select
        db.scalar(select(User).where(User.username == "notadmin")).is_admin = False
        db.commit()
    assert anon.get("/admin/settings").status_code == 303
    assert member.get("/admin/settings").status_code == 403
    assert member.post("/admin/settings", data={"csrf": mtok, "name": "Hacked"}).status_code == 403

    page = admin.get("/admin/settings").text
    assert "Site settings" in admin.get("/admin").text
    assert 'name="threads_per_page"' in page and 'name="login_days"' in page
    assert "set by FEDIBBS_CAPTCHA" in page                    # env vars win and are locked
    assert "test-secret" not in page                           # the secret is never shown
    assert "http://testserver" in page                         # server settings are listed read-only

    def form(**changes):
        data = {"csrf": atok}
        for opt in config.OPTIONS:
            if opt.live and not opt.from_env():
                value = getattr(settings, opt.attr)
                if opt.kind == "bool":
                    if value:
                        data[opt.key] = "true"
                else:
                    data[opt.key] = opt.display(value)
        for k, v in changes.items():
            if v is None:
                data.pop(k, None)
            else:
                data[k] = v
        return data

    r = admin.post("/admin/settings", data=form())
    assert r.status_code == 303 and "No changes" in admin.get("/admin/settings").text

    # Invalid values: nothing saved, errors shown next to the fields.
    r = admin.post("/admin/settings", data=form(threads_per_page="many", upload_types="jpg, ../evil", accent="red"))
    assert r.status_code == 400 and "must be a whole number" in r.text and "isn" in r.text
    assert "must be a colour" in r.text
    assert tomllib.loads(path.read_text(encoding="utf-8"))["threads_per_page"] == 10

    r = admin.post("/admin/settings", data=form(name="Renamed BBS", threads_per_page="3", open_signups=None,
                                                upload_types="png, .PDF", upload_max_mb="0.5", login_days="7",
                                                accent="#2D5FD3"))
    assert r.status_code == 303
    text = path.read_text(encoding="utf-8")
    saved = tomllib.loads(text)
    assert saved["name"] == "Renamed BBS" and saved["threads_per_page"] == 3 and saved["open_signups"] is False
    assert saved["upload_types"] == ["png", "pdf"] and saved["upload_max_mb"] == 0.5 and saved["login_days"] == 7
    assert saved["accent"] == "2d5fd3"
    assert "# my settings" in text and "# header name" in text
    # Applied immediately.
    assert settings.instance_name == "Renamed BBS" and settings.threads_per_page == 3
    home = anon.get("/").text
    assert "Renamed BBS" in home
    # The site's accent colours the pages, the logo and the tab icon.
    assert 'href="/icon/2d5fd3.svg"' in home and 'href="/site-accent/2d5fd3.css"' in home
    css = anon.get("/site-accent/2d5fd3.css")
    assert css.status_code == 200 and "--brand: #2d5fd3" in css.text and "[data-theme=terminal]" not in css.text
    svg = anon.get("/icon/2d5fd3.svg")
    assert svg.headers["content-type"].startswith("image/svg+xml") and 'stroke="#2d5fd3"' in svg.text
    for size in (32, 180):
        png = anon.get(f"/icon/2d5fd3-{size}.png")
        assert png.status_code == 200 and png.content[:4] == b"\x89PNG"
    assert anon.get("/icon/2d5fd3-64.png").status_code == 404 and anon.get("/icon/nothex.svg").status_code == 404
    assert anon.get("/favicon.ico").content[:4] == b"\x89PNG"
    r = anon.post("/register", data={"username": "late", "password": "password123",
                                     "csrf": csrf_of(anon.get("/login").text)})
    assert r.status_code == 403
    assert "Saved 7 settings" in admin.get("/admin/settings").text


def test_login_length_and_avatar_limit(make_client, monkeypatch):
    import io
    import time as real_time
    from types import SimpleNamespace
    from PIL import Image
    import fedibbs.app as app_module
    from fedibbs.config import settings

    c = make_client()
    tok = register(c, "staylogged")
    r = c.post("/settings/display", data={"time_format": "absolute", "csrf": tok})
    assert "Max-Age=315360000" in r.headers["set-cookie"]   # default: until logout (renewed on visits)
    # Two messages in a row both survive (the second used to be dropped).
    c.post("/settings/display", data={"time_format": "relative", "csrf": tok})
    assert c.get("/settings").text.count("Display settings saved.") == 2

    monkeypatch.setattr(settings, "login_days", 3)
    c.post("/settings/display", data={"time_format": "relative", "csrf": tok})
    assert "Max-Age=259200" in c.get("/").headers["set-cookie"]
    # Logged-in visits renew the cookie, at most once an hour.
    assert "set-cookie" not in c.get("/").headers
    later = real_time.time() + 3 * 3600
    monkeypatch.setattr(app_module, "time", SimpleNamespace(time=lambda: later))
    assert "Max-Age=259200" in c.get("/").headers["set-cookie"]
    assert "set-cookie" not in c.get("/").headers
    # Visitors who aren't logged in get no renewals.
    anon = make_client()
    anon.get("/")
    assert "set-cookie" not in anon.get("/").headers

    # Avatars use the upload limit.
    big = io.BytesIO()
    Image.new("RGB", (300, 300), (1, 2, 3)).save(big, "PNG")
    monkeypatch.setattr(settings, "upload_max_mb", 100 / (1024 * 1024))
    assert "up to 100 bytes" in c.get("/settings").text
    c.post("/settings/avatar", data={"csrf": tok}, files={"avatar": ("a.png", big.getvalue(), "image/png")})
    assert "too large (100 bytes maximum)" in c.get("/settings").text
    monkeypatch.setattr(settings, "upload_max_mb", 0)
    c.post("/settings/avatar", data={"csrf": tok}, files={"avatar": ("a.png", big.getvalue(), "image/png")})
    assert "Uploads are turned off" in c.get("/settings").text


def test_thread_list_shows_last_replier(make_client):
    a, b = make_client(), make_client()
    ta = register(a, "starter")
    tb = register(b, "replier")
    a.post("/new-subforum", data={"name": "lastby", "title": "Last by", "csrf": ta})
    quiet = _thread_id(a.post("/f/lastby/new", data={"title": "No replies yet", "body": "x", "csrf": ta}))
    busy = _thread_id(a.post("/f/lastby/new", data={"title": "Busy thread", "body": "x", "csrf": ta}))
    a.post(f"/t/{busy}/reply", data={"body": "first", "csrf": ta})
    r = b.post(f"/t/{busy}/reply", data={"body": "second", "csrf": tb})
    last_id = int(r.headers["location"].rsplit("#p", 1)[1])

    def row(page, tid):
        m = re.search(rf'<li class="thread-row[^"]*">\s*(?:<input[^>]*>\s*)?<div class="main">\s*<a class="title" href="/t/{tid}".*?</li>',
                      page, re.S)
        assert m, tid
        return m.group(0)

    page = a.get("/f/lastby").text
    busy_row = row(page, busy)
    assert 'class="meta last-reply"' in busy_row and 'href="/u/replier"' in busy_row
    assert f'href="/p/{last_id}"' in busy_row
    assert "last-reply" not in row(page, quiet) and "active" in row(page, quiet)
    # Search lists matching posts (see test_search.py), not thread rows.
    assert f'href="/t/{busy}"' in a.get("/search?q=Busy").text

    # Deleting the newest reply falls back to the one before it.
    b.post(f"/p/{last_id}/delete", data={"csrf": tb})
    busy_row = row(a.get("/f/lastby").text, busy)
    assert 'href="/u/replier"' not in busy_row and 'href="/u/starter"' in busy_row.split("stats", 1)[1]


def _post_id_with(page: str, text: str) -> int:
    m = re.search(rf'id="p(\d+)">(?:(?!<article).)*?{re.escape(text)}', page, re.S)
    assert m, text
    return int(m.group(1))


def _likes_under_avatar(article: str) -> int:
    return int(re.search(r"<dt>Likes</dt><dd>(\d+)</dd>", article).group(1))


def test_likes(make_client):
    from datetime import datetime, timezone

    a, b, anon = make_client(), make_client(), make_client()
    ta = register(a, "author")
    tb = register(b, "fan")
    a.post("/new-subforum", data={"name": "likes", "title": "Likes", "csrf": ta})
    tid = _thread_id(a.post("/f/likes/new", data={"title": "Like me", "body": "opening", "csrf": ta}))
    a.post(f"/t/{tid}/reply", data={"body": "a reply by author", "csrf": ta})
    b.post(f"/t/{tid}/reply", data={"body": "a reply by fan", "csrf": tb})
    page = a.get(f"/t/{tid}").text
    author_reply, fan_reply = _post_id_with(page, "a reply by author"), _post_id_with(page, "a reply by fan")

    # Registration date and a zero like count under every avatar.
    today = datetime.now(timezone.utc)
    assert f"<dt>Joined</dt><dd><time" in page and f"{today:%b} {today.day}, {today.year}" in page
    assert page.count("<dt>Likes</dt><dd>0</dd>") == 3
    # Post counts under the avatar match the profile: the author has a thread and a reply.
    assert page.count("<dt>Posts</dt><dd>2</dd>") == 2 and page.count("<dt>Posts</dt><dd>1</dd>") == 1

    # You can like other people's posts, not your own.
    assert 'action="/p/%d/like"' % fan_reply in page and 'action="/p/%d/like"' % author_reply not in page
    r = a.post(f"/p/{author_reply}/like", data={"csrf": ta}, follow_redirects=True)
    assert "can&#39;t like your own posts" in r.text or "can't like your own posts" in r.text

    assert b.post(f"/t/{tid}/like", data={"csrf": tb}).headers["location"] == f"/t/{tid}#op"
    assert b.post(f"/p/{author_reply}/like", data={"csrf": tb}).headers["location"] == f"/p/{author_reply}"
    b.post(f"/p/{author_reply}/like", data={"csrf": tb})          # liking twice changes nothing
    a.post(f"/p/{fan_reply}/like", data={"csrf": ta})

    page = b.get(f"/t/{tid}").text
    op = page.split('id="op"', 1)[1].split("</article>", 1)[0]
    assert 'title="Liked by fan">1 like</span>' in op and 'class="like-btn liked"' in op
    assert _likes_under_avatar(op) == 2                          # the OP and a reply
    fan_article = page.split(f'id="p{fan_reply}"', 1)[1].split("</article>", 1)[0]
    assert _likes_under_avatar(fan_article) == 1 and "like-btn" not in fan_article
    assert "2 likes received" in anon.get("/u/author").text
    assert "1 like received" in anon.get("/u/fan").text

    # Logged-out visitors see counts but no buttons.
    page = anon.get(f"/t/{tid}").text
    assert "like-btn" not in page and page.count('class="like-count"') == 3

    # Unliking, and likes on deleted posts don't count.
    b.post(f"/t/{tid}/like", data={"on": "false", "csrf": tb})
    assert "1 like received" in anon.get("/u/author").text
    a.post(f"/p/{author_reply}/delete", data={"csrf": ta})
    assert "0 likes received" in anon.get("/u/author").text
    r = b.post(f"/p/{author_reply}/like", data={"on": "true", "csrf": tb}, follow_redirects=True)
    assert "That post was deleted" in r.text


def test_remote_actor_joined_date():
    from fedibbs.ap.fetch import _published
    assert _published("2023-04-05T06:07:08Z").isoformat() == "2023-04-05T06:07:08"
    assert _published("2023-04-05T08:07:08+02:00").isoformat() == "2023-04-05T06:07:08"
    assert _published("2999-01-01T00:00:00Z") is None and _published("soon") is None and _published(5) is None


def test_comment_backfill_from_lemmy(make_client, monkeypatch):
    from sqlalchemy import select
    from fedibbs.ap import comments, inbox
    from fedibbs.db import SessionLocal
    from fedibbs.models import Notification, Post, Subforum, Thread, User

    c = make_client()
    tok = register(c, "reader")
    lemmy = "https://lemmy.example"
    with SessionLocal() as db:
        sf = Subforum(name="news", domain="lemmy.example", local=False, ap_id=f"{lemmy}/c/news", title="News")
        op = User(username="op", domain="lemmy.example", local=False, ap_id=f"{lemmy}/u/op")
        db.add_all([sf, op])
        db.flush()
        thread = Thread(subforum_id=sf.id, author_id=op.id, local=False, ap_id=f"{lemmy}/post/7", title="Old news")
        db.add(thread)
        db.commit()
        tid, sf_id = thread.id, sf.id
    # The reader subscribes to the thread, which would normally notify them of new replies.
    c.post(f"/t/{tid}/subscribe", data={"on": "true", "csrf": tok})

    def note(ap_id, author, reply_to, text):
        return {"type": "Note", "id": ap_id, "attributedTo": author, "inReplyTo": reply_to,
                "audience": f"{lemmy}/c/news", "content": f"<p>{text}</p>", "published": "2026-12-01T10:00:00Z"}

    objects = {
        f"{lemmy}/post/7": {"type": "Page", "id": f"{lemmy}/post/7", "attributedTo": f"{lemmy}/u/op", "name": "Old news"},
        f"{lemmy}/comment/1": note(f"{lemmy}/comment/1", f"{lemmy}/u/alice", f"{lemmy}/post/7", "first comment"),
        "https://other.example/comment/2": note("https://other.example/comment/2", "https://other.example/u/bob",
                                                f"{lemmy}/comment/1", "a reply from another server"),
        # Claims to be someone else's: must not be stored.
        f"{lemmy}/comment/4": note(f"{lemmy}/comment/4", "https://other.example/u/bob", f"{lemmy}/post/7", "forged"),
    }
    api_calls = []

    def fake_fetch(db, url):
        if url not in objects:
            raise inbox.FetchError("gone")
        return objects[url]

    def fake_api(db, url, params=None):
        api_calls.append((url, dict(params)))
        assert url == f"{lemmy}/api/v3/comment/list" and params["post_id"] == "7" and params["sort"] == "Old"
        views = [{"comment": {"ap_id": f"{lemmy}/comment/1"}},
                 {"comment": {"ap_id": "https://other.example/comment/2"}},
                 {"comment": {"ap_id": f"{lemmy}/comment/3", "deleted": True}},
                 {"comment": {"ap_id": f"{lemmy}/comment/4"}},
                 {"comment": {"ap_id": "http://testserver/p/999"}}]
        return {"comments": views if params["page"] == 1 else []}

    def fake_user(db, ap_id):
        user = db.scalar(select(User).where(User.ap_id == ap_id))
        if user is None:
            user = User(username=ap_id.rsplit("/", 1)[1], domain=ap_id.split("/")[2], local=False, ap_id=ap_id)
            db.add(user)
            db.flush()
        return user

    monkeypatch.setattr(comments, "fetch_json", fake_fetch)
    monkeypatch.setattr(comments, "fetch_api_json", fake_api)
    monkeypatch.setattr(comments, "get_user", fake_user)
    monkeypatch.setattr(inbox, "fetch_json", fake_fetch)
    monkeypatch.setattr(inbox, "get_user", fake_user)

    assert comments.backfill_comments(tid) == 2
    with SessionLocal() as db:
        posts = db.scalars(select(Post).where(Post.thread_id == tid).order_by(Post.id)).all()
        assert [p.ap_id for p in posts] == [f"{lemmy}/comment/1", "https://other.example/comment/2"]
        assert posts[1].parent_id == posts[0].id
        thread = db.get(Thread, tid)
        assert thread.reply_count == 2 and thread.replies_fetched_at is not None
        reader = db.scalar(select(User).where(User.username == "reader", User.local.is_(True)))
        assert db.scalar(select(Notification.id).where(Notification.user_id == reader.id)) is None   # no notices
        assert not comments.needs_backfill(thread)
    assert comments.backfill_comments(tid) == 0                         # nothing new the second time

    page = c.get(f"/t/{tid}").text
    assert "first comment" in page and "a reply from another server" in page and "forged" not in page

    # Opening a remote thread that hasn't been backfilled starts it in the background.
    started = []
    monkeypatch.setattr(comments, "start", lambda thread_id: started.append(thread_id) or True)
    with SessionLocal() as db:
        db.get(Thread, tid).replies_fetched_at = None
        db.commit()
    c.get(f"/t/{tid}")
    assert started == [tid]


def test_local_threads_list_their_replies(make_client):
    c = make_client()
    tok = register(c, "lister")
    c.post("/new-subforum", data={"name": "listed", "title": "Listed", "csrf": tok})
    tid = _thread_id(c.post("/f/listed/new", data={"title": "T", "body": "x", "csrf": tok}))
    ids = [int(c.post(f"/t/{tid}/reply", data={"body": f"r{i}", "csrf": tok}).headers["location"].rsplit("#p", 1)[1])
           for i in range(3)]
    c.post(f"/p/{ids[1]}/delete", data={"csrf": tok})
    page = c.get(f"/t/{tid}", headers=AP).json()
    assert page["replies"]["id"] == f"http://testserver/t/{tid}/replies"
    # written out, as Pleroma ignores a bare link; "items" even though they're in order, as it wants that
    assert page["replies"]["first"]["items"] == [f"http://testserver/p/{ids[0]}", f"http://testserver/p/{ids[2]}"]
    coll = c.get(f"/t/{tid}/replies", headers=AP).json()
    assert coll["type"] == "OrderedCollection"
    assert coll["orderedItems"] == [f"http://testserver/p/{ids[0]}", f"http://testserver/p/{ids[2]}"]
