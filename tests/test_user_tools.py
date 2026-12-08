"""Bookmarks, ignoring users, the word filter on private messages, and notices about held posts."""

import re

from conftest import csrf_of, register


def _admin(username):
    from fedibbs.db import session_scope
    from fedibbs.models import User
    with session_scope() as db:
        db.query(User).filter_by(username=username, local=True).one().is_admin = True


def test_bookmarks(make_client):
    a, b = make_client(), make_client()
    atok = register(a, "bm_a")
    btok = register(b, "bm_b")
    a.post("/new-subforum", data={"name": "bmforum", "title": "Bookmarks", "csrf": atok})
    thread = a.post("/f/bmforum/new", data={"title": "Save me", "body": "opening text", "csrf": atok}).headers["location"]
    a.post(f"{thread}/reply", data={"body": "a reply worth keeping", "csrf": atok})
    pid = re.search(r'id="p(\d+)"', b.get(thread).text).group(1)

    assert "No bookmarks yet" in b.get("/bookmarks").text
    b.post(f"{thread}/bookmark", data={"on": "true", "csrf": btok})
    b.post(f"/p/{pid}/bookmark", data={"on": "true", "csrf": btok})
    b.post(f"/p/{pid}/bookmark", data={"on": "true", "csrf": btok})         # twice is still once
    page = b.get("/bookmarks").text
    assert page.count('class="card bookmark"') == 2 and "opening text" in page and "a reply worth keeping" in page
    assert ">Bookmarked</button>" in b.get(thread).text
    assert "No bookmarks yet" in a.get("/bookmarks").text                  # they're private

    b.post(f"/p/{pid}/bookmark", data={"on": "false", "csrf": btok})
    assert "a reply worth keeping" not in b.get("/bookmarks").text
    a.post(f"{thread}/delete", data={"csrf": atok})                         # deleted posts drop out
    assert "No bookmarks yet" in b.get("/bookmarks").text


def test_ignoring_a_user(make_client):
    me, pest, mod = make_client(), make_client(), make_client()
    mtok = register(mod, "ig_mod")
    _admin("ig_mod")
    itok = register(me, "ig_me")
    ptok = register(pest, "ig_pest")
    mod.post("/new-subforum", data={"name": "igforum", "title": "Ignore", "csrf": mtok})
    mine = me.post("/f/igforum/new", data={"title": "My thread", "body": "hi", "csrf": itok}).headers["location"]
    theirs = pest.post("/f/igforum/new", data={"title": "Pest thread", "body": "noise", "csrf": ptok}).headers["location"]

    # Staff and yourself can't be ignored.
    assert ">Ignore</button>" not in me.get("/u/ig_mod").text
    me.post("/u/ig_mod/ignore", data={"on": "true", "csrf": itok})
    assert "ig_mod" not in me.get("/settings").text.split('id="ignored"', 1)[1].split("</section>", 1)[0]
    assert ">Ignore</button>" not in me.get("/u/ig_me").text

    me.post("/u/ig_pest/ignore", data={"on": "true", "csrf": itok})
    assert "Stop ignoring" in me.get("/u/ig_pest").text and "ig_pest" in me.get("/settings").text
    # Their threads leave my lists and search; others still see them.
    assert "Pest thread" not in me.get("/f/igforum").text and "Pest thread" not in me.get("/").text
    assert "Pest thread" not in me.get("/unread").text
    assert "Pest thread" not in me.get("/search", params={"q": "noise"}).text
    assert "Pest thread" in mod.get("/f/igforum").text
    # Their replies are collapsed for me, and don't notify me.
    me.post(f"{mine}/subscribe", data={"on": "true", "csrf": itok})
    pest.post(f"{mine}/reply", data={"body": "pestering @ig_me", "csrf": ptok})
    page = me.get(mine).text
    assert "whom you're ignoring" in page and "pestering" in page        # still there behind "Show it"
    assert "whom you're ignoring" not in mod.get(mine).text
    assert "pestering" not in me.get("/notifications").text
    # They can't message me.
    r = pest.post("/messages/ig_me", data={"body": "hello?", "csrf": ptok})
    assert "hello?" not in me.get("/messages/ig_pest").text
    assert "Send a private message" not in pest.get("/u/ig_me").text

    me.post("/u/ig_pest/ignore", data={"on": "false", "csrf": itok})
    assert "Pest thread" in me.get("/f/igforum").text
    assert theirs


def test_word_filter_applies_to_messages(make_client):
    from fedibbs.config import settings
    a, b = make_client(), make_client()
    atok = register(a, "wm_a")
    register(b, "wm_b")
    old = settings.blocked_words
    settings.blocked_words = ["scam*"]
    try:
        a.post("/messages/wm_b", data={"body": "a great scamcoin", "csrf": atok})
        a.post("/messages/wm_b", data={"body": "plain hello", "csrf": atok})
        convo = b.get("/messages/wm_a").text
        assert "plain hello" in convo and "scamcoin" not in convo
    finally:
        settings.blocked_words = old


def test_held_post_notices(make_client):
    from fedibbs.config import settings
    mod, author = make_client(), make_client()
    mtok = register(mod, "hn_mod")
    _admin("hn_mod")
    atok = register(author, "hn_author")
    mod.post("/new-subforum", data={"name": "hnforum", "title": "Held", "csrf": mtok})
    old = settings.held_words
    settings.held_words = ["holdme"]
    try:
        author.post("/f/hnforum/new", data={"title": "First holdme", "body": "x", "csrf": atok})
        author.post("/f/hnforum/new", data={"title": "Second holdme", "body": "y", "csrf": atok})
    finally:
        settings.held_words = old
    queue = mod.get("/reports").text
    ids = {title: re.search(rf'id="r(\d+)">(?:(?!</article>).)*{title}', queue, re.S).group(1)
           for title in ("First holdme", "Second holdme")}
    mod.post(f"/reports/{ids['First holdme']}", data={"action": "approve", "csrf": mtok})
    mod.post(f"/reports/{ids['Second holdme']}", data={"action": "delete", "reason": "", "csrf": mtok})
    page = author.get("/notifications").text
    assert "approved your thread" in page and "First holdme" in page
    assert "rejected your thread" in page and "Second holdme" in page
    nid = re.search(r'href="/notifications/(\d+)"(?:(?!</li>).)*rejected', page, re.S).group(1)
    assert author.get(f"/notifications/{nid}", follow_redirects=False).headers["location"] == "/notifications"
