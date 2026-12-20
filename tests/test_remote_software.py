"""What running against real Mastodon, Lemmy and Mbin servers turned up."""

import base64
import hashlib
import json
import time

import pytest
from starlette.datastructures import Headers

from test_remote_moderators import PUBLIC, env  # noqa: F401  (a fixture)

AP = {"Accept": "application/activity+json"}


# ---- HTTP Message Signatures (RFC 9421) ---------------------------------------------------------

@pytest.fixture(scope="module")
def keys():
    from fedibbs.security import generate_keypair
    return generate_keypair()


def _signed(private_pem, body=b'{"type":"Follow"}', created=None, alg='', uri=None,
            components=("@method", "@target-uri", "content-digest")):
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import padding

    from fedibbs.config import settings
    digest = f"sha-256=:{base64.b64encode(hashlib.sha256(body).digest()).decode()}:"
    known = {"@method": "POST", "@target-uri": uri or f"{settings.base_url.rstrip('/')}/inbox?x=1",
             "content-digest": digest}
    params = (f"({' '.join(chr(34) + c + chr(34) for c in components)});created={created or int(time.time())}"
              f';keyid="https://m.example/u/z#main-key"{alg}')
    text = "\n".join([*(f'"{c}": {known[c]}' for c in components), f'"@signature-params": {params}'])
    key = serialization.load_pem_private_key(private_pem.encode(), None)
    signature = base64.b64encode(key.sign(text.encode(), padding.PKCS1v15(), hashes.SHA256())).decode()
    return {"content-digest": digest, "signature-input": f"sig1={params}", "signature": f"sig1=:{signature}:"}


def _verify(headers, public_pem, body=b'{"type":"Follow"}', method="POST", path="/inbox?x=1"):
    from fedibbs.ap.signatures import verify_request
    return verify_request(method, path, Headers(headers), body, lambda key_id, refresh: public_pem)


def test_message_signature_is_verified(keys):
    private, public = keys
    assert _verify(_signed(private), public) == "https://m.example/u/z#main-key"
    assert _verify(_signed(private, alg=';alg="rsa-v1_5-sha256"'), public)


def test_bad_message_signatures_are_refused(keys):
    from fedibbs.ap.signatures import SignatureError
    from fedibbs.security import generate_keypair
    private, public = keys
    good = _signed(private)
    body = b'{"type":"Delete"}'
    digest = f"sha-256=:{base64.b64encode(hashlib.sha256(body).digest()).decode()}:"
    refused = [
        (good, {"body": body}),                                            # another body
        ({**good, "content-digest": digest}, {"body": body}),              # and its digest to match
        (good, {"method": "PUT"}),
        (good, {"path": "/u/alice/inbox"}),
        (good, {"public_pem": generate_keypair()[1]}),
        (_signed(private, uri="https://elsewhere.example/inbox?x=1"), {}),  # meant for another server
        (_signed(private, created=int(time.time()) - 2 * 86400), {}),
        (_signed(private, alg=f";expires={int(time.time()) - 60}"), {}),
        (_signed(private, alg=';alg="hmac-sha256"'), {}),
        (_signed(private, components=("@method", "@target-uri")), {}),     # the body isn't covered
        (_signed(private, components=("@target-uri", "content-digest")), {}),
        (_signed(private, components=("@method", "content-digest")), {}),
        ({**good, "signature-input": "nonsense"}, {}),
    ]
    for headers, change in refused:
        with pytest.raises(SignatureError):
            _verify(headers, **{"public_pem": public, **change})


# ---- this server's own accounts -----------------------------------------------------------------

def test_the_servers_own_accounts_can_be_looked_up(make_client):
    from fedibbs.config import settings
    c = make_client()
    for name, path in ((settings.domain, "/actor"), ("reports.bot", "/actor/reports")):
        r = c.get("/.well-known/webfinger", params={"resource": f"acct:{name}@{settings.domain}"})
        assert r.status_code == 200, r.text
        href = r.json()["links"][0]["href"]
        assert href.endswith(path)
        actor = c.get(path, headers=AP).json()
        assert actor["id"] == href and actor["publicKey"]["owner"] == href
    assert c.get("/actor/reports", headers=AP).json()["type"] == "Service"


def test_the_front_page_describes_the_site_to_servers(make_client):
    c = make_client()
    site = c.get("/", headers=AP)
    assert "activity+json" in site.headers["content-type"]
    assert site.json()["type"] == "Application" and site.json()["id"].endswith("/") and site.json()["published"]
    assert "text/html" in c.get("/", headers={"Accept": "text/html"}).headers["content-type"]


# ---- followers on servers without groups ---------------------------------------------------------

