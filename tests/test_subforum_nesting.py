"""Subforums inside subforums, bulk moderation and thread tags."""

from conftest import csrf_of, register
from test_polls import _uid


def _admin(client, name):
    from fedibbs.db import SessionLocal
    from fedibbs.models import User
    tok = register(client, name)
    with SessionLocal() as db:
        db.query(User).filter_by(username=name, local=True).one().is_admin = True
        db.commit()
    return tok


def _new_sf(client, tok, name, parent_id=None):
    data = {"name": name, "title": name.title(), "description": "", "csrf": tok}
    if parent_id:
        data["parent_id"] = str(parent_id)
    return client.post("/new-subforum", data=data)


def _sf(name):
    from fedibbs.db import SessionLocal
    from fedibbs.models import Subforum
    with SessionLocal() as db:
        sf = db.query(Subforum).filter_by(name=name, local=True).one()
        db.expunge(sf)
        return sf


def test_subforums_inside_subforums(make_client):
    n = _uid()
    a = make_client()
    tok = _admin(a, f"nestadmin{n}")
    assert _new_sf(a, tok, f"games{n}").status_code == 303
    games = _sf(f"games{n}")
    r = _new_sf(a, tok, f"chess{n}", games.id)
    assert r.status_code == 303 and r.headers["location"] == f"/f/chess{n}"
    chess = _sf(f"chess{n}")
    assert chess.parent_id == games.id
    # The front page lists it under its parent, not as a forum of its own.
    home = make_client().get("/").text
    row = home[home.index(f'href="/f/games{n}"'):]
    row = row[:row.index("</tr>")]
    assert "Subforums:" in row and f'href="/f/chess{n}"' in row
    assert home.count(f'href="/f/chess{n}"') == 1
    # The parent's page lists it above the threads; its own page has the parent in its breadcrumbs.
    page = make_client().get(f"/f/games{n}").text
    assert '<table class="forums subforums">' in page and f'href="/f/chess{n}"' in page
    crumbs = make_client().get(f"/f/chess{n}").text.split('<div class="crumbs">')[1].split("</div>")[0]
    assert f'<a href="/f/games{n}">Games{n}</a>' in crumbs and crumbs.rstrip().endswith(f"Chess{n}")
    # Deeper, then a loop and the depth limit are refused.
    assert _new_sf(a, tok, f"openings{n}", chess.id).status_code == 303
    openings = _sf(f"openings{n}")
    tok = csrf_of(a.get(f"/f/games{n}/mod").text)
    a.post(f"/f/games{n}/mod/parent", data={"parent_id": str(openings.id), "csrf": tok})
    assert _sf(f"games{n}").parent_id is None
    assert "go inside itself" in a.get(f"/f/games{n}/mod").text
    parent = openings
    for i in range(2):
        assert _new_sf(a, tok, f"deep{i}x{n}", parent.id).status_code == 303
        parent = _sf(f"deep{i}x{n}")
    r = _new_sf(a, tok, f"toodeep{n}", parent.id)
    assert r.status_code == 400 and "at most 4 levels" in r.text


def test_only_moderators_nest_and_a_deleted_parent_frees_its_subforums(make_client):
    from fedibbs.db import SessionLocal
    from fedibbs.models import Subforum
    n = _uid()
    a = make_client()
    atok = _admin(a, f"nestadm{n}")
    _new_sf(a, atok, f"hobby{n}")
    hobby = _sf(f"hobby{n}")
    u = make_client()
    utok = register(u, f"nester{n}")
    # Someone who doesn't moderate it can't put a new subforum inside, nor see it offered.
    assert f'value="{hobby.id}"' not in u.get("/new-subforum").text
    r = _new_sf(u, utok, f"mine{n}", hobby.id)
    assert r.status_code == 400 and "only put subforums inside ones you moderate" in r.text
    # Their own subforum can't be moved into it either.
    assert _new_sf(u, utok, f"mine{n}").status_code == 303
    u.post(f"/f/mine{n}/mod/parent", data={"parent_id": str(hobby.id), "csrf": utok})
    assert _sf(f"mine{n}").parent_id is None
    # The admin can, from the Categories page; and only the parent's moderators can take it out.
    mine = _sf(f"mine{n}")
    a.post(f"/admin/subforums/{mine.id}/placement", data={"action": "category", "category_id": f"in-{hobby.id}",
                                                         "csrf": atok})
    assert _sf(f"mine{n}").parent_id == hobby.id
    assert "Only the moderators of" in u.get(f"/f/mine{n}/mod").text
    u.post(f"/f/mine{n}/mod/parent", data={"parent_id": "", "csrf": utok})
    assert _sf(f"mine{n}").parent_id == hobby.id
    # A deleted parent's subforums go back on the front page, and return when it's restored.
    with SessionLocal() as db:
        db.get(Subforum, hobby.id).deleted = True
        db.commit()
    assert f'href="/f/mine{n}"' in make_client().get("/").text
    with SessionLocal() as db:
        db.get(Subforum, hobby.id).deleted = False
        db.commit()
    home = make_client().get("/").text
    assert "Subforums:" in home.split(f'href="/f/hobby{n}"')[1].split("</tr>")[0]
    # Moving it to a category takes it out of its parent.
    a.post(f"/admin/subforums/{mine.id}/placement", data={"action": "category", "category_id": "", "csrf": atok})
    assert _sf(f"mine{n}").parent_id is None


