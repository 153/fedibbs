"""Polls: local voting, the poll as other servers see it, and votes sent and received Mastodon's way."""

import json
import re
from datetime import timedelta

import pytest

from conftest import register

PUBLIC = "https://www.w3.org/ns/activitystreams#Public"
AP = "application/activity+json"
_n = 0


def _uid():
    global _n
    _n += 1
    return _n


def _new_poll(c, tok, forum, options, multiple=False, duration=""):
    r = c.post(f"/f/{forum}/new", data={"title": "Which colour?", "body": "Pick one.", "csrf": tok,
                                         "poll_options": options, "poll_duration": duration,
                                         **({"poll_multiple": "true"} if multiple else {})})
    assert r.status_code == 303, r.text
    return int(re.match(r"/t/(\d+)", r.headers["location"]).group(1))


def _options(c, tid):
    return dict((name.strip(), int(oid)) for oid, name in
                re.findall(r'name="option" value="(\d+)"[^>]*> ([^<]+)</label>', c.get(f"/t/{tid}").text))


def _results(page):
    return re.findall(r'<span class="poll-label">([^<]+?)(?: <span class="poll-mine"[^>]*>✓</span>)?</span>\s*'
                      r'<span class="poll-count">(\d+)%', page)


def test_local_poll(make_client):
    a, b, anon = make_client(), make_client(), make_client()
    atok = register(a, "pollster")
    btok = register(b, "voter")
    a.post("/new-subforum", data={"name": "polls", "title": "Polls", "csrf": atok})

    # Too few options, or too many, are refused; duplicates and blank lines are dropped.
    r = a.post("/f/polls/new", data={"title": "Q", "body": "", "poll_options": "Only\n\nonly", "csrf": atok})
    assert r.status_code == 400 and "at least two" in r.text and "Only" in r.text   # the form keeps what was typed
    r = a.post("/f/polls/new", data={"title": "Q", "body": "", "csrf": atok,
                                     "poll_options": "\n".join(f"o{i}" for i in range(11))})
    assert r.status_code == 400 and "up to 10" in r.text

    tid = _new_poll(a, atok, "polls", "Red\n  Blue \nred\n\nGreen", duration="1w")
    opts = _options(b, tid)
    assert list(opts) == ["Red", "Blue", "Green"]
    assert 'type="radio"' in b.get(f"/t/{tid}").text and "closes in 6 days" in b.get(f"/t/{tid}").text

    # Logged out: results and a log-in link, no form.
    page = anon.get(f"/t/{tid}").text
    assert 'name="option"' not in page and "Log in to vote" in page

    # One choice only on a single-choice poll.
    r = b.post(f"/t/{tid}/vote", data={"option": [opts["Red"], opts["Blue"]], "csrf": btok}, follow_redirects=True)
    assert "only one choice" in r.text
    b.post(f"/t/{tid}/vote", data={"option": opts["Red"], "csrf": btok})
    a.post(f"/t/{tid}/vote", data={"option": opts["Blue"], "csrf": atok})
    page = b.get(f"/t/{tid}").text
    assert _results(page) == [("Red", "50"), ("Blue", "50"), ("Green", "0")]
    assert "2 people voted" in page and 'class="mine"' in page and "Change your vote" in page

    # Change, then remove.
    b.post(f"/t/{tid}/vote", data={"option": opts["Blue"], "csrf": btok})
    assert _results(b.get(f"/t/{tid}").text)[1] == ("Blue", "100")
    b.post(f"/t/{tid}/vote", data={"action": "remove", "csrf": btok})
    page = b.get(f"/t/{tid}").text
    assert 'name="option"' in page            # can vote again
    assert "1 person voted" in b.get(f"/t/{tid}?poll=results").text

    # Closed: no more voting.
    from fedibbs.db import session_scope
    from fedibbs.models import Poll, utcnow
    with session_scope() as db:
        db.query(Poll).filter_by(thread_id=tid).one().closes_at = utcnow() - timedelta(minutes=1)
    r = b.post(f"/t/{tid}/vote", data={"option": opts["Red"], "csrf": btok}, follow_redirects=True)
    assert "This poll has closed" in r.text and "Closed" in r.text and 'name="option"' not in r.text

    # Multiple choice.
    tid2 = _new_poll(a, atok, "polls", "Cats\nDogs\nFish", multiple=True)
    opts = _options(b, tid2)
    assert 'type="checkbox"' in b.get(f"/t/{tid2}").text
    b.post(f"/t/{tid2}/vote", data={"option": [opts["Cats"], opts["Dogs"]], "csrf": btok})
    a.post(f"/t/{tid2}/vote", data={"option": [opts["Cats"]], "csrf": atok})
    # Percentages of voters: both voted Cats.
    assert _results(b.get(f"/t/{tid2}").text) == [("Cats", "100"), ("Dogs", "50"), ("Fish", "0")]

    # How other servers see it: our Page with Mastodon's poll fields, and the options as text for Lemmy.
    obj = a.get(f"/t/{tid2}", headers={"Accept": AP}).json()
    assert obj["type"] == "Page" and "oneOf" not in obj
    assert [(o["name"], o["replies"]["totalItems"]) for o in obj["anyOf"]] == [("Cats", 2), ("Dogs", 1), ("Fish", 0)]
    assert obj["votersCount"] == 2 and "endTime" not in obj
    assert "<hr><p>Poll (choose one or more):</p><ul><li>Cats</li>" in obj["content"]
    assert f'/t/{tid2}">Vote on testserver</a>' in obj["content"]
    obj = a.get(f"/t/{tid}", headers={"Accept": AP}).json()
    assert [o["name"] for o in obj["oneOf"]] == ["Red", "Blue", "Green"] and obj["closed"] == obj["endTime"]


