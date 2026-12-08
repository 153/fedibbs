"""Categories: admins group this server's subforums under headings on the front page."""

import re

from conftest import register


def _admin(username):
    from fedibbs.db import session_scope
    from fedibbs.models import User
    with session_scope() as db:
        db.query(User).filter_by(username=username, local=True).one().is_admin = True


def _cat_ids(client):
    page = client.get("/admin/categories").text
    return {name: int(cid) for cid, name in
            re.findall(r'id="cat-(\d+)">\s*<div class="category-head">.*?name="name" value="([^"]*)"', page, re.S)}


def _sf_id(name):
    from fedibbs.db import session_scope
    from fedibbs.models import Subforum
    with session_scope() as db:
        return db.query(Subforum).filter_by(name=name, local=True).one().id


def _order(page, *words):
    """True if each word appears in the page, in this order."""
    spots = [page.find(w) for w in words]
    return all(s >= 0 for s in spots) and spots == sorted(spots)


def test_categories_group_the_front_page(make_client):
    a, b = make_client(), make_client()
    atok = register(a, "cat_admin")
    btok = register(b, "cat_user")
    _admin("cat_admin")
    for name in ("catone", "cattwo", "catthree", "catfour"):
        a.post("/new-subforum", data={"name": name, "title": f"Title {name}", "csrf": atok})

    # Only admins.
    assert b.get("/admin/categories").status_code == 403
    assert b.post("/admin/categories", data={"action": "create", "name": "Nope", "csrf": btok}).status_code == 403
    assert b.post(f"/admin/subforums/{_sf_id('catone')}/placement",
                  data={"action": "up", "csrf": btok}).status_code == 403

    # Create two; a blank name is refused.
    a.post("/admin/categories", data={"action": "create", "name": "  Main   talk ", "csrf": atok})
    a.post("/admin/categories", data={"action": "create", "name": "Chat", "csrf": atok})
    r = a.post("/admin/categories", data={"action": "create", "name": "   ", "csrf": atok}, follow_redirects=True)
    assert "Give the category a name" in r.text
    cats = _cat_ids(a)
    assert set(cats) == {"Main talk", "Chat"}

    # Empty categories don't show: the front page is a single plain list.
    home = a.get("/").text
    assert ">Subforum</th>" in home and "Main talk" not in home

    def place(sf, cat):
        a.post(f"/admin/subforums/{_sf_id(sf)}/placement",
               data={"action": "category", "category_id": str(cat) if cat else "", "csrf": atok})

    place("catone", cats["Main talk"])
    place("cattwo", cats["Main talk"])
    place("catthree", cats["Chat"])
    home = a.get("/").text
    assert _order(home, ">Main talk<", "Title catone", "Title cattwo", ">Chat<", "Title catthree", ">Other<",
                  "Title catfour")
    assert ">Subforum</th>" not in home

    # Reorder subforums within a category, and the categories themselves.
    a.post(f"/admin/subforums/{_sf_id('cattwo')}/placement", data={"action": "up", "csrf": atok})
    a.post("/admin/categories", data={"action": "up", "category_id": cats["Chat"], "csrf": atok})
    home = a.get("/").text
    assert _order(home, ">Chat<", "Title catthree", ">Main talk<", "Title cattwo", "Title catone", ">Other<")
    # Moving the first one up again changes nothing.
    a.post("/admin/categories", data={"action": "up", "category_id": cats["Chat"], "csrf": atok})
    assert _order(a.get("/").text, ">Chat<", ">Main talk<")

    # Rename; delete puts the subforums under Other (they aren't deleted).
    a.post("/admin/categories", data={"action": "rename", "category_id": cats["Main talk"], "name": "Front room",
                                      "csrf": atok})
    a.post("/admin/categories", data={"action": "delete", "category_id": cats["Chat"], "csrf": atok})
    home = a.get("/").text
    assert ">Chat<" not in home and "Main talk" not in home
    assert _order(home, ">Front room<", "Title cattwo", ">Other<", "Title catthree")
    assert a.get("/f/catthree").status_code == 200

    # Back to uncategorized; with no categories in use the plain list returns.
    place("catone", None)
    place("cattwo", None)
    a.post("/admin/categories", data={"action": "delete", "category_id": cats["Main talk"], "csrf": atok})
    home = a.get("/").text
    assert ">Subforum</th>" in home and ">Other<" not in home
    assert _cat_ids(a) == {}