def test_bulk_moderation(make_client):
    from fedibbs.db import SessionLocal
    from fedibbs.models import ModLogEntry, Thread
    n = _uid()
    a = make_client()
    tok = _admin(a, f"bulkadmin{n}")
    _new_sf(a, tok, f"busy{n}")
    _new_sf(a, tok, f"archive{n}")
    u = make_client()
    utok = register(u, f"bulkreader{n}")
    ids = []
    for i in range(4):                       # the first by someone else, so deleting it is logged
        c, t = (u, utok) if i == 0 else (a, tok)
        r = c.post(f"/f/busy{n}/new", data={"title": f"Thread {i}", "body": "x", "csrf": t})
        ids.append(int(r.headers["location"].rsplit("/", 1)[1]))
    # Closed until the moderator opens it (the icon, or ?select=1 without scripts); readers have neither.
    assert 'class="primary bulk-closed"' in a.get(f"/f/busy{n}").text
    assert 'data-bulk-toggle' in a.get(f"/f/busy{n}").text
    assert 'bulk-closed' not in a.get(f"/f/busy{n}?select=1").text
    assert 'data-bulk-toggle' not in u.get(f"/f/busy{n}").text and 'id="bulk"' not in u.get(f"/f/busy{n}").text
    page = a.get(f"/f/busy{n}").text
    assert 'form id="bulk"' in page and page.count('class="bulk-pick"') == 4
    # Not for readers who don't moderate it.
    assert 'form id="bulk"' not in u.get(f"/f/busy{n}").text
    u.post(f"/f/busy{n}/bulk", data={"action": "lock", "thread_id": ids, "csrf": utok})

    def state():
        with SessionLocal() as db:
            return {t.id: (t.locked, t.pinned, t.deleted, t.subforum.name) for t in
                    db.query(Thread).filter(Thread.id.in_(ids))}
    assert not any(s[0] for s in state().values())
    # Lock two (one twice: counted once), pin one, move one, delete one with a reason.
    a.post(f"/f/busy{n}/bulk", data={"action": "lock", "thread_id": [ids[0], ids[1], ids[1]], "csrf": tok})
    assert "Locked 2 threads." in a.get(f"/f/busy{n}").text
    a.post(f"/f/busy{n}/bulk", data={"action": "pin", "thread_id": [ids[2]], "csrf": tok})
    archive = _sf(f"archive{n}")
    a.post(f"/f/busy{n}/bulk", data={"action": "move", "to": str(archive.id), "thread_id": [ids[3]],
                                     "reason": "old", "csrf": tok})
    assert f"Moved 1 thread to Archive{n}." in a.get(f"/f/busy{n}").text
    a.post(f"/f/busy{n}/bulk", data={"action": "delete", "thread_id": [ids[0]], "reason": "spam", "csrf": tok})
    s = state()
    assert s[ids[0]][2] and s[ids[1]][0] and s[ids[2]][1] and s[ids[3]][3] == f"archive{n}"
    with SessionLocal() as db:
        reasons = [e.reason for e in db.query(ModLogEntry).filter_by(action="delete_thread")
                   if e.target.endswith(f"/t/{ids[0]}")]
    assert reasons == ["spam"]
    # Threads from another subforum are ignored; nothing selected or no action is an error.
    a.post(f"/f/busy{n}/bulk", data={"action": "unlock", "thread_id": [ids[3]], "csrf": tok})
    assert "Nothing changed" in a.get(f"/f/busy{n}").text
    a.post(f"/f/busy{n}/bulk", data={"action": "lock", "csrf": tok})
    assert "Select some threads first." in a.get(f"/f/busy{n}").text
    a.post(f"/f/busy{n}/bulk", data={"action": "move", "thread_id": [ids[1]], "csrf": tok})
    assert "Choose where to move them." in a.get(f"/f/busy{n}").text


