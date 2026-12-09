"""Private messages: group conversations, and messages to and from other servers (Mastodon, Lemmy)."""

import json
import re
import sqlite3

from conftest import register
from test_polls import PUBLIC, _uid, remote  # noqa: F401  (remote is a fixture)

BASE = "http://testserver"


def _csrf(c, path="/"):
    return re.search(r'name="csrf" value="([^"]+)"', c.get(path).text).group(1)


def _login(make_client, username):
    c = make_client()
    c.post("/login", data={"username": username, "password": "password123", "csrf": _csrf(c, "/login")})
    return c, _csrf(c)


def _sent(db, inbox):
    from fedibbs.models import Delivery
    db.expire_all()
    return [json.loads(d.payload) for d in db.query(Delivery).filter_by(inbox=inbox).order_by(Delivery.id)]


def test_group_conversation(make_client):
    n = _uid()
    names = [f"gm{x}{n}" for x in ("a", "b", "c", "d")]
    clients = {}
    for name in names:
        c = make_client()
        clients[name] = (c, register(c, name))
    (a, atok), (b, btok), (c, ctok), (d, dtok) = clients.values()
    an, bn, cn, dn = names

    # Several names go to a "new conversation" page, then the first message starts it.
    r = a.get(f"/messages?to={bn}, @{cn}")
    assert r.headers["location"] == f"/messages/new?to={bn}%2C+{cn}"
    page = a.get(r.headers["location"]).text
    assert "New conversation with" in page and f'name="to" value="{bn}, {cn}"' in page
    r = a.post("/messages/new", data={"to": f"{bn}, {cn}", "body": "Hello both", "csrf": atok})
    loc = r.headers["location"]
    conv = int(re.match(r"/messages/c/(\d+)#m\d+", loc).group(1))
    # Asking again for the same people finds it.
    assert a.get(f"/messages/new?to={cn},{bn}").headers["location"] == f"/messages/c/{conv}"

    listing = b.get("/messages").text
    assert "3 people" in listing and "1 new" in listing and f'href="/messages/c/{conv}"' in listing
    assert "Hello both" in b.get(f"/messages/c/{conv}").text
    assert "not read yet" in a.get(f"/messages/c/{conv}").text           # carol hasn't read it
    b.post(f"/messages/c/{conv}", data={"body": "Hi from b", "csrf": btok})
    cpage = c.get(f"/messages/c/{conv}").text
    assert "Hello both" in cpage and "Hi from b" in cpage
    assert "read by everyone" in a.get(f"/messages/c/{conv}").text
    assert d.get(f"/messages/c/{conv}").status_code == 404               # not a member

    # Drafts work for group conversations.
    a.post(f"/messages/c/{conv}", data={"body": "half a thought", "action": "draft", "csrf": atok})
    assert "Message to" in a.get("/drafts").text and f"/messages/c/{conv}?draft=1" in a.get("/drafts").text

    # Deleting it hides it from one member only, until something new arrives.
    c.post(f"/messages/c/{conv}/delete", data={"csrf": ctok})
    assert f"/messages/c/{conv}" not in c.get("/messages").text
    assert "Hi from b" in a.get(f"/messages/c/{conv}").text
    a.post(f"/messages/c/{conv}", data={"body": "still there?", "csrf": atok})
    cpage = c.get(f"/messages/c/{conv}").text
    assert "still there?" in cpage and "Hi from b" not in cpage

    # A two-person conversation keeps its /messages/<name> address.
    r = a.post(f"/messages/{dn}", data={"body": "just us", "csrf": atok})
    assert r.headers["location"].startswith(f"/messages/{dn}#m")
    assert "You: just us" in a.get("/messages").text
    # Mistakes.
    assert "no user called" in a.get("/messages?to=nobody_here", follow_redirects=True).text