def _sent(e, after=0):
    """(type, actor, object) of what was queued for the follower's server."""
    from fedibbs.models import Delivery
    e.db.expire_all()
    out = []
    for d in e.db.query(Delivery).filter(Delivery.id > after, Delivery.inbox.contains(e.host)).order_by(Delivery.id):
        act = json.loads(d.payload)
        out.append((act["type"], act["actor"], act["object"]))
    return out


def _last(e):
    from sqlalchemy import func, select

    from fedibbs.models import Delivery
    return e.db.scalar(select(func.max(Delivery.id))) or 0


def _runs(e, software):
    from fedibbs.models import KnownInstance
    inst = e.db.query(KnownInstance).filter_by(domain=e.host).one_or_none()
    if inst is None:
        inst = KnownInstance(domain=e.host, source="seen")
        e.db.add(inst)
    inst.software = software
    e.db.commit()


def _start(e, title):
    r = e.member.post(f"/f/{e.sf.name}/new", data={"title": title, "body": "text", "csrf": e.mtok})
    return int(r.headers["location"].rsplit("/", 1)[1])


def test_mastodon_followers_get_boosts_edits_and_deletions(env):
    from fedibbs.models import Thread
    e = env
    _runs(e, "mastodon")
    mark = _last(e)
    tid = _start(e, "Boosted")
    ap_id = e.db.get(Thread, tid).ap_id
    assert ("Announce", e.sf.ap_id, ap_id) in _sent(e, mark)

    mark = _last(e)
    e.member.post(f"/t/{tid}/edit", data={"title": "Boosted", "body": "changed", "csrf": e.mtok})
    assert any(kind == "Update" and actor == e.author.ap_id for kind, actor, _ in _sent(e, mark))

    # A moderator deletes it: the boost is taken back, and the author's own server says it's gone.
    mark = _last(e)
    e.client.post(f"/t/{tid}/delete", data={"reason": "no", "csrf": e.tok})
    sent = _sent(e, mark)
    assert any(kind == "Undo" and actor == e.sf.ap_id and obj["type"] == "Announce" and obj["object"] == ap_id
               for kind, actor, obj in sent)
    assert ("Delete", e.author.ap_id, ap_id) in sent


def test_replies_to_people_on_mastodon_come_from_their_author(env):
    from fedibbs.models import Post
    e = env
    _runs(e, "mastodon")
    note = f"https://{e.host}/notes/1"
    e.send("Create", {"type": "Note", "id": note, "attributedTo": e.fan.ap_id, "content": "<p>question</p>",
                      "inReplyTo": e.thread.ap_id, "to": [PUBLIC]}, e.fan)
    question = e.db.query(Post).filter_by(ap_id=note).one()
    mark = _last(e)
    e.member.post(f"/t/{e.tid}/reply", data={"body": "answer", "parent_id": question.id, "csrf": e.mtok})
    mine = [obj for kind, actor, obj in _sent(e, mark) if kind == "Create" and actor == e.author.ap_id]
    assert len(mine) == 1 and mine[0]["inReplyTo"] == note
    assert e.fan.ap_id in [t.get("href") for t in mine[0]["tag"] if t["type"] == "Mention"]


def _pleroma_replies(obj):
    """The replies Pleroma finds in a thread: what its fix_replies keeps. A bare link counts for nothing."""
    replies = obj.get("replies")
    if not isinstance(replies, dict):
        return []
    first = replies.get("first")
    return (first.get("items") if isinstance(first, dict) else None) or replies.get("items") or []


def test_pleroma_gets_a_threads_replies_old_and_new(env):
    from fedibbs.models import Post
    e = env
    mark = _last(e)
    _runs(e, "mastodon")
    e.member.post(f"/t/{e.tid}/reply", data={"body": "first", "csrf": e.mtok})
    assert not any(kind == "Create" for kind, _, _ in _sent(e, mark))      # Mastodon looks for itself

    _runs(e, "pleroma")
    mark = _last(e)
    e.member.post(f"/t/{e.tid}/reply", data={"body": "second", "csrf": e.mtok})
    created = [(actor, obj) for kind, actor, obj in _sent(e, mark) if kind == "Create"]
    assert len(created) == 1 and created[0][0] == e.author.ap_id and created[0][1]["inReplyTo"] == e.thread.ap_id

    e.db.expire_all()
    ids = [p.ap_id for p in e.db.query(Post).filter_by(thread_id=e.tid, deleted=False).order_by(Post.id)]
    page = e.client.get(f"/t/{e.tid}", headers=AP).json()
    assert len(ids) >= 2 and _pleroma_replies(page) == ids


def test_servers_with_groups_get_only_the_groups_announcements(env):
    e = env
    _runs(e, "lemmy")
    mark = _last(e)
    tid = _start(e, "Not boosted")
    e.member.post(f"/t/{tid}/edit", data={"title": "Not boosted", "body": "changed", "csrf": e.mtok})
    e.client.post(f"/t/{tid}/delete", data={"reason": "no", "csrf": e.tok})
    sent = _sent(e, mark)
    assert len(sent) >= 3
    assert all(kind == "Announce" and isinstance(obj, dict) for kind, _, obj in sent)