def test_bulk_moderation_of_replies(make_client):
    from fedibbs.db import SessionLocal
    from fedibbs.models import Post, SubforumBan
    n = _uid()
    a = make_client()
    tok = _admin(a, f"replymod{n}")
    _new_sf(a, tok, f"chatty{n}")
    r = a.post(f"/f/chatty{n}/new", data={"title": "Talk", "body": "x", "csrf": tok})
    t = int(r.headers["location"].rsplit("/", 1)[1])
    s1, s2 = make_client(), make_client()
    k1, k2 = register(s1, f"spam1{n}"), register(s2, f"spam2{n}")
    for c, k in ((s1, k1), (s1, k1), (s2, k2), (a, tok)):
        c.post(f"/t/{t}/reply", data={"body": "buy now", "csrf": k})
    with SessionLocal() as db:
        ids = [p.id for p in db.query(Post).filter_by(thread_id=t).order_by(Post.id)]
    page = a.get(f"/t/{t}").text
    assert 'data-bulk-toggle' in page and 'class="bulk-closed"' in page and f'name="post_id" value="{ids[0]}"' in page
    assert 'data-bulk-toggle' not in s1.get(f"/t/{t}").text
    s1.post(f"/t/{t}/bulk", data={"action": "delete", "post_id": ids[:2], "csrf": k1})
    with SessionLocal() as db:
        assert not any(db.get(Post, i).deleted for i in ids)
    # Ban the spammers (once each; the moderator can't ban themselves), then delete their replies.
    a.post(f"/t/{t}/bulk", data={"action": "ban", "post_id": ids, "duration": "1w", "reason": "spam", "csrf": tok})
    flashes = a.get(f"/t/{t}").text
    assert "Banned 2 people from this subforum." in flashes and "You cannot ban yourself." in flashes
    a.post(f"/t/{t}/bulk", data={"action": "delete", "post_id": ids[:3], "reason": "spam", "csrf": tok})
    assert "Deleted 3 replies." in a.get(f"/t/{t}").text
    with SessionLocal() as db:
        assert [db.get(Post, i).deleted for i in ids] == [True, True, True, False]
        assert db.query(SubforumBan).filter_by(subforum_id=_sf(f"chatty{n}").id).count() == 2
    a.post(f"/t/{t}/bulk", data={"action": "approve", "post_id": ids, "csrf": tok})
    assert "Nothing changed" in a.get(f"/t/{t}").text