def test_messages_to_and_from_mastodon(make_client, remote):
    from fedibbs.models import Conversation, Message
    me = f"pmme{remote.n}"
    c = make_client()
    tok = register(c, me)
    my_id = f"{BASE}/u/{me}"
    masto = remote.masto

    # Out: a direct Note, addressed and mentioned to them only.
    r = c.post(f"/messages/{masto.handle}", data={"body": "Hello **Mia**", "csrf": tok})
    assert r.headers["location"].startswith(f"/messages/{masto.handle}#m")
    first = _sent(remote.db, masto.inbox)[-1]
    note = first["object"]
    assert first["type"] == "Create" and note["type"] == "Note"
    assert note["to"] == [masto.ap_id] and note["cc"] == [] and PUBLIC not in json.dumps(first)
    assert note["tag"] == [{"type": "Mention", "href": masto.ap_id, "name": f"@{masto.handle}"}]
    assert note["content"].startswith('<p><span class="h-card">') and "<strong>Mia</strong>" in note["content"]
    assert note["source"] == {"content": "Hello **Mia**", "mediaType": "text/markdown"}
    assert "inReplyTo" not in note
    # The next one replies to it, so Mastodon threads them.
    c.post(f"/messages/{masto.handle}", data={"body": "again", "csrf": tok})
    second = _sent(remote.db, masto.inbox)[-1]["object"]
    assert second["inReplyTo"] == note["id"] and second["context"] == note["context"]
    assert c.get(note["id"].replace(BASE, ""), follow_redirects=False).status_code == 303
    assert make_client().get(note["id"].replace(BASE, "")).status_code == 404

    # In: their reply lands in the same conversation, without the leading @mention.
    reply_id = f"https://masto.example/statuses/{_uid()}"
    remote.send({"type": "Create", "id": reply_id + "/activity", "actor": masto.ap_id, "to": [my_id],
                 "object": {"type": "Note", "id": reply_id, "attributedTo": masto.ap_id, "to": [my_id], "cc": [],
                            "inReplyTo": second["id"], "published": "2026-12-10T10:00:00Z",
                            "content": f'<p><span class="h-card"><a href="{my_id}" class="u-url mention">'
                                       f'@<span>{me}</span></a></span> Hi back!</p>',
                            "tag": [{"type": "Mention", "href": my_id}]}}, masto)
    msg = remote.db.query(Message).filter_by(ap_id=reply_id).one()
    assert msg.content_html == "<p>Hi back!</p>"
    assert remote.db.query(Conversation).filter(Conversation.id == msg.conversation_id).one().ap_id is None
    assert '<span class="badge">1</span>' in c.get("/").text
    page = c.get(f"/messages/{masto.handle}").text
    assert "Hi back!" in page and "Hello <strong>Mia</strong>" in page
    assert "delivered to those servers" in page

    # Edits and deletes from their server.
    remote.send({"type": "Update", "id": reply_id + "/update", "actor": masto.ap_id,
                 "object": {"type": "Note", "id": reply_id, "attributedTo": masto.ap_id, "to": [my_id],
                            "content": "<p>Hi back, edited</p>"}}, masto)
    assert "Hi back, edited" in c.get(f"/messages/{masto.handle}").text
    remote.send({"type": "Delete", "id": reply_id + "/delete", "actor": masto.ap_id,
                 "object": {"type": "Tombstone", "id": reply_id}}, masto)
    page = c.get(f"/messages/{masto.handle}").text
    assert "Hi back, edited" not in page and "deleted this message" in page


def test_lemmy_chat_messages(make_client, remote):
    from fedibbs.models import Message, User
    me = f"pmlem{remote.n}"
    c = make_client()
    tok = register(c, me)
    my_id = f"{BASE}/u/{me}"
    lem = remote.other
    lem.chat_messages = True             # what fetch.upsert_actor sets for a Lemmy actor
    remote.db.commit()

    c.post(f"/messages/{lem.handle}", data={"body": "hi lemmy", "csrf": tok})
    act = _sent(remote.db, lem.inbox)[-1]
    assert act["type"] == "Create" and act["to"] == [lem.ap_id]
    chat = act["object"]
    assert chat["type"] == "ChatMessage" and chat["to"] == [lem.ap_id] and chat["content"] == "<p>hi lemmy</p>"
    assert "tag" not in chat and "cc" not in chat

    # Lemmy users can't be put in a group.
    r = c.get(f"/messages/new?to={lem.handle}, {remote.masto.handle}", follow_redirects=True)
    assert "one to one" in r.text

    # A ChatMessage from Lemmy comes in one to one.
    cid = f"https://other.example/private_message/{_uid()}"
    remote.send({"type": "Create", "id": cid + "/create", "actor": lem.ap_id, "to": [my_id],
                 "object": {"type": "ChatMessage", "id": cid, "attributedTo": lem.ap_id, "to": [my_id],
                            "content": "<p>hello from lemmy</p>", "mediaType": "text/html",
                            "published": "2026-12-10T10:00:00Z"}}, lem)
    assert remote.db.query(Message).filter_by(ap_id=cid).one().content_html == "<p>hello from lemmy</p>"
    assert "hello from lemmy" in c.get(f"/messages/{lem.handle}").text

    # Seeing a ChatMessage is enough to know someone wants them.
    remote.db.expire_all()
    masto = remote.db.get(User, remote.masto.id)
    assert masto.chat_messages is False
    cid2 = f"https://masto.example/pm/{_uid()}"
    remote.send({"type": "Create", "id": cid2 + "/create", "actor": masto.ap_id, "to": [my_id],
                 "object": {"type": "ChatMessage", "id": cid2, "attributedTo": masto.ap_id, "to": [my_id],
                            "content": "<p>chat</p>"}}, masto)
    remote.db.expire_all()
    assert remote.db.get(User, masto.id).chat_messages is True
    remote.db.get(User, masto.id).chat_messages = False
    remote.db.commit()


