"""The editor's helpers: smilies (and how other servers see them), @mention suggestions and automatic
drafts. Also migration 0024 (spam defences and account deletion)."""

import re
import sqlite3

from conftest import register
from test_migrations import use_db  # noqa: F401  (fixture)
from test_polls import _uid, remote  # noqa: F401  (remote is a fixture)

AP = {"Accept": "application/activity+json"}


def test_smilies_render_and_federate(make_client):
    from fedibbs.content import excerpt, html_to_text, render
    html = render("Hi :) and :lol: at 10:30 `:)` https://x.example/:P <3", "markdown")
    assert html.count('class="smilie"') == 3
    assert 'alt=":)"' in html and 'alt=":lol:"' in html and 'alt="&lt;3"' in html
    assert "10:30" in html and "<code>:)</code>" in html and "x.example/:P" in html
    assert html_to_text(html).startswith("Hi :) and :lol:")
    assert ":)" in excerpt(html)
    assert 'class="smilie"' in render("[b]yay[/b] ;)", "bbcode")

    n = _uid()
    c = make_client()
    tok = register(c, f"smiler{n}")
    c.post("/new-subforum", data={"name": f"smilef{n}", "title": "Smiles", "csrf": tok})
    r = c.post(f"/f/smilef{n}/new", data={"title": "Happy", "body": "so happy :D", "csrf": tok})
    tid = re.match(r"/t/(\d+)", r.headers["location"]).group(1)
    page = c.get(f"/t/{tid}").text
    assert '/static/smilies/grin.png' in page
    # Toolbar with the smilie chooser.
    assert 'class="editor-tools"' in page and 'data-tool="smilies"' in page and 'data-insert=":)"' in page
    # Other servers get Mastodon-style custom emoji.
    obj = c.get(f"/t/{tid}", headers=AP).json()
    assert ":grin:" in obj["content"] and "<img" not in obj["content"]
    tag = [t for t in obj["tag"] if t["type"] == "Emoji"]
    assert tag and tag[0]["name"] == ":grin:" and tag[0]["icon"]["url"].endswith("/static/smilies/grin.png")
    emoji = c.get("/emojis/grin", headers=AP)
    assert emoji.status_code == 200 and emoji.json()["type"] == "Emoji"
    assert c.get("/emojis/nope", headers=AP).status_code == 404


def test_mention_suggestions(make_client):
    n = _uid()
    c, other = make_client(), make_client()
    tok = register(c, f"mentioner{n}")
    register(other, f"mentionee{n}")
    register(make_client(), f"mentionable{n}")
    assert make_client().get("/api/mentions?q=ment").status_code in (302, 303, 401)
    got = c.get("/api/mentions?q=mentiona").json()
    handles = [g["handle"] for g in got]
    assert f"mentionable{n}" in handles and f"mentioner{n}" not in handles      # never yourself
    assert len(got) <= 8
    # People already in the thread come first.
    c.post("/new-subforum", data={"name": f"mentionf{n}", "title": "Mentions", "csrf": tok})
    otok = re.search(r'name="csrf" value="([^"]+)"', other.get("/").text).group(1)
    r = c.post(f"/f/mentionf{n}/new", data={"title": "Who", "body": "hi", "csrf": tok})
    tid = re.match(r"/t/(\d+)", r.headers["location"]).group(1)
    other.post(f"/t/{tid}/reply", data={"body": "me!", "csrf": otok})
    got = c.get(f"/api/mentions?q=mention&thread={tid}").json()
    assert got[0]["handle"] == f"mentionee{n}"
    # % and _ are taken literally, not as wildcards.
    assert c.get("/api/mentions?q=%25").json() == []


def test_autosave(make_client):
    from fedibbs.db import SessionLocal
    from fedibbs.models import Draft, User
    n = _uid()
    c = make_client()
    tok = register(c, f"saver{n}")
    body = "x" * 60
    r = c.post("/drafts/autosave", data={"key": "thread:0", "body": body, "title": "T", "format": "markdown",
                                         "csrf": tok})
    assert r.status_code == 200 and r.json()["time"].endswith("UTC")
    assert c.post("/drafts/autosave", data={"key": "../etc", "body": body, "csrf": tok}).status_code == 400
    assert c.post("/drafts/autosave", data={"key": "thread:0", "body": body}).status_code == 403   # no csrf
    with SessionLocal() as db:
        uid = db.query(User).filter_by(username=f"saver{n}").one().id
        assert db.query(Draft).filter_by(user_id=uid).one().body == body
    c.post("/new-subforum", data={"name": f"savef{n}", "title": "Saving", "csrf": tok})
    assert 'data-draft-key="thread:' in c.get(f"/f/savef{n}/new").text