@pytest.fixture
def remote(make_client):
    """Two remote users (a Mastodon one and one on another fedibbs) and a followed remote subforum."""
    from fedibbs import services
    from fedibbs.db import SessionLocal
    from fedibbs.models import Subforum, Subscription, User, utcnow
    make_client()
    db = SessionLocal()
    n = _uid()

    def user(host, name):
        u = User(username=f"{name}p{n}", domain=host, local=False, ap_id=f"https://{host}/users/{name}p{n}",
                 inbox=f"https://{host}/users/{name}p{n}/inbox", fetched_at=utcnow())
        db.add(u)
        return u

    class Env:
        pass
    env = Env()
    env.db, env.n = db, n
    env.masto = user("masto.example", "mia")
    env.other = user("other.example", "oscar")
    env.group = Subforum(name=f"polltalk{n}", domain="other.example", local=False, ap_id=f"https://other.example/f/polltalk{n}",
                         inbox=f"https://other.example/f/polltalk{n}/inbox", fetched_at=utcnow())
    db.add(env.group)
    db.flush()
    env.reader = services.register(db, f"pollreader{n}", "password123")
    db.add(Subscription(subforum_id=env.group.id, user_id=env.reader.id, accepted=True))
    db.commit()

    def send(act, signer):
        from fedibbs.ap import inbox
        inbox.handle(db, json.loads(json.dumps(act)), signer)
        db.commit()
    env.send = send
    yield env
    db.close()


def _vote_act(voter, poll_ap_id, name, n=None):
    n = n or _uid()
    note = {"id": f"{voter.ap_id}#votes/{n}", "type": "Note", "attributedTo": voter.ap_id, "name": name,
            "inReplyTo": poll_ap_id, "to": ["x"]}
    return {"type": "Create", "id": f"{voter.ap_id}#votes/{n}/activity", "actor": voter.ap_id, "to": ["x"],
            "object": note}


def test_votes_from_other_servers(make_client, remote):
    from fedibbs.models import Poll, Post
    c = make_client()
    tok = register(c, f"host{remote.n}")
    c.post("/new-subforum", data={"name": f"votes{remote.n}", "title": "Votes", "csrf": tok})
    tid = _new_poll(c, tok, f"votes{remote.n}", "Tea\nCoffee")
    ap_id = f"http://testserver/t/{tid}"

    remote.send(_vote_act(remote.masto, ap_id, "Tea"), remote.masto)
    remote.send(_vote_act(remote.masto, ap_id, "Coffee"), remote.masto)     # second choice: single-choice poll
    remote.send(_vote_act(remote.other, ap_id, "Coffee"), remote.other)
    remote.send(_vote_act(remote.other, ap_id, "Water"), remote.other)       # no such option
    remote.db.expire_all()
    poll = remote.db.query(Poll).filter_by(thread_id=tid).one()
    assert [(o.name, o.votes) for o in poll.options] == [("Tea", 1), ("Coffee", 1)] and poll.voters_count == 2
    assert remote.db.query(Post).filter_by(thread_id=tid).count() == 0       # votes aren't replies

    # A vote's id must be on the voter's own server.
    act = _vote_act(remote.masto, ap_id, "Tea")
    act["object"]["id"] = "https://elsewhere.example/v/1"
    from fedibbs.ap import inbox
    inbox.handle(remote.db, act, remote.masto)
    remote.db.commit()
    remote.db.expire_all()
    assert remote.db.query(Poll).filter_by(thread_id=tid).one().voters_count == 2


