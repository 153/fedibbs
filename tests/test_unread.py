"""Read tracking: which threads have posts a user hasn't read, and jumping to the first of them."""

import re
from datetime import timedelta

from conftest import register


def _row(html: str, title: str) -> str:
    m = re.search(r'<li class="thread-row([^"]*)">(?:(?!</li>).)*?>' + re.escape(title) + "<", html, re.S)
    assert m, f"no row for {title}"
    return m.group(1)


def _index_row(html: str, name: str) -> str:
    m = re.search(r'<tr>(?:(?!</tr>).)*?!' + name + r'@(?:(?!</tr>).)*?</tr>', html, re.S)
    assert m, name
    return m.group(0)


def _post_ids(html):
    return [int(x) for x in re.findall(r'<article class="post[^"]*" id="p(\d+)"', html)]


def test_threads_become_unread_on_new_replies(make_client, monkeypatch):
    from fedibbs.config import settings
    monkeypatch.setattr(settings, "posts_per_page", 3)
    alice, bob = make_client(), make_client()
    atok = register(alice, "ur_alice")
    btok = register(bob, "ur_bob")
    alice.post("/new-subforum", data={"name": "urforum", "title": "Unread forum", "csrf": atok})
    thread = alice.post("/f/urforum/new", data={"title": "Long thread", "body": "OP", "csrf": atok}).headers["location"]
    tid = int(thread.split("/")[-1])
    for i in range(4):
        alice.post(f"{thread}/reply", data={"body": f"reply {i}", "csrf": atok})

    # Bob hasn't read anything: unread everywhere, and the jump goes to the opening post.
    assert "unread" in _row(bob.get("/f/urforum").text, "Long thread")
    assert "New posts" in _index_row(bob.get("/").text, "urforum")
    assert "Long thread" in bob.get("/unread").text
    assert bob.get(f"{thread}/unread").headers["location"] == f"{thread}#op"
    # Logged out there's no read state at all.
    anon = make_client()
    assert _row(anon.get("/f/urforum").text, "Long thread") == ""

    # Page 1 (OP + 2 replies) marks only those read; the jump now goes to page 2.
    page1 = bob.get(thread).text
    assert page1.count('class="tag new"') == 3
    ids = _post_ids(page1)
    jump = bob.get(f"{thread}/unread").headers["location"]
    assert jump.startswith("/p/") and int(jump[3:]) not in ids
    assert "unread" in _row(bob.get("/f/urforum").text, "Long thread")

    # The last page marks the whole thread read; a second visit shows nothing new.
    page2 = bob.get(f"{thread}?page=2").text
    assert page2.count('class="tag new"') == 2
    assert bob.get(f"{thread}?page=2").text.count('class="tag new"') == 0
    assert _row(bob.get("/f/urforum").text, "Long thread").split()[0] == "read"
    assert "Long thread" not in bob.get("/unread").text
    assert "New posts" not in _index_row(bob.get("/").text, "urforum")

    # A new reply makes it unread again, and the jump lands on that reply.
    alice.post(f"{thread}/reply", data={"body": "fresh reply", "csrf": atok})
    assert "unread" in _row(bob.get("/f/urforum").text, "Long thread")
    jump = bob.get(f"{thread}/unread").headers["location"]
    assert "fresh reply" in bob.get(bob.get(jump).headers["location"]).text

    # Alice's own new reply doesn't leave the thread unread for her (she sees it after posting).
    r = alice.post(f"{thread}/reply", data={"body": "mine", "csrf": atok})
    alice.get(r.headers["location"])
    assert _row(alice.get("/f/urforum").text, "Long thread").split()[0] == "read"

    # Mark all read, per subforum and everywhere.
    assert bob.post("/f/urforum/mark-read", data={"csrf": btok}).status_code == 303
    assert _row(bob.get("/f/urforum").text, "Long thread").split()[0] == "read"
    alice.post(f"{thread}/reply", data={"body": "later", "csrf": atok})
    assert "Long thread" in bob.get("/unread").text
    bob.post("/unread/mark-read", data={"csrf": btok})
    assert "all caught up" in bob.get("/unread").text   # everywhere, including other tests' subforums
    assert tid


def test_old_threads_count_as_read(make_client):
    from fedibbs.db import session_scope
    from fedibbs.models import Thread, utcnow
    alice, carol = make_client(), make_client()
    atok = register(alice, "ur_old_a")
    register(carol, "ur_old_c")
    alice.post("/new-subforum", data={"name": "urold", "title": "Old forum", "csrf": atok})
    thread = alice.post("/f/urold/new", data={"title": "Ancient", "body": "x", "csrf": atok}).headers["location"]
    with session_scope() as db:
        t = db.get(Thread, int(thread.split("/")[-1]))
        t.created_at = t.last_activity_at = utcnow() - timedelta(days=45)
    assert _row(carol.get("/f/urold").text, "Ancient").strip() == "read"


def test_pins_only_count_in_their_own_subforum(make_client):
    """Lists across subforums (Recent activity, Unread) go by activity alone and don't mark pins."""
    from test_polls import _uid
    n = _uid()
    c = make_client()
    tok = register(c, f"pinner{n}")
    c.post("/new-subforum", data={"name": f"pinsf{n}", "title": "Pins", "csrf": tok})
    old = c.post(f"/f/pinsf{n}/new", data={"title": f"Older pinned {n}", "body": "a", "csrf": tok})
    c.post(f"/f/pinsf{n}/new", data={"title": f"Newer plain {n}", "body": "b", "csrf": tok})
    tid = re.match(r"/t/(\d+)", old.headers["location"]).group(1)
    assert c.post(f"/t/{tid}/pin", data={"csrf": tok}).status_code == 303

    home = c.get("/").text
    recent = home[home.index("Recent activity"):]
    assert recent.index(f"Newer plain {n}") < recent.index(f"Older pinned {n}")
    assert "pinned" not in _row(recent, f"Older pinned {n}")
    assert "pinned" not in _row(c.get("/unread").text, f"Older pinned {n}")
    forum = c.get(f"/f/pinsf{n}").text
    assert "pinned" in _row(forum, f"Older pinned {n}")
    assert forum.index(f"Older pinned {n}") < forum.index(f"Newer plain {n}")


def test_recent_activity_shows_the_latest_post(make_client):
    from test_polls import _uid
    n = _uid()
    starter, replier = make_client(), make_client()
    tok, rtok = register(starter, f"starter{n}"), register(replier, f"replier{n}")
    starter.post("/new-subforum", data={"name": f"recentsf{n}", "title": "Recent", "csrf": tok})
    r = starter.post(f"/f/recentsf{n}/new", data={"title": f"Talked about {n}", "body": "a", "csrf": tok})
    tid = re.match(r"/t/(\d+)", r.headers["location"]).group(1)
    starter.post(f"/f/recentsf{n}/new", data={"title": f"Quiet {n}", "body": "b", "csrf": tok})
    replier.post(f"/t/{tid}/reply", data={"body": "a reply", "csrf": rtok})

    recent = starter.get("/").text
    recent = recent[recent.index("Recent activity"):]
    talked = recent[recent.index(f"Talked about {n}"):recent.index("</li>", recent.index(f"Talked about {n}"))]
    assert "last post by" in talked and f"replier{n}" in talked and 'href="/p/' in talked
    quiet = recent[recent.index(f"Quiet {n}"):recent.index("</li>", recent.index(f"Quiet {n}"))]
    assert "last post by" not in quiet and f"starter{n}" in quiet