def test_scrolling_through_threads_is_opt_in(make_client):
    n = _uid()
    c = make_client()
    tok = register(c, f"scroller{n}")
    c.post("/new-subforum", data={"name": f"scrollf{n}", "title": "Scrolling", "csrf": tok})
    r = c.post(f"/f/scrollf{n}/new", data={"title": "Long", "body": "first", "csrf": tok})
    tid = re.match(r"/t/(\d+)", r.headers["location"]).group(1)
    assert 'data-page-items="threads"' in c.get(f"/f/scrollf{n}").text      # lists of threads: always
    assert 'data-page-items="posts"' not in c.get(f"/t/{tid}").text          # threads: pages by default
    assert 'data-page-items="posts"' not in make_client().get(f"/t/{tid}").text
    c.post("/settings/display", data={"scroll_threads": "true", "csrf": tok})
    assert 'data-page-items="posts"' in c.get(f"/t/{tid}").text
    c.post("/settings/display", data={"csrf": tok})
    assert 'data-page-items="posts"' not in c.get(f"/t/{tid}").text


def test_migration_0024_round_trip(use_db):  # noqa: F811
    from alembic import command
    import fedibbs.db as dbmod
    path = use_db()
    cfg = dbmod.alembic_config()
    with dbmod.engine.connect() as conn:
        cfg.attributes["connection"] = conn
        conn.exec_driver_sql("PRAGMA foreign_keys=OFF")
        command.upgrade(cfg, "0023")
        conn.commit()
    with sqlite3.connect(path) as con:
        con.execute("INSERT INTO users (id, username, domain, local, ap_id, is_admin, is_suspended, created_at) "
                    "VALUES (1, 'kept', 'example.test', 1, 'https://example.test/u/kept', 0, 0, '2026-12-01')")
    with dbmod.engine.connect() as conn:
        cfg.attributes["connection"] = conn
        conn.exec_driver_sql("PRAGMA foreign_keys=OFF")
        command.upgrade(cfg, "0024")
        conn.commit()
    with sqlite3.connect(path) as con:
        assert con.execute("SELECT username, registration_ip, last_ip, deleted_at, scroll_threads FROM users"
                           ).fetchall() == [("kept", None, None, None, 0)]
        assert con.execute("SELECT count(*) FROM ip_bans").fetchone() == (0,)
        cols = [r[1] for r in con.execute("PRAGMA table_info(subforums)")]
        assert "slow_mode_seconds" in cols
    with dbmod.engine.connect() as conn:
        cfg.attributes["connection"] = conn
        conn.exec_driver_sql("PRAGMA foreign_keys=OFF")
        command.downgrade(cfg, "0023")
        conn.commit()
    with sqlite3.connect(path) as con:
        assert con.execute("SELECT username FROM users").fetchall() == [("kept",)]
        assert not con.execute("SELECT name FROM sqlite_master WHERE name='ip_bans'").fetchall()


def test_refreshing_a_remote_forum_has_a_cooldown(make_client, remote, monkeypatch):
    """Refresh sits by the heading's buttons; pressing it starts a cooldown (per person, and a short
    shared one per forum), during which the button is disabled."""
    import fedibbs.web.routes as routes
    from fedibbs import ratelimit
    fetched = []
    monkeypatch.setattr(routes, "get_actor", lambda db, ap_id, refresh=False: fetched.append(ap_id))
    monkeypatch.setattr(routes, "start_backfill", lambda sf_id: fetched.append(sf_id))
    path = f"/f/{remote.group.name}@other.example"

    def csrf(c):
        return re.search(r'name="csrf" value="([^"]+)"', c.get(path).text).group(1)

    def button(c):
        page = c.get(path).text
        head = page[page.index('class="heading-row"'):page.index("</div>", page.index('class="heading-row"'))]
        return re.search(r'<button class="btn secondary"[^>]*>Refresh</button>', head).group(0)

    guest = make_client()
    assert "disabled" not in button(guest)
    assert "Fetch recent threads" not in guest.get(path).text
    r = guest.post(f"{path}/refresh", data={"csrf": csrf(guest)})
    assert r.status_code == 303 and len(fetched) == 2
    assert "disabled" in button(guest) and 'data-ready-in="' in button(guest)
    r = guest.post(f"{path}/refresh", data={"csrf": csrf(guest)}, follow_redirects=True)
    assert "refreshed recently" in r.text and len(fetched) == 2

    # Someone else waits only for the shared minute, then has their own cooldown.
    member = make_client()
    register(member, f"refresher{remote.n}")
    assert "disabled" in button(member)
    ratelimit.refreshes_shared.clear()
    assert "disabled" not in button(member)
    member.post(f"{path}/refresh", data={"csrf": csrf(member)})
    assert len(fetched) == 4 and "disabled" in button(member)
    assert ratelimit.REFRESH_USER_WINDOW - 5 < ratelimit.refresh_wait(
        remote.group.id, remote.db.query(routes.User).filter_by(username=f"refresher{remote.n}").one().id, "x") \
        <= ratelimit.REFRESH_USER_WINDOW