def test_group_conversation_from_mastodon(make_client, remote):
    from fedibbs.models import Conversation, Message
    n = remote.n
    a, b = f"pmga{n}", f"pmgb{n}"
    ca, cb = make_client(), make_client()
    atok, _ = register(ca, a), register(cb, b)
    a_id, b_id = f"{BASE}/u/{a}", f"{BASE}/u/{b}"
    masto, other = remote.masto, remote.other
    other.chat_messages = False
    remote.db.commit()

    nid = f"https://masto.example/statuses/{_uid()}"
    remote.send({"type": "Create", "id": nid + "/activity", "actor": masto.ap_id, "to": [a_id, b_id, other.ap_id],
                 "object": {"type": "Note", "id": nid, "attributedTo": masto.ap_id, "to": [a_id, b_id, other.ap_id],
                            "cc": [], "context": f"https://masto.example/contexts/{n}",
                            "content": "<p>Plans for Friday?</p>"}}, masto)
    msg = remote.db.query(Message).filter_by(ap_id=nid).one()
    conv = remote.db.get(Conversation, msg.conversation_id)
    assert sorted(u.id for u in conv.users) == sorted([masto.id, other.id, *(
        u.id for u in conv.users if u.local)]) and len(conv.members) == 4
    assert conv.ap_id == f"https://masto.example/contexts/{n}"
    assert "Plans for Friday?" in cb.get(f"/messages/c/{conv.id}").text

    # A reply goes to both remote members, addressed to all three others, in the same context.
    ca.post(f"/messages/c/{conv.id}", data={"body": "Count me in", "csrf": atok})
    to_masto = _sent(remote.db, masto.inbox)[-1]["object"]
    to_other = _sent(remote.db, other.inbox)[-1]["object"]
    assert to_masto["id"] == to_other["id"]
    assert sorted(to_masto["to"]) == sorted([masto.ap_id, other.ap_id, b_id])
    assert to_masto["inReplyTo"] == nid and to_masto["context"] == conv.ap_id

    # Their next message finds the conversation by its context, even replying to nothing.
    nid2 = f"https://other.example/notes/{_uid()}"
    remote.send({"type": "Create", "id": nid2 + "/a", "actor": other.ap_id, "to": [a_id, b_id, masto.ap_id],
                 "object": {"type": "Note", "id": nid2, "attributedTo": other.ap_id, "to": [a_id, masto.ap_id],
                            "context": conv.ap_id, "content": "<p>Me too</p>"}}, other)
    assert remote.db.query(Message).filter_by(ap_id=nid2).one().conversation_id == conv.id


def test_private_replies_never_become_public_posts(make_client, remote):
    from fedibbs.models import Message, Post
    me = f"pmpub{remote.n}"
    c = make_client()
    tok = register(c, me)
    my_id = f"{BASE}/u/{me}"
    c.post("/new-subforum", data={"name": f"pmpubf{remote.n}", "title": "Pub", "csrf": tok})
    r = c.post(f"/f/pmpubf{remote.n}/new", data={"title": "Open thread", "body": "say hi", "csrf": tok})
    tid = int(re.match(r"/t/(\d+)", r.headers["location"]).group(1))
    masto = remote.masto

    def reply(to, cc=()):
        rid = f"https://masto.example/statuses/{_uid()}"
        remote.send({"type": "Create", "id": rid + "/a", "actor": masto.ap_id, "to": to,
                     "object": {"type": "Note", "id": rid, "attributedTo": masto.ap_id, "to": to, "cc": list(cc),
                                "inReplyTo": f"{BASE}/t/{tid}", "content": "<p>psst</p>"}}, masto)
        return rid

    direct = reply([my_id])                                          # "mentioned people only"
    followers = reply([f"{masto.ap_id}/followers"], [my_id])          # "followers only"
    public = reply([PUBLIC], [my_id])
    assert remote.db.query(Post).filter_by(ap_id=direct).count() == 0
    assert remote.db.query(Message).filter_by(ap_id=direct).count() == 1
    assert remote.db.query(Post).filter_by(ap_id=followers).count() == 0
    assert remote.db.query(Message).filter_by(ap_id=followers).count() == 0
    assert remote.db.query(Post).filter_by(ap_id=public).count() == 1


