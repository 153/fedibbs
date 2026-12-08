"""Word filters, holding new accounts' first posts for approval, and the posting interval."""

import re

import pytest
from conftest import csrf_of, register


@pytest.fixture
def setting():
    """Change settings for one test and put them back afterwards."""
    from fedibbs.config import settings
    old = {}

    def set_(**values):
        for k, v in values.items():
            old.setdefault(k, getattr(settings, k))
            setattr(settings, k, v)
    yield set_
    for k, v in old.items():
        setattr(settings, k, v)


def _setup(make_client, prefix):
    from fedibbs.db import session_scope
    from fedibbs.models import User
    admin, member = make_client(), make_client()
    atok = register(admin, f"{prefix}_admin")
    mtok = register(member, f"{prefix}_member")
    with session_scope() as db:
        db.query(User).filter_by(username=f"{prefix}_admin", local=True).one().is_admin = True
    admin.post("/new-subforum", data={"name": f"{prefix}forum", "title": "Filters", "csrf": atok})
    return admin, atok, member, mtok, f"/f/{prefix}forum"


def _report_id(page: str, text: str) -> str:
    """The id of the report card in the queue that mentions `text`."""
    for m in re.finditer(r'<article class="card report" id="r(\d+)">(.*?)</article>', page, re.S):
        if text in m.group(2):
            return m.group(1)
    raise AssertionError(f"no report mentioning {text!r}")


def test_word_matching():
    from fedibbs.filters import first_match
    assert first_match(["spam*"], "I am a Spammer") == "Spammer"
    assert first_match(["buy now"], "please BUY\n now!") == "BUY\n now"
    assert first_match(["ass"], "a class act") is None
    assert first_match([], "anything") is None


def test_words_setting_parses_lines():
    from fedibbs.config import OPTIONS
    opt = next(o for o in OPTIONS if o.key == "blocked_words")
    assert opt.parse("Spam\n  buy   now \n\nspam") == ["spam", "buy now"]
    assert opt.display(["spam", "buy now"]) == "spam\nbuy now"


def test_blocked_words(make_client, setting):
    admin, atok, member, mtok, sf = _setup(make_client, "bw")
    setting(blocked_words=["casino*"])
    r = member.post(f"{sf}/new", data={"title": "Hello", "body": "Visit my CASINOS", "csrf": mtok})
    assert r.status_code == 400 and "allowed here" in r.text
    r = member.post(f"{sf}/new", data={"title": "Hello", "body": "fine", "csrf": mtok})
    thread = r.headers["location"]
    member.post(f"{thread}/reply", data={"body": "casino time", "csrf": mtok})
    assert "casino time" not in admin.get(thread).text
    # Editing it in is refused too; moderators are exempt.
    tid = thread.split("/")[-1]
    r = member.post(f"/t/{tid}/edit", data={"title": "Hello", "body": "now a casino", "csrf": mtok})
    assert "now a casino" not in admin.get(thread).text
    admin.post(f"{thread}/reply", data={"body": "casino talk is banned here", "csrf": atok})
    assert "casino talk is banned here" in member.get(thread).text


def test_held_words_and_approval(make_client, setting):
    admin, atok, member, mtok, sf = _setup(make_client, "hw")
    other = make_client()
    register(other, "hw_other")
    setting(held_words=["crypto"])
    r = member.post(f"{sf}/new", data={"title": "Crypto tips", "body": "hello", "csrf": mtok})
    thread = r.headers["location"]
    page = member.get(thread).text
    assert "waiting for a moderator" in page and "Waiting for approval" in page
    assert other.get(thread).status_code == 410                       # hidden from everyone else
    assert "Crypto tips" not in other.get(sf).text
    assert "Crypto tips" not in other.get("/search", params={"q": "crypto"}).text

    queue = admin.get("/reports").text
    rid = _report_id(queue, "Crypto tips")
    card = queue.split(f'id="r{rid}"', 1)[1].split("</article>", 1)[0]
    assert "Held for approval" in card and "Contains “Crypto”" in card and "Mark resolved" not in card
    admin.post(f"/reports/{rid}", data={"action": "resolve", "csrf": atok})   # not allowed for held posts
    assert other.get(thread).status_code == 410
    admin.post(f"/reports/{rid}", data={"action": "approve", "csrf": atok})
    assert "Crypto tips" in other.get(thread).text and "Crypto tips" in other.get(sf).text
    assert "Crypto tips" in other.get("/search", params={"q": "crypto"}).text
    assert "Crypto tips" not in admin.get("/reports").text

    # A held reply: its author and moderators see it, others don't; rejecting deletes it.
    member.post(f"{thread}/reply", data={"body": "more crypto", "csrf": mtok})
    assert "more crypto" in member.get(thread).text and "more crypto" in admin.get(thread).text
    assert "more crypto" not in other.get(thread).text
    rid = _report_id(admin.get("/reports").text, "more crypto")
    admin.post(f"/reports/{rid}", data={"action": "delete", "reason": "", "csrf": atok})
    assert "more crypto" not in member.get(thread).text

    # Editing a held word into an approved post reports it instead of hiding it.
    tid = thread.split("/")[-1]
    member.post(f"/t/{tid}/edit", data={"title": "Crypto tips", "body": "edited", "csrf": mtok})
    assert "flagged by the word filter" in admin.get("/reports").text
    assert "edited" in other.get(thread).text
    rid = _report_id(admin.get("/reports").text, "flagged by the word filter")
    admin.post(f"/reports/{rid}", data={"action": "dismiss", "csrf": atok})   # leave no open reports behind


def test_new_account_posts_held(make_client, setting):
    admin, atok, member, mtok, sf = _setup(make_client, "na")
    setting(new_account_held_posts=1)
    thread = member.post(f"{sf}/new", data={"title": "First post", "body": "hi", "csrf": mtok}).headers["location"]
    assert "first 1 post is checked by a moderator" in admin.get("/reports").text
    # They can still edit or withdraw it while it waits.
    tid = thread.split("/")[-1]
    member.post(f"/t/{tid}/edit", data={"title": "First post", "body": "hi there", "csrf": mtok})
    assert "hi there" in admin.get(thread).text
    rid = _report_id(admin.get("/reports").text, "hi there")
    admin.post(f"/reports/{rid}", data={"action": "approve", "csrf": atok})
    # Once one post has been approved, the next isn't held.
    member.post(f"{thread}/reply", data={"body": "second post", "csrf": mtok})
    assert "second post" in admin.get(thread).text and "second post" not in admin.get("/reports").text


def test_post_interval(make_client, setting):
    admin, atok, member, mtok, sf = _setup(make_client, "pi")
    thread = member.post(f"{sf}/new", data={"title": "Quick", "body": "one", "csrf": mtok}).headers["location"]
    setting(post_interval_seconds=60)
    member.post(f"{thread}/reply", data={"body": "too fast", "csrf": mtok})
    assert "too fast" not in admin.get(thread).text
    assert "posting too quickly" in member.get(thread).text
    admin.post(f"{thread}/reply", data={"body": "mods can", "csrf": atok})
    admin.post(f"{thread}/reply", data={"body": "mods can again", "csrf": atok})
    assert "mods can again" in member.get(thread).text
