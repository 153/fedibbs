"""Private moderator notes about users."""

import re

from conftest import register


def test_moderator_notes(make_client):
    from fedibbs.db import session_scope
    from fedibbs.models import User
    admin, mod, member, target = make_client(), make_client(), make_client(), make_client()
    atok = register(admin, "nt_admin")
    mtok = register(mod, "nt_mod")
    utok = register(member, "nt_member")
    register(target, "nt_target")
    with session_scope() as db:
        db.query(User).filter_by(username="nt_admin", local=True).one().is_admin = True
    admin.post("/new-subforum", data={"name": "ntforum", "title": "Notes", "csrf": atok})
    admin.post("/f/ntforum/mod/moderators", data={"target": "nt_mod", "csrf": atok})

    # Members don't see notes and can't add them.
    assert "Moderator notes" not in member.get("/u/nt_target").text
    member.post("/u/nt_target/notes", data={"body": "sneaky", "csrf": utok})
    assert "sneaky" not in admin.get("/u/nt_target").text

    mod.post("/u/nt_target/notes", data={"body": "Warned about spam links", "csrf": mtok})
    page = admin.get("/u/nt_target").text
    assert "Warned about spam links" in page and "nt_mod" in page.split("Moderator notes", 1)[1]
    assert "Warned about spam links" not in member.get("/u/nt_target").text
    assert "Warned about spam links" not in target.get("/u/nt_target").text

    # The note count shows next to the user in the reports queue.
    thread = target.post("/f/ntforum/new", data={"title": "Hi", "body": "spammy", "csrf": csrf(target)}).headers["location"]
    member.post(f"{thread}/report", data={"reason": "spam", "csrf": utok})
    assert ">1 note</a>" in mod.get("/reports").text
    rid = re.search(r'id="r(\d+)"', mod.get("/reports").text).group(1)
    mod.post(f"/reports/{rid}", data={"action": "dismiss", "csrf": mtok})   # leave no open reports behind

    # Only the author or an admin can delete a note.
    nid = re.search(r'/u/nt_target/notes/(\d+)/delete', mod.get("/u/nt_target").text).group(1)
    other_mod = make_client()
    otok = register(other_mod, "nt_mod2")
    admin.post("/f/ntforum/mod/moderators", data={"target": "nt_mod2", "csrf": atok})
    other_mod.post(f"/u/nt_target/notes/{nid}/delete", data={"csrf": otok})
    assert "Warned about spam links" in admin.get("/u/nt_target").text
    admin.post(f"/u/nt_target/notes/{nid}/delete", data={"csrf": atok})
    assert "Warned about spam links" not in admin.get("/u/nt_target").text


def csrf(client):
    from conftest import csrf_of
    return csrf_of(client.get("/").text)
