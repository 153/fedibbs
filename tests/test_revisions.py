"""Edit history: earlier versions are saved when a thread or reply is edited."""

import re

from conftest import csrf_of, register


def test_edit_history(make_client):
    from fedibbs.config import settings
    from fedibbs.db import session_scope
    from fedibbs.models import Revision, User
    author, mod, other = make_client(), make_client(), make_client()
    atok = register(author, "eh_author")
    mtok = register(mod, "eh_admin")
    otok = register(other, "eh_other")
    with session_scope() as db:
        db.query(User).filter_by(username="eh_admin", local=True).one().is_admin = True
    mod.post("/new-subforum", data={"name": "ehforum", "title": "History", "csrf": mtok})
    thread = author.post("/f/ehforum/new", data={"title": "First title", "body": "first text",
                                                  "csrf": atok}).headers["location"]
    tid = int(thread.rsplit("/", 1)[1].split("?")[0].split("#")[0])
    author.post(f"{thread}/reply", data={"body": "a reply", "csrf": atok})
    pid = int(re.search(r'id="p(\d+)"', author.get(thread).text).group(1))

    # Unedited: no history link, and no history page.
    assert "/history" not in author.get(thread).text
    assert author.get(f"/t/{tid}/history").status_code == 404

    author.post(f"/t/{tid}/edit", data={"title": "Second title", "body": "second text", "csrf": atok})
    author.post(f"/t/{tid}/edit", data={"title": "Second title", "body": "third text", "csrf": atok})
    author.post(f"/p/{pid}/edit", data={"body": "a better reply", "csrf": atok})
    with session_scope() as db:
        assert db.query(Revision).filter_by(thread_id=tid).count() == 2
        assert db.query(Revision).filter_by(post_id=pid).count() == 1

    page = author.get(f"/t/{tid}/history").text
    assert "First title" in page and "first text" in page and "second text" in page and "third text" in page
    assert page.index("second text") < page.index("first text")       # newest first
    assert "a reply" in author.get(f"/p/{pid}/history").text
    assert f"/t/{tid}/history" in author.get(thread).text and f"/p/{pid}/history" in author.get(thread).text

    # Moderators and admins see it; other members and visitors don't, unless the site allows it.
    assert "first text" in mod.get(f"/t/{tid}/history").text
    assert other.get(f"/t/{tid}/history").status_code == 404
    assert "/history" not in other.get(thread).text
    settings.edit_history_public = True
    try:
        assert "first text" in other.get(f"/t/{tid}/history").text
        assert f"/p/{pid}/history" in other.get(thread).text
    finally:
        settings.edit_history_public = False

    # Saving without changes adds nothing.
    author.post(f"/p/{pid}/edit", data={"body": "a better reply", "csrf": atok})
    with session_scope() as db:
        assert db.query(Revision).filter_by(post_id=pid).count() == 1