def test_poll_from_another_server(make_client, remote):
    from fedibbs.models import Delivery, Thread
    from fedibbs.ap.serialize import POLL_FALLBACK_MARK
    page_id = f"https://other.example/t/{remote.n}"

    def page(counts, voters, closed=False):
        obj = {"type": "Page", "id": page_id, "attributedTo": remote.other.ap_id, "audience": remote.group.ap_id,
               "to": [remote.group.ap_id, PUBLIC], "name": "Best season?", "mediaType": "text/html",
               "content": "<p>Vote!</p>" + POLL_FALLBACK_MARK + "choose one):</p><ul><li>Spring</li></ul>"
                          '<p><a href="https://other.example/t/1">Vote on other.example</a></p>',
               "published": "2026-12-01T00:00:00Z",
               "oneOf": [{"type": "Note", "name": n, "replies": {"type": "Collection", "totalItems": c}}
                         for n, c in zip(("Spring", "Summer", "Autumn"), counts)],
               "votersCount": voters, "endTime": "2099-01-01T00:00:00Z"}
        if closed:
            obj["closed"] = "2026-12-05T00:00:00Z"
            obj["endTime"] = "2026-12-05T00:00:00Z"
        return obj

    def announce(kind, obj):
        remote.send({"type": "Announce", "id": f"{remote.group.ap_id}/a/{_uid()}", "actor": remote.group.ap_id,
                     "to": [PUBLIC], "object": {"type": kind, "id": f"{page_id}/{kind}/{_uid()}",
                                                "actor": remote.other.ap_id, "to": [PUBLIC], "object": obj}},
                    remote.group)

    announce("Create", page([3, 1, 0], 4))
    tid = remote.db.query(Thread).filter_by(ap_id=page_id).one().id
    c = make_client()
    c.post("/login", data={"username": remote.reader.username, "password": "password123",
                           "csrf": re.search(r'name="csrf" value="([^"]+)"', c.get("/login").text).group(1)})
    tok = re.search(r'name="csrf" value="([^"]+)"', c.get("/").text).group(1)
    html = c.get(f"/t/{tid}").text
    assert "<p>Vote!</p>" in html and "Poll (" not in html            # the text fallback is stripped
    assert "goes to other.example" in html
    opts = _options(c, tid)
    assert list(opts) == ["Spring", "Summer", "Autumn"]
    assert "4 people voted" in c.get(f"/t/{tid}?poll=results").text

    c.post(f"/t/{tid}/vote", data={"option": opts["Summer"], "csrf": tok})
    sent = [json.loads(d.payload) for d in remote.db.query(Delivery).filter_by(inbox=remote.other.inbox)]
    votes = [a for a in sent if a["type"] == "Create" and a["object"].get("name") == "Summer"]
    assert len(votes) == 1
    note = votes[0]["object"]
    assert note["inReplyTo"] == page_id and note["to"] == [remote.other.ap_id] and "content" not in note
    page_html = c.get(f"/t/{tid}").text
    assert _results(page_html)[1] == ("Summer", "40") and "can't be changed" in page_html
    r = c.post(f"/t/{tid}/vote", data={"option": opts["Spring"], "csrf": tok}, follow_redirects=True)
    assert "already voted" in r.text

    # The server's own counts win when it sends them; a closed poll shows as closed.
    announce("Update", page([3, 2, 0], 5, closed=True))
    page_html = c.get(f"/t/{tid}").text
    assert "Closed" in page_html and "5 people voted" in page_html and _results(page_html)[1] == ("Summer", "40")