# ---- replies that aren't addressed to the subforum, as Mastodon's aren't ------------------------

def _unaddressed_reply(e, text):
    """A reply from the troll naming neither the subforum nor its audience."""
    from fedibbs.ap import inbox
    from fedibbs.models import Post
    e.count += 1
    note = f"https://{e.host}/notes/t{e.count}"
    e.db.expire_all()
    try:
        inbox.handle(e.db, {
            "type": "Create", "id": f"{note}/activity", "actor": e.troll.ap_id, "to": [PUBLIC],
            "object": {"type": "Note", "id": note, "attributedTo": e.troll.ap_id, "to": [PUBLIC],
                       "content": f"<p>{text}</p>", "inReplyTo": e.thread.ap_id}}, e.troll)
    except inbox.InboxError:
        e.db.rollback()
    e.db.expire_all()
    return e.db.query(Post).filter_by(ap_id=note).count()


def test_a_lock_holds_for_replies_not_addressed_to_the_subforum(env):
    e = env
    assert _unaddressed_reply(e, "before") == 1
    e.client.post(f"/t/{e.tid}/lock", data={"lock": "true", "csrf": e.tok})
    assert _unaddressed_reply(e, "while locked") == 0
    e.client.post(f"/t/{e.tid}/lock", data={"lock": "false", "csrf": e.tok})
    assert _unaddressed_reply(e, "after") == 1


def test_a_ban_holds_for_replies_not_addressed_to_the_subforum(env):
    from fedibbs import services
    e = env
    services.ban_user(e.db, e.admin, e.sf, e.troll, "rude")
    e.db.commit()
    assert _unaddressed_reply(e, "still here") == 0


# ---- the rest -----------------------------------------------------------------------------------

def test_titles_of_threads_begun_by_a_mention():
    from fedibbs.ap.inbox import _title_from
    mention = '<span class="h-card"><a href="https://f.example/f/cats" class="u-url mention">@<span>cats</span></a></span>'
    assert _title_from(f"<p>{mention} My cat is fat</p><p>Look at him</p>") == "My cat is fat"
    assert _title_from("<p>One line<br>Another</p>") == "One line"


def test_lemmy_already_having_an_activity_is_no_failure(env, monkeypatch):
    from fedibbs.ap import delivery
    from fedibbs.models import Delivery
    e = env

    class Answer:
        status_code = 400
        text = ""

    class Client:
        def post(self, *a, **k):
            return Answer()
    monkeypatch.setattr(delivery, "client", lambda: Client())
    for text, status in ((f'{{"error":"unknown","message":"{delivery.ALREADY_THERE}"}}', True), ("other", False)):
        Answer.text = text
        d = Delivery(inbox=f"https://{e.host}/inbox", payload=json.dumps({"type": "Announce", "actor": e.sf.ap_id}),
                     signer_kind="subforum", signer_id=e.sf.id)
        e.db.add(d)
        e.db.commit()
        delivery._send(d.id)
        e.db.expire_all()
        assert (d.status == "done") is status


def test_locks_and_pins_from_a_remote_subforums_own_server(env):
    """Mbin's moderators send them themselves; nobody on a third server can."""
    from fedibbs.models import Subforum, Thread, User, utcnow
    e = env
    base = f"https://{e.host}"
    sf = Subforum(name="mag", domain=e.host, local=False, ap_id=f"{base}/m/mag", inbox=f"{base}/m/mag/inbox",
                  fetched_at=utcnow())
    other = User(username="other", domain=f"third{e.n}.example", local=False, fetched_at=utcnow(),
                 ap_id=f"https://third{e.n}.example/u/other", inbox=f"https://third{e.n}.example/inbox")
    e.db.add_all([sf, other])
    e.db.flush()
    t = Thread(subforum_id=sf.id, author_id=e.author.id, title="There", content_html="", local=True,
               ap_id=f"http://testserver/t/there{e.n}", url="http://testserver/t/there")
    e.db.add(t)
    e.db.commit()
    e.send("Lock", t.ap_id, e.mod)
    assert t.locked
    e.send("Undo", {"type": "Lock", "id": f"{base}/l/1", "actor": e.mod.ap_id, "object": t.ap_id}, e.mod)
    assert not t.locked
    e.send("Add", t.ap_id, e.mod, target=f"{sf.ap_id}/pinned/featured")
    assert t.pinned
    for kind, extra in (("Lock", {}), ("Remove", {"target": f"{sf.ap_id}/featured"})):
        try:
            e.send(kind, t.ap_id, other, **extra)
        except Exception:
            e.db.rollback()
    e.db.expire_all()
    assert t.pinned and not t.locked