def test_site_admins_can_always_refresh(make_client, remote, monkeypatch):
    import fedibbs.web.routes as routes
    from fedibbs.db import SessionLocal
    from fedibbs.models import User
    fetched = []
    monkeypatch.setattr(routes, "get_actor", lambda db, ap_id, refresh=False: fetched.append(ap_id))
    monkeypatch.setattr(routes, "start_backfill", lambda sf_id: fetched.append(sf_id))
    path = f"/f/{remote.group.name}@other.example"
    admin = make_client()
    register(admin, f"refreshadmin{remote.n}")
    with SessionLocal() as db:
        db.query(User).filter_by(username=f"refreshadmin{remote.n}").one().is_admin = True
        db.commit()
    for _ in range(3):
        page = admin.get(path).text
        tok = re.search(r'name="csrf" value="([^"]+)"', page).group(1)
        head = page[page.index('class="heading-row"'):page.index("</div>", page.index('class="heading-row"'))]
        assert "disabled" not in re.search(r'<button class="btn secondary"[^>]*>Refresh</button>', head).group(0)
        assert admin.post(f"{path}/refresh", data={"csrf": tok}).status_code == 303
    assert len(fetched) == 6


def test_refresh_progress_is_shown_until_done(make_client, remote, monkeypatch):
    import threading
    import time
    import fedibbs.ap.inbox as inbox
    import fedibbs.web.routes as routes
    release, calls = threading.Event(), []

    def slow_backfill(sf_id, limit=20):
        calls.append(sf_id)
        release.wait(10)
        return 0
    monkeypatch.setattr(inbox, "backfill", slow_backfill)
    monkeypatch.setattr(routes, "get_actor", lambda db, ap_id, refresh=False: None)
    path = f"/f/{remote.group.name}@other.example"
    c = make_client()
    tok = re.search(r'name="csrf" value="([^"]+)"', c.get(path).text).group(1)
    assert 'data-refresh-status=' not in c.get(path).text
    assert c.get(f"{path}/refresh-status").json() == {"running": False}

    c.post(f"{path}/refresh", data={"csrf": tok})
    page = c.get(path).text
    assert f'data-refresh-status="{path}/refresh-status"' in page and "Fetching recent threads from other.example" in page
    assert c.get(f"{path}/refresh-status").json() == {"running": True}
    inbox.start_backfill(remote.group.id)          # a second start while one runs does nothing
    release.set()
    for _ in range(50):
        if not c.get(f"{path}/refresh-status").json()["running"]:
            break
        time.sleep(0.05)
    assert c.get(f"{path}/refresh-status").json() == {"running": False}
    assert 'data-refresh-status=' not in c.get(path).text
    assert calls == [remote.group.id]


def test_remote_forum_links_back_to_its_server_on_discover(make_client, remote):
    from fedibbs.models import KnownInstance
    path = f"/f/{remote.group.name}@other.example"
    c = make_client()
    inst = remote.db.query(KnownInstance).filter_by(domain="other.example").one_or_none()
    if inst is None:
        inst = KnownInstance(domain="other.example")
        remote.db.add(inst)
    inst.name, inst.hidden, inst.pending = "Other Forums", True, False
    remote.db.commit()
    assert "/discover/other.example" not in c.get(path).text          # hidden from the directory: no dead link
    inst.hidden = False
    remote.db.commit()
    page = c.get(path).text
    side = page[page.index('<aside class="secondary">'):]
    assert '<a href="/discover/other.example">More forums on Other Forums</a>' in side
    assert side.index("Atom feed") < side.index("More forums on")
    assert c.get("/discover/other.example").status_code == 200
    inst.hidden = True
    remote.db.commit()
    assert "/discover/other.example" not in c.get(path).text
    inst.hidden = False
    remote.db.commit()