def test_messages_from_ignored_users_are_dropped(make_client, remote):
    from fedibbs.models import Message
    me = f"pmign{remote.n}"
    c = make_client()
    tok = register(c, me)
    c.post(f"/u/{remote.masto.handle}/ignore", data={"csrf": tok})
    mid = f"https://masto.example/statuses/{_uid()}"
    remote.send({"type": "Create", "id": mid + "/a", "actor": remote.masto.ap_id, "to": [f"{BASE}/u/{me}"],
                 "object": {"type": "Note", "id": mid, "attributedTo": remote.masto.ap_id,
                            "to": [f"{BASE}/u/{me}"], "content": "<p>hey</p>"}}, remote.masto)
    assert remote.db.query(Message).filter_by(ap_id=mid).count() == 0


def test_upgrade_turns_pairs_into_conversations(tmp_path, monkeypatch):
    from alembic import command
    from sqlalchemy import create_engine, event
    import fedibbs.db as dbmod
    from fedibbs.config import settings
    path = tmp_path / "old.sqlite"
    engine = create_engine(f"sqlite:///{path}")
    event.listen(engine, "connect", dbmod._sqlite_pragmas)
    monkeypatch.setattr(dbmod, "engine", engine)
    monkeypatch.setattr(settings, "db_path", str(path))

    def migrate(to, down=False):
        with engine.connect() as conn:
            conn.exec_driver_sql("PRAGMA foreign_keys=OFF")
            conn.commit()
            cfg.attributes["connection"] = conn
            (command.downgrade if down else command.upgrade)(cfg, to)
            conn.commit()
    try:
        cfg = dbmod.alembic_config()
        migrate("0019")
        with sqlite3.connect(path) as con:
            for uid in (1, 2, 3):
                con.execute("INSERT INTO users (id, username, domain, local, ap_id, is_admin, is_suspended, "
                            f"created_at) VALUES ({uid}, 'u{uid}', 'x.test', 1, 'https://x.test/u/u{uid}', 0, 0, "
                            "'2026-12-01')")
            # 1 and 2: 2 read everything, 1 hasn't read message 4; 1 deleted the conversation after message 2.
            rows = [(1, 1, 2, 1, 1, 0), (2, 2, 1, 1, 0, 1), (3, 1, 2, 1, 0, 0), (4, 2, 1, 0, 0, 0),
                    (5, 1, 3, 0, 0, 0)]
            for mid, s, r, read, sd, rd in rows:
                con.execute("INSERT INTO messages (id, sender_id, recipient_id, content_html, read, sender_deleted, "
                            f"recipient_deleted, created_at) VALUES ({mid}, {s}, {r}, 'm{mid}', {read}, {sd}, {rd}, "
                            f"'2026-12-0{mid}')")
        migrate("0020")
        with sqlite3.connect(path) as con:
            convs = con.execute("SELECT id, created_at, last_message_at FROM conversations ORDER BY id").fetchall()
            assert len(convs) == 2 and convs[0][1].startswith("2026-12-01") and convs[0][2].startswith("2026-12-04")
            members = con.execute("SELECT conversation_id, user_id, last_read_id, cleared_id "
                                  "FROM conversation_members ORDER BY conversation_id, user_id").fetchall()
            c1, c2 = convs[0][0], convs[1][0]
            assert members == [(c1, 1, 3, 2), (c1, 2, 4, 0), (c2, 1, 5, 0), (c2, 3, 4, 0)]
            assert con.execute("SELECT id, conversation_id FROM messages ORDER BY id").fetchall() == \
                [(1, c1), (2, c1), (3, c1), (4, c1), (5, c2)]
        migrate("0019", down=True)
        with sqlite3.connect(path) as con:
            back = con.execute("SELECT id, sender_id, recipient_id, read, sender_deleted, recipient_deleted "
                               "FROM messages ORDER BY id").fetchall()
            assert back == [(1, 1, 2, 1, 1, 0), (2, 2, 1, 1, 0, 1), (3, 1, 2, 1, 0, 0), (4, 2, 1, 0, 0, 0),
                            (5, 1, 3, 0, 0, 0)]
    finally:
        engine.dispose()