def test_thread_tags(make_client):
    from fedibbs.db import SessionLocal
    from fedibbs.models import SubforumTag, Thread
    n = _uid()
    a = make_client()
    tok = _admin(a, f"tagadmin{n}")
    _new_sf(a, tok, f"tagged{n}")
    _new_sf(a, tok, f"other{n}")
    for name, colour in (("Question", "blue"), ("Review", "green"), ("question", "red")):
        a.post(f"/f/tagged{n}/mod/tags", data={"action": "add", "name": name, "colour": colour, "csrf": tok})
    assert "already a tag called question" in a.get(f"/f/tagged{n}/mod").text
    sf = _sf(f"tagged{n}")
    with SessionLocal() as db:
        q, rv = [t.id for t in db.query(SubforumTag).filter_by(subforum_id=sf.id).order_by(SubforumTag.position)]
    u = make_client()
    utok = register(u, f"tagger{n}")
    form = u.get(f"/f/tagged{n}/new").text
    assert f'<option value="{q}">Question</option>' in form
    r = u.post(f"/f/tagged{n}/new", data={"title": "How do I castle?", "body": "x", "tag_id": str(q), "csrf": utok})
    asked = int(r.headers["location"].rsplit("/", 1)[1])
    r = u.post(f"/f/tagged{n}/new", data={"title": "Untagged", "body": "x", "csrf": utok})
    plain = int(r.headers["location"].rsplit("/", 1)[1])
    # Shown before the title, linking to the filtered list, which shows only those threads.
    page = make_client().get(f"/f/tagged{n}").text
    assert f'<a class="thread-tag c-blue" href="/f/tagged{n}?tag={q}"' in page
    filtered = make_client().get(f"/f/tagged{n}?tag={q}").text
    assert f'href="/t/{asked}"' in filtered and f'href="/t/{plain}"' not in filtered
    assert "No threads tagged Review" in make_client().get(f"/f/tagged{n}?tag={rv}").text
    # Tagging an untagged thread from its page (this once failed with a server error).
    u.post(f"/t/{plain}/tag", data={"tag_id": str(rv), "csrf": utok})
    assert "Tagged it Review." in u.get(f"/t/{plain}").text
    u.post(f"/t/{plain}/tag", data={"tag_id": "", "csrf": utok})
    # The author can change their thread's tag (the message names the new one); someone else can't.
    u.post(f"/t/{asked}/tag", data={"tag_id": str(rv), "csrf": utok})
    assert "Tagged it Review." in u.get(f"/t/{asked}").text
    other = make_client()
    otok = register(other, f"nottagger{n}")
    other.post(f"/t/{asked}/tag", data={"tag_id": "", "csrf": otok})
    with SessionLocal() as db:
        assert db.get(Thread, asked).tag_id == rv
    # The edit form offers the tag too.
    edit = u.get(f"/t/{asked}/edit").text
    assert f'<option value="{rv}" selected>Review</option>' in edit
    u.post(f"/t/{asked}/edit", data={"title": "How do I castle?", "body": "x", "tag_id": str(q), "csrf": utok})
    with SessionLocal() as db:
        assert db.get(Thread, asked).tag_id == q
    u.post(f"/t/{asked}/edit", data={"title": "How do I castle?", "body": "x", "tag_id": str(rv), "csrf": utok})
    # Required tags: a reader's untagged thread is refused; moderators may skip it.
    a.post(f"/f/tagged{n}/mod/tags", data={"action": "require", "on": "true", "csrf": tok})
    r = u.post(f"/f/tagged{n}/new", data={"title": "No tag", "body": "x", "csrf": utok})
    assert r.status_code == 400 and "Choose a tag for your thread." in r.text
    assert a.post(f"/f/tagged{n}/new", data={"title": "Mod post", "body": "x", "csrf": tok}).status_code == 303
    # A tag from another subforum is refused.
    a.post(f"/f/other{n}/mod/tags", data={"action": "add", "name": "Elsewhere", "csrf": tok})
    with SessionLocal() as db:
        elsewhere = db.query(SubforumTag).filter_by(name="Elsewhere").order_by(SubforumTag.id.desc()).first().id
    r = u.post(f"/f/tagged{n}/new", data={"title": "Wrong", "body": "x", "tag_id": str(elsewhere), "csrf": utok})
    assert r.status_code == 400 and "belongs to another subforum" in r.text
    # Bulk tagging, then deleting the tag leaves its threads untagged; moving a thread drops its tag.
    a.post(f"/f/tagged{n}/bulk", data={"action": "tag", "tag_id": str(q), "thread_id": [asked, plain], "csrf": tok})
    assert "Tagged 2 threads Question." in a.get(f"/f/tagged{n}").text
    a.post(f"/f/tagged{n}/bulk", data={"action": "move", "to": str(_sf(f"other{n}").id), "thread_id": [plain],
                                       "csrf": tok})
    with SessionLocal() as db:
        assert db.get(Thread, plain).tag_id is None
    a.post(f"/f/tagged{n}/mod/tags", data={"action": "delete", "tag_id": str(q), "csrf": tok})
    with SessionLocal() as db:
        assert db.get(Thread, asked).tag_id is None and db.get(SubforumTag, q) is None