def test_remote_forum_with_capitals_opens_and_unknown_ones_are_looked_up(make_client, remote):
    from fedibbs.models import Subforum
    from fedibbs.models import utcnow
    n = _uid()
    sf = Subforum(name=f"Gardening{n}", domain="lemmy.example", local=False, fetched_at=utcnow(),
                  ap_id=f"https://lemmy.example/c/Gardening{n}", inbox=f"https://lemmy.example/c/Gardening{n}/inbox")
    remote.db.add(sf)
    remote.db.commit()
    c = make_client()
    for handle in (f"Gardening{n}", f"gardening{n}"):      # Lemmy keeps the capital; links and typed ones may not
        assert c.get(f"/f/{handle}@lemmy.example").status_code == 200
    # Not fetched yet: guests are told to log in; signed-in readers are sent to look it up.
    r = c.get(f"/f/Unseen{n}@lemmy.example")
    assert r.status_code == 404 and "Log in to look up" in r.text
    assert c.get(f"/f/Unseen{n}").status_code == 404                  # local names are never looked up
    reader = make_client()
    register(reader, f"gard{n}")
    r = reader.get(f"/f/Unseen{n}@lemmy.example", follow_redirects=False)
    assert r.status_code in (302, 303) and r.headers["location"] == f"/search?q=%21Unseen{n}%40lemmy.example"
    r = reader.get(f"/u/Nobody{n}@lemmy.example", follow_redirects=False)
    assert r.headers["location"] == f"/search?q=%40Nobody{n}%40lemmy.example"


def test_threads_written_for_a_remote_forum_link_to_its_server(make_client, remote, monkeypatch):
    from fedibbs import services
    from fedibbs.ap import remote_copy
    remote_copy.clear_cache()
    thread = services.create_thread(remote.db, remote.reader, remote.group, "Hello there", "Body")
    reply = services.create_reply(remote.db, remote.reader, thread, "A reply")
    remote.db.commit()
    asked = []

    def fake_api(db, url, params=None):
        asked.append((url, params["q"]))
        if params["q"] == thread.ap_id:
            return {"post": {"post": {"id": 555, "ap_id": thread.ap_id}}}
        if params["q"] == reply.ap_id:
            return {"comment": {"comment": {"id": 777, "ap_id": reply.ap_id}}}
        raise remote_copy.FetchError("not found")
    monkeypatch.setattr(remote_copy, "fetch_api_json", fake_api)
    c = make_client()
    page = c.get(f"/t/{thread.id}").text
    assert f'<a href="/t/{thread.id}/remote" rel="nofollow"' in page and ">on other.example</a>" in page
    assert f'<a href="/p/{reply.id}/remote" rel="nofollow"' in page
    r = c.get(f"/t/{thread.id}/remote", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "https://other.example/post/555"
    assert asked == [("https://other.example/api/v3/resolve_object", thread.ap_id)]
    c.get(f"/t/{thread.id}/remote", follow_redirects=False)
    assert len(asked) == 1                                                  # remembered, not asked again
    r = c.get(f"/p/{reply.id}/remote", follow_redirects=False)
    assert r.headers["location"] == "https://other.example/comment/777"
    # Not found there (yet): the forum's own page instead.
    other = services.create_thread(remote.db, remote.reader, remote.group, "Second", "Body")
    remote.db.commit()
    r = c.get(f"/t/{other.id}/remote", follow_redirects=False)
    assert r.headers["location"] == remote.group.ap_id
    # Deleted ones get no link, and nothing is looked up for them.
    services.delete_thread(remote.db, remote.reader, other)
    remote.db.commit()
    assert c.get(f"/t/{other.id}/remote", follow_redirects=False).status_code in (404, 410)


def test_guests_can_open_addresses_already_held_from_search(make_client, remote):
    from fedibbs import services
    thread = services.create_thread(remote.db, remote.reader, remote.group, "Held here", "Body")
    remote.db.commit()
    from fedibbs.models import Thread
    t = remote.db.get(Thread, thread.id)
    t.url = f"https://other.example/t/held{remote.n}"
    remote.db.commit()
    c = make_client()
    r = c.get("/search", params={"q": t.url}, follow_redirects=False)
    assert r.status_code in (302, 303) and r.headers["location"] == f"/t/{t.id}"
    r = c.get("/search", params={"q": f"https://other.example/t/unknown{remote.n}"})
    assert "Log in to look up" in r.text


def test_remote_forum_link_and_follow_button_come_before_a_long_description(make_client, remote):
    g = remote.group
    g.url = f"https://other.example/c/polltalk{remote.n}"
    g.description = "<p>Rules</p>" * 50
    remote.db.commit()
    page = make_client().get(f"/f/{g.name}@other.example").text
    link = f'Hosted on <a href="{g.url}" rel="nofollow noopener">other.example</a>'
    assert link in page and page.index(link) < page.index("<p>Rules</p>")
    # The Follow button comes before the description too.
    c = make_client()
    register(c, f"follower{remote.n}")
    page = c.get(f"/f/{g.name}@other.example").text
    assert page.index('<button class="btn">Follow</button>') < page.index("<p>Rules</p>")