def test_member_tags_and_mod_only_tags(make_client):
    from fedibbs.db import SessionLocal
    from fedibbs.models import SubforumTag, Thread
    n = _uid()
    a = make_client()
    tok = _admin(a, f"opentags{n}")
    _new_sf(a, tok, f"open{n}")
    sf = _sf(f"open{n}")
    a.post(f"/f/open{n}/mod/tags", data={"action": "add", "name": "Solved", "colour": "green", "mod_only": "true",
                                         "csrf": tok})
    a.post(f"/f/open{n}/mod/tags", data={"action": "add", "name": "Question", "csrf": tok})

    def tags():
        with SessionLocal() as db:
            return {t.name: t for t in db.query(SubforumTag).filter_by(subforum_id=sf.id)}
    solved, question = tags()["Solved"].id, tags()["Question"].id
    u = make_client()
    utok = register(u, f"member{n}")
    # Closed (the default): members pick, and can't make up a tag.
    form = u.get(f"/f/open{n}/new").text
    assert '<select name="tag_id"' in form and ">Question<" in form and ">Solved<" not in form
    r = u.post(f"/f/open{n}/new", data={"title": "Made up", "body": "x", "tag_name": "Mine", "csrf": utok})
    assert r.status_code == 400 and "no tag called Mine" in r.text and "Mine" not in tags()
    # Moderators-only tags: members can't use them...
    r = u.post(f"/f/open{n}/new", data={"title": "Sneaky", "body": "x", "tag_id": str(solved), "csrf": utok})
    assert r.status_code == 403 and "Only moderators can tag threads Solved" in r.text
    r = u.post(f"/f/open{n}/new", data={"title": "Mine", "body": "x", "tag_id": str(question), "csrf": utok})
    t = int(r.headers["location"].rsplit("/", 1)[1])
    # ...a moderator can, and then the author can't take it off.
    a.post(f"/t/{t}/tag", data={"tag_id": str(solved), "csrf": tok})
    page = u.get(f"/t/{t}/edit").text
    assert f'<option value="{solved}" selected>Solved</option>' in page
    u.post(f"/t/{t}/tag", data={"tag_id": str(question), "csrf": utok})
    with SessionLocal() as db:
        assert db.get(Thread, t).tag_id == solved
    # Editing without touching the tag still works.
    r = u.post(f"/t/{t}/edit", data={"title": "Mine, edited", "body": "x", "tag_id": str(solved), "csrf": utok})
    with SessionLocal() as db:
        assert db.get(Thread, t).title == "Mine, edited"
    # Open: members type a tag; an existing name (any capitals) is reused, a new one joins the list.
    a.post(f"/f/open{n}/mod/tags", data={"action": "open", "on": "true", "csrf": tok})
    form = u.get(f"/f/open{n}/new").text
    assert 'name="tag_name"' in form and '<option value="Question">' in form and '<option value="Solved">' not in form
    r = u.post(f"/f/open{n}/new", data={"title": "Again", "body": "x", "tag_name": "question", "csrf": utok})
    with SessionLocal() as db:
        assert db.get(Thread, int(r.headers["location"].rsplit("/", 1)[1])).tag_id == question
    r = u.post(f"/f/open{n}/new", data={"title": "New tag", "body": "x", "tag_name": "  Show  off ", "csrf": utok})
    new = int(r.headers["location"].rsplit("/", 1)[1])
    added = tags()["Show off"]
    assert added.colour == "grey" and not added.mod_only
    with SessionLocal() as db:
        assert db.get(Thread, new).tag_id == added.id
    assert u.post(f"/f/open{n}/new", data={"title": "x", "body": "x", "tag_name": "solved",
                                           "csrf": utok}).status_code == 403
    # A thread that's refused doesn't leave its new tag behind.
    r = u.post(f"/f/open{n}/new", data={"title": "", "body": "x", "tag_name": "Orphan", "csrf": utok})
    assert r.status_code == 400 and "Orphan" not in tags()
    # Required tags with open tagging: an empty tag is refused even before any tags exist.
    a.post(f"/f/open{n}/mod/tags", data={"action": "require", "on": "true", "csrf": tok})
    r = u.post(f"/f/open{n}/new", data={"title": "None", "body": "x", "tag_name": "", "csrf": utok})
    assert r.status_code == 400 and "Choose a tag" in r.text


def _directory(n, domain, names, nsfw=()):
    from fedibbs.db import SessionLocal
    from fedibbs.models import DirectoryCommunity, KnownInstance
    with SessionLocal() as db:
        inst = KnownInstance(domain=domain, name=f"Server {n}", software="lemmy", status="ok")
        db.add(inst)
        db.flush()
        for i, name in enumerate(names):
            db.add(DirectoryCommunity(instance_id=inst.id, ap_id=f"https://{domain}/c/{name}", name=name,
                                      title=name.title(), subscribers=100 - i, nsfw=name in nsfw))
        db.commit()


def _fake_fetch(monkeypatch, fail=()):
    from fedibbs.ap import fetch
    from fedibbs.models import Subforum, utcnow

    def get_subforum(db, ap_id):
        if any(ap_id.endswith("/" + f) for f in fail):
            raise fetch.FetchError("unreachable")
        domain, name = ap_id.split("/")[2], ap_id.rsplit("/", 1)[1]
        sf = Subforum(name=name, domain=domain, local=False, ap_id=ap_id, inbox=ap_id + "/inbox",
                      title=name.title(), fetched_at=utcnow())
        db.add(sf)
        db.flush()
        return sf
    monkeypatch.setattr(fetch, "get_subforum", get_subforum)


def test_admins_can_follow_all_of_a_servers_forums(make_client, monkeypatch):
    from fedibbs import follow_all
    from fedibbs.db import SessionLocal
    from fedibbs.models import Subforum, Subscription, User
    n = _uid()
    domain = f"many{n}.example"
    _directory(n, domain, ["alpha", "beta", "gamma", "adult"], nsfw={"adult"})
    _fake_fetch(monkeypatch, fail={"gamma"})
    monkeypatch.setattr(follow_all, "_spawn", lambda fn: fn())
    monkeypatch.setattr(follow_all, "PAUSE", 0)
    u = make_client()
    utok = register(u, f"notadmin{n}")
    assert "Follow all" not in u.get(f"/discover/{domain}").text
    assert u.post(f"/discover/{domain}/follow-all", data={"csrf": utok}).status_code == 403
    a = make_client()
    tok = _admin(a, f"followall{n}")
    page = a.get(f"/discover/{domain}").text
    assert "Follow all 3 forums" in page and "and the 1 NSFW ones" in page
    a.post(f"/discover/{domain}/follow-all", data={"csrf": tok})
    page = a.get(f"/discover/{domain}").text
    assert "Followed 2 forums on" in page and "1 couldn" in page
    with SessionLocal() as db:
        admin = db.query(User).filter_by(username=f"followall{n}", local=True).one()
        followed = {sf.name for sf in db.query(Subforum).join(Subscription, Subscription.subforum_id == Subforum.id)
                    .filter(Subscription.user_id == admin.id, Subforum.domain == domain)}
    assert followed == {"alpha", "beta"}
    # Again, with the NSFW one: those already followed are counted as such.
    a.post(f"/discover/{domain}/follow-all", data={"nsfw": "true", "csrf": tok})
    assert "Followed 1 forum on" in a.get(f"/discover/{domain}").text
    assert "(2 already followed)" in a.get(f"/discover/{domain}").text


def test_admins_can_show_remote_forums_on_the_front_page(make_client, monkeypatch):
    from fedibbs.db import SessionLocal
    from fedibbs.models import Subforum, Subscription, utcnow
    n = _uid()
    with SessionLocal() as db:
        sf = Subforum(name=f"farm{n}", domain="far.example", local=False, ap_id=f"https://far.example/c/farm{n}",
                      inbox=f"https://far.example/c/farm{n}/inbox", title=f"Far forum {n}", fetched_at=utcnow())
        db.add(sf)
        db.commit()
        sf_id = sf.id
    path = f"/f/farm{n}@far.example"
    a = make_client()
    tok = _admin(a, f"frontadmin{n}")
    u = make_client()
    utok = register(u, f"frontreader{n}")
    assert "Show on the front page" not in u.get(path).text
    u.post(f"{path}/front-page", data={"on": "true", "csrf": utok})
    assert f"Far forum {n}" not in make_client().get("/").text
    assert "Show on the front page" in a.get(path).text
    a.post(f"{path}/front-page", data={"on": "true", "csrf": tok})
    home = make_client().get("/").text                     # guests see it too
    assert "From other servers" in home and f'href="{path}">Far forum {n}</a>' in home
    with SessionLocal() as db:                              # followed, so its threads keep coming
        assert db.query(Subscription).filter_by(subforum_id=sf_id).count() == 1
    a.post(f"{path}/front-page", data={"on": "false", "csrf": tok})
    assert f"Far forum {n}" not in make_client().get("/").text
