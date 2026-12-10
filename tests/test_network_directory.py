"""The discover page: crawling other servers' forum listings, browsing them, and NSFW handling."""

import itertools

import pytest
from sqlalchemy import select

from conftest import csrf_of, register

_n = itertools.count()


def _uniq(prefix):
    return f"{prefix}{next(_n)}"


# ---- this server's own directory ----------------------------------------------------------------


def test_directory_endpoint_lists_local_subforums(make_client):
    c = make_client()
    tok = register(c, _uniq("dirowner"))
    name = _uniq("listed")
    c.post("/new-subforum", data={"name": name, "title": "Listed here", "csrf": tok})
    c.post(f"/f/{name}/mod/settings", data={"title": "Listed here", "nsfw": "true", "csrf": tok})

    data = c.get("/api/directory").json()
    assert data["software"] == "fedibbs"
    item = next(s for s in data["subforums"] if s["name"] == name)
    assert item["id"] == f"http://testserver/f/{name}" and item["title"] == "Listed here"
    assert item["sensitive"] is True and item["threads"] == 0
    assert c.get("/nodeinfo/2.1").json()["metadata"]["fedibbsDirectory"] == "http://testserver/api/directory"
    # The Group actor says so too, for Lemmy and friends.
    actor = c.get(f"/f/{name}", headers={"Accept": "application/activity+json"}).json()
    assert actor["sensitive"] is True


# ---- crawling -----------------------------------------------------------------------------------


@pytest.fixture
def network(make_client, monkeypatch):
    """Two fake servers: a Lemmy and a fedibbs, served by a fake fetch_api_json."""
    from fedibbs import discovery
    from fedibbs.ap.fetch import FetchError
    from fedibbs.db import SessionLocal
    from fedibbs.models import DirectoryCommunity, InstanceBlock, KnownInstance, Subforum, User, utcnow

    make_client()
    tag = _uniq("n")
    lemmy, bbs, bad = f"lemmy-{tag}.example", f"bbs-{tag}.example", f"bad-{tag}.example"

    def nodeinfo(domain, software):
        return {f"https://{domain}/.well-known/nodeinfo":
                {"links": [{"rel": "http://nodeinfo.diaspora.software/ns/schema/2.1",
                            "href": f"https://{domain}/nodeinfo/2.1"}]},
                f"https://{domain}/nodeinfo/2.1":
                {"software": {"name": software, "version": "1.0"}, "openRegistrations": True,
                 "usage": {"users": {"total": 42}}, "metadata": {"nodeName": f"The {software} place"}}}

    pages = {
        **nodeinfo(lemmy, "lemmy"), **nodeinfo(bbs, "fedibbs"), **nodeinfo(bad, "lemmy"),
        f"https://{lemmy}/api/v3/community/list": {"communities": [
            {"community": {"actor_id": f"https://{lemmy}/c/cats", "name": "cats", "title": "Cats",
                           "description": "All about **cats**", "nsfw": False},
             "counts": {"subscribers": 900, "posts": 50}},
            {"community": {"actor_id": f"https://{lemmy}/c/spicy", "name": "spicy", "title": "Spicy stuff",
                           "description": "adults only", "nsfw": True},
             "counts": {"subscribers": 10, "posts": 5}},
            # A server may only list its own forums.
            {"community": {"actor_id": "https://elsewhere.example/c/sneaky", "name": "sneaky", "title": "Sneaky"},
             "counts": {"subscribers": 99999}},
        ]},
        f"https://{bbs}/api/directory": {"software": "fedibbs", "subforums": [
            {"id": f"https://{bbs}/f/retro", "name": "retro", "title": "Retro computing",
             "summary": "<p>Old machines</p>", "subscribers": 12, "threads": 7,
             "lastActivity": "2026-12-01T00:00:00+00:00", "sensitive": False}]},
    }
    fetched = []

    def fake_api(db, url, params=None):
        fetched.append(url)
        if url not in pages:
            raise FetchError(f"GET {url}: HTTP 404")
        return pages[url]

    monkeypatch.setattr(discovery, "fetch_api_json", fake_api)
    with SessionLocal() as db:
        # Federation brought us a user from the Lemmy and a subforum from the fedibbs server.
        db.add(User(username="someone", domain=lemmy, local=False, ap_id=f"https://{lemmy}/u/someone"))
        db.add(Subforum(name="retro", domain=bbs, local=False, ap_id=f"https://{bbs}/f/retro", fetched_at=utcnow()))
        db.add(User(username="troll", domain=bad, local=False, ap_id=f"https://{bad}/u/troll"))
        db.add(InstanceBlock(domain=bad, severity="block"))
        db.commit()
        discovery.seed(db)
        for inst in db.scalars(select(KnownInstance).where(KnownInstance.domain.in_([lemmy, bbs]))):
            discovery.crawl(db, inst)

    class Net:
        pass
    net = Net()
    net.lemmy, net.bbs, net.bad, net.fetched, net.pages = lemmy, bbs, bad, fetched, pages
    net.community = lambda ap_id: SessionLocal().scalar(select(DirectoryCommunity).where(DirectoryCommunity.ap_id == ap_id))
    return net


def test_crawl_reads_nodeinfo_and_listings(network):
    from fedibbs.db import SessionLocal
    from fedibbs.models import DirectoryCommunity, KnownInstance

    with SessionLocal() as db:
        insts = {i.domain: i for i in db.scalars(select(KnownInstance))}
        assert network.bad not in insts                     # blocked: never even listed
        lemmy, bbs = insts[network.lemmy], insts[network.bbs]
        assert (lemmy.software, lemmy.name, lemmy.users, lemmy.status) == ("lemmy", "The lemmy place", 42, "ok")
        assert bbs.software == "fedibbs" and lemmy.next_crawl_at > lemmy.crawled_at
        names = {c.name: c for c in lemmy.communities}
        assert set(names) == {"cats", "spicy"}               # not the other server's forum
        assert names["cats"].description == "All about cats" and names["cats"].subscribers == 900
        assert names["spicy"].nsfw is True
        retro = bbs.communities[0]
        assert (retro.title, retro.description, retro.posts) == ("Retro computing", "Old machines", 7)
        assert db.scalar(select(DirectoryCommunity).where(DirectoryCommunity.name == "sneaky")) is None


def test_crawl_failure_backs_off_and_dropped_forums_go(network):
    from fedibbs import discovery
    from fedibbs.db import SessionLocal
    from fedibbs.models import KnownInstance

    with SessionLocal() as db:
        inst = db.scalar(select(KnownInstance).where(KnownInstance.domain == network.lemmy))
        # The server stops listing "spicy"; an admin had hidden "cats", so that one stays.
        cats = next(c for c in inst.communities if c.name == "cats")
        cats.hidden = True
        db.commit()
        listing = network.pages[f"https://{network.lemmy}/api/v3/community/list"]
        listing["communities"] = []
        discovery.crawl(db, inst)
        assert [c.name for c in inst.communities] == ["cats"]

        del network.pages[f"https://{network.lemmy}/.well-known/nodeinfo"]
        discovery.crawl(db, inst)
        assert inst.status == "error" and inst.failures == 1 and "404" in inst.last_error
        assert inst.next_crawl_at - inst.crawled_at == discovery.FIRST_RETRY      # retried in an hour
        discovery.crawl(db, inst)
        assert inst.failures == 2 and inst.next_crawl_at - inst.crawled_at == discovery.FIRST_RETRY * 4


# ---- the page -----------------------------------------------------------------------------------


def test_discover_page_for_visitors(network, make_client):
    anon = make_client()
    page = anon.get("/discover").text
    assert "Discover forums" in page
    assert "Retro computing" in page and "Cats" in page
    assert page.index("Retro computing") < page.index("Cats")   # fedibbs servers first
    assert "Spicy stuff" not in page                             # NSFW hidden by default
    assert network.bad not in page
    assert "Discover forums" in anon.get("/").text

    # Filters and the per-server page.
    assert "Cats" not in anon.get("/discover", params={"software": "fedibbs"}).text
    found = anon.get("/discover", params={"q": "retro"}).text
    assert "Retro computing" in found and "Cats" not in found
    server = anon.get(f"/discover/{network.lemmy}").text
    assert "The lemmy place" in server and "Cats" in server
    assert anon.get(f"/discover/{network.bad}").status_code == 404

    # Showing NSFW needs the age confirmation; it lasts for the visit.
    tok = csrf_of(page)
    anon.post("/nsfw", data={"show": "1", "next": "/discover", "csrf": tok})
    assert "Spicy stuff" not in anon.get("/discover").text
    anon.post("/nsfw", data={"show": "1", "adult": "true", "next": "/discover", "csrf": tok})
    assert "Spicy stuff" in anon.get("/discover").text
    anon.post("/nsfw", data={"show": "0", "next": "/discover", "csrf": tok})
    assert "Spicy stuff" not in anon.get("/discover").text


def test_opening_a_forum_fetches_it_with_a_rate_limit(network, make_client, monkeypatch):
    from fedibbs.ap.fetch import FetchError
    from fedibbs.db import SessionLocal
    from fedibbs.models import Subforum
    from fedibbs.web import discover

    calls = []

    def fake_get_subforum(db, ap_id):
        calls.append(ap_id)
        if "spicy" in ap_id:
            raise FetchError("timed out")
        name = ap_id.rsplit("/", 1)[1]
        sf = Subforum(name=name, domain=network.lemmy, local=False, ap_id=ap_id)
        db.add(sf)
        db.flush()
        return sf

    monkeypatch.setattr(discover, "get_subforum", fake_get_subforum)
    monkeypatch.setattr(discover, "start_backfill", lambda sf_id: None)
    anon = make_client()
    tok = csrf_of(anon.get("/discover").text)
    cats = network.community(f"https://{network.lemmy}/c/cats")
    spicy = network.community(f"https://{network.lemmy}/c/spicy")

    r = anon.post("/discover/open", data={"community_id": cats.id, "csrf": tok})
    assert r.status_code == 303 and r.headers["location"] == f"/f/cats@{network.lemmy}"
    assert anon.get(r.headers["location"]).status_code == 200
    # Already here: no new fetch, and the page links straight to our copy.
    r = anon.post("/discover/open", data={"community_id": cats.id, "csrf": tok})
    assert r.headers["location"] == f"/f/cats@{network.lemmy}" and len(calls) == 1
    assert f'href="/f/cats@{network.lemmy}"' in anon.get("/discover").text

    r = anon.post("/discover/open", data={"community_id": spicy.id, "csrf": tok})
    assert r.headers["location"] == f"/discover/{network.lemmy}"
    assert "timed out" in anon.get("/discover").text

    # A visitor gets 10 fetches an hour (that failed one counted); a logged-in user gets more.
    for _ in range(9):
        anon.post("/discover/open", data={"community_id": spicy.id, "csrf": tok})
    before = len(calls)
    anon.post("/discover/open", data={"community_id": spicy.id, "csrf": tok})
    assert len(calls) == before
    assert "Try again in" in anon.get("/discover").text

    member = make_client()
    mtok = register(member, _uniq("opener"))
    member.post("/discover/open", data={"community_id": spicy.id, "csrf": mtok})
    assert len(calls) == before + 1

    # Hidden entries can't be opened.
    with SessionLocal() as db:
        db.merge(spicy).hidden = True
        db.commit()
    assert member.post("/discover/open", data={"community_id": spicy.id, "csrf": mtok}).status_code == 404


def test_admin_curates_the_directory(network, make_client, monkeypatch):
    from fedibbs import discovery
    from fedibbs.db import SessionLocal
    from fedibbs.models import KnownInstance, User

    admin = make_client()
    name = _uniq("diradmin")
    tok = register(admin, name)
    with SessionLocal() as db:
        db.scalar(select(User).where(User.username == name)).is_admin = True
        db.commit()
    monkeypatch.setattr(discovery, "crawl_now", lambda instance_id: None)
    cats = network.community(f"https://{network.lemmy}/c/cats")
    with SessionLocal() as db:
        lemmy_id = db.scalar(select(KnownInstance.id).where(KnownInstance.domain == network.lemmy))

    admin.post("/admin/discover", data={"action": "feature", "community_id": cats.id, "csrf": tok})
    page = make_client().get("/discover").text
    assert "Featured by" in page and page.index("Featured by") < page.index("Retro computing")

    admin.post("/admin/discover", data={"action": "hide", "instance_id": lemmy_id, "csrf": tok})
    anon = make_client()
    link = f'href="/discover/{network.lemmy}"'
    assert link not in anon.get("/discover").text
    assert anon.get(f"/discover/{network.lemmy}").status_code == 404
    assert network.lemmy in admin.get("/admin/discover").text
    admin.post("/admin/discover", data={"action": "unhide", "instance_id": lemmy_id, "csrf": tok})
    assert link in anon.get("/discover").text

    r = admin.post("/admin/discover", data={"action": "add", "domain": "https://new-forum.example/", "csrf": tok})
    assert r.status_code == 303
    with SessionLocal() as db:
        added = db.scalar(select(KnownInstance).where(KnownInstance.domain == "new-forum.example"))
        assert added.source == "admin" and added.status == "new"
    admin.post("/admin/discover", data={"action": "add", "domain": network.bad, "csrf": tok})
    assert "is blocked" in admin.get("/admin/discover").text

    assert make_client().get("/admin/discover").status_code == 303   # login first
    other = make_client()
    otok = register(other, _uniq("notadmin"))
    assert other.post("/admin/discover", data={"action": "hide", "instance_id": lemmy_id,
                                                "csrf": otok}).status_code == 403


# ---- NSFW subforums -----------------------------------------------------------------------------


def test_nsfw_subforum_is_behind_a_notice(make_client):
    owner = make_client()
    tok = register(owner, _uniq("nsfwmod"))
    name = _uniq("grownups")
    owner.post("/new-subforum", data={"name": name, "title": "Grown-ups", "csrf": tok})
    tid = owner.post(f"/f/{name}/new", data={"title": "An adult thread", "body": "x", "csrf": tok}) \
        .headers["location"].split("/t/")[1].split("#")[0].split("?")[0]
    owner.post(f"/f/{name}/mod/settings", data={"title": "Grown-ups", "nsfw": "true", "csrf": tok})
    assert "An adult thread" in owner.get(f"/f/{name}").text     # moderators still see it

    anon = make_client()
    for path in (f"/f/{name}", f"/t/{tid}"):
        page = anon.get(path).text
        assert "Adult content" in page and "An adult thread" not in page
    assert "An adult thread" not in anon.get("/").text
    assert "NSFW" in anon.get("/").text                          # listed, but tagged
    assert "An adult thread" not in anon.get("/search", params={"q": "adult"}).text

    # Signing up with the box ticked shows it; the setting turns it off again.
    adult = make_client()
    token = csrf_of(adult.get("/register").text)
    adult.post("/register", data={"username": _uniq("adult"), "password": "password123",
                                  "show_nsfw": "true", "csrf": token})
    assert "An adult thread" in adult.get(f"/f/{name}").text
    assert "An adult thread" in adult.get(f"/t/{tid}").text
    assert "An adult thread" in adult.get("/search", params={"q": "adult"}).text
    atok = csrf_of(adult.get("/settings").text)
    adult.post("/settings/display", data={"time_format": "relative", "csrf": atok})
    assert "An adult thread" not in adult.get(f"/f/{name}").text

    # Without the box: hidden until they say so.
    plain = make_client()
    ptok = register(plain, _uniq("plain"))
    assert "An adult thread" not in plain.get(f"/f/{name}").text
    plain.post("/nsfw", data={"show": "1", "adult": "true", "next": f"/f/{name}", "csrf": ptok})
    assert "An adult thread" in plain.get(f"/f/{name}").text


# ---- servers shared by other fedibbs servers ---------------------------------------------------


def _make_admin(make_client):
    from fedibbs.db import SessionLocal
    from fedibbs.models import User
    c = make_client()
    name = _uniq("peeradmin")
    tok = register(c, name)
    with SessionLocal() as db:
        db.scalar(select(User).where(User.username == name)).is_admin = True
        db.commit()
    return c, tok


def test_shared_servers_wait_for_approval(network, make_client, monkeypatch):
    from fedibbs import discovery
    from fedibbs.config import settings
    from fedibbs.db import SessionLocal
    from fedibbs.models import KnownInstance, User

    tag = _uniq("p")
    fresh, other, later = f"fresh-{tag}.example", f"other-{tag}.example", f"later-{tag}.example"
    listing = network.pages[f"https://{network.bbs}/api/directory"]
    listing["peers"] = [{"domain": fresh, "software": "lemmy"}, {"domain": other}, {"domain": network.bad},
                        {"domain": "testserver"}, {"domain": "not a domain"}, "<script>.example",
                        {"domain": network.lemmy}]
    monkeypatch.setattr(discovery, "crawl_now", lambda instance_id: None)

    with SessionLocal() as db:
        bbs = db.scalar(select(KnownInstance).where(KnownInstance.domain == network.bbs))
        discovery.crawl(db, bbs)
        insts = {i.domain: i for i in db.scalars(select(KnownInstance))}
        assert insts[fresh].pending and insts[fresh].source == "peer" and insts[fresh].learned_from == network.bbs
        assert insts[fresh].next_crawl_at is None and insts[other].pending
        assert network.bad not in insts and "testserver" not in insts and "not a domain" not in insts
        assert insts[network.lemmy].source == "seen" and not insts[network.lemmy].pending

    # Waiting servers are never contacted, listed or passed on.
    network.fetched.clear()
    discovery.crawl_due(limit=500)
    assert not any(fresh in url for url in network.fetched)
    anon = make_client()
    assert fresh not in anon.get("/discover").text
    assert anon.get(f"/discover/{fresh}").status_code == 404
    shared = {p["domain"] for p in anon.get("/api/directory").json()["peers"]}
    assert network.lemmy in shared and network.bbs in shared and fresh not in shared

    # The admin approves one and turns the other down.
    admin, tok = _make_admin(make_client)
    assert "waiting for approval" in admin.get("/admin").text
    page = admin.get("/admin/discover").text
    assert fresh in page and f"listed by {network.bbs}" in page
    with SessionLocal() as db:
        fresh_id, other_id = (db.scalar(select(KnownInstance.id).where(KnownInstance.domain == d)) for d in (fresh, other))
    admin.post("/admin/discover", data={"action": "approve", "instance_id": fresh_id, "csrf": tok})
    admin.post("/admin/discover", data={"action": "dismiss", "instance_id": other_id, "csrf": tok})
    with SessionLocal() as db:
        f, o = db.get(KnownInstance, fresh_id), db.get(KnownInstance, other_id)
        assert not f.pending and f.next_crawl_at is not None
        assert not o.pending and o.hidden
        discovery.store_peers(db, f, [other])      # listed again: still turned down
        db.commit()
        assert db.get(KnownInstance, other_id).hidden

    # Ordinary users can't approve.
    user = make_client()
    utok = register(user, _uniq("peeruser"))
    assert user.post("/admin/discover", data={"action": "approve", "instance_id": other_id,
                                               "csrf": utok}).status_code == 403

    # With approval turned off, shared servers are added and crawled straight away.
    monkeypatch.setattr(settings, "peer_approval", False)
    listing["peers"] = [{"domain": later}]
    with SessionLocal() as db:
        discovery.crawl(db, db.scalar(select(KnownInstance).where(KnownInstance.domain == network.bbs)))
        added = db.scalar(select(KnownInstance).where(KnownInstance.domain == later))
        assert not added.pending and added.next_crawl_at is not None


def test_a_waiting_server_that_federates_with_us_needs_no_approval(network):
    from fedibbs import discovery
    from fedibbs.db import SessionLocal
    from fedibbs.models import KnownInstance, User

    domain = f"direct-{_uniq('d')}.example"
    with SessionLocal() as db:
        bbs = db.scalar(select(KnownInstance).where(KnownInstance.domain == network.bbs))
        assert discovery.store_peers(db, bbs, [domain]) == 1
        db.commit()
        db.add(User(username="hello", domain=domain, local=False, ap_id=f"https://{domain}/u/hello"))
        db.commit()
        discovery.seed(db)
        inst = db.scalar(select(KnownInstance).where(KnownInstance.domain == domain))
        assert not inst.pending and inst.source == "seen" and inst.next_crawl_at is not None


# ---- descriptions in lists ----------------------------------------------------------------------


def test_first_line_of_a_description():
    from fedibbs.content import first_line
    assert first_line("Short and sweet.\nSecond line") == "Short and sweet."
    assert first_line("\n\n  spaced   out  \nmore") == "spaced out"
    long = "word " * 40
    cut = first_line(long)
    assert len(cut) <= 100 and cut.endswith("word…")
    assert len(first_line("x" * 300)) == 100                 # no space to cut at: hard cut
    assert first_line("<p>First <em>para</em></p><p>Second</p>", is_html=True) == "First para"
    assert first_line("<p>One<br>two</p>", is_html=True) == "One"
    assert first_line(None) == "" and first_line("") == ""


def test_subforum_lists_show_one_line_of_description(make_client):
    c = make_client()
    tok = register(c, _uniq("describer"))
    name = _uniq("wordy")
    long_first = "A forum about " + "very " * 30 + "long things."
    c.post("/new-subforum", data={"name": name, "title": "Wordy", "csrf": tok,
                                  "description": f"{long_first}\n\nThe rules: be kind."})
    front = c.get("/").text
    assert "The rules" not in front and "A forum about very" in front and long_first not in front
    page = c.get(f"/f/{name}").text
    assert "The rules: be kind." in page                     # the subforum's own page shows it all


def test_nsfw_is_left_out_of_profiles_feeds_and_unread(make_client):
    owner = make_client()
    owner_name = _uniq("nsfwposter")
    tok = register(owner, owner_name)
    name, tame = _uniq("afterdark"), _uniq("daylight")
    for sf in (name, tame):
        owner.post("/new-subforum", data={"name": sf, "title": sf, "csrf": tok})
    loc = owner.post(f"/f/{name}/new", data={"title": "Midnight thread", "body": "x", "csrf": tok}).headers["location"]
    tid = loc.split("/t/")[1].split("#")[0].split("?")[0]
    owner.post(f"/t/{tid}/reply", data={"body": "a midnight reply", "csrf": tok})
    owner.post(f"/f/{tame}/new", data={"title": "Noon thread", "body": "x", "csrf": tok})
    owner.post(f"/f/{name}/mod/settings", data={"title": name, "nsfw": "true", "csrf": tok})

    anon = make_client()
    profile = anon.get(f"/u/{owner_name}").text
    assert "Noon thread" in profile and "Midnight thread" not in profile and "a midnight reply" not in profile
    assert anon.get(f"/f/{name}/feed.atom").status_code == 404
    assert anon.get(f"/t/{tid}/feed.atom").status_code == 404
    assert anon.get(f"/f/{tame}/feed.atom").status_code == 200

    plain = make_client()
    register(plain, _uniq("plainreader"))
    unread = plain.get("/unread").text
    assert "Noon thread" in unread and "Midnight thread" not in unread
    assert "Midnight thread" not in plain.get(f"/u/{owner_name}").text

    adult = make_client()
    token = csrf_of(adult.get("/register").text)
    adult.post("/register", data={"username": _uniq("nightowl"), "password": "password123",
                                  "show_nsfw": "true", "csrf": token})
    assert "Midnight thread" in adult.get("/unread").text
    profile = adult.get(f"/u/{owner_name}").text
    assert "Midnight thread" in profile and "a midnight reply" in profile
    assert adult.get(f"/f/{name}/feed.atom").status_code == 200   # a browser that's opted in
    assert "Midnight thread" in adult.get(f"/t/{tid}/feed.atom").text


def _new_thread(client, sf, title, tok, **extra):
    loc = client.post(f"/f/{sf}/new", data={"title": title, "body": "x", "csrf": tok, **extra}).headers["location"]
    return int(loc.split("/t/")[1].split("#")[0].split("?")[0])


def test_nsfw_when_creating_subforums_and_threads(make_client):
    from fedibbs.db import SessionLocal
    from fedibbs.models import Subforum, Thread

    owner = make_client()
    owner_name = _uniq("creator")
    tok = register(owner, owner_name)
    assert 'name="nsfw"' in owner.get("/new-subforum").text
    adults, general = _uniq("adultsonly"), _uniq("general")
    owner.post("/new-subforum", data={"name": adults, "title": "Adults", "nsfw": "true", "csrf": tok})
    owner.post("/new-subforum", data={"name": general, "title": "General", "csrf": tok})

    # In an NSFW subforum every thread is NSFW, ticked or not.
    assert "every thread in it is marked NSFW" in owner.get(f"/f/{adults}/new").text
    forced = _new_thread(owner, adults, "Forced thread", tok)
    spicy = _new_thread(owner, general, "Spicy thread", tok, nsfw="true")
    tame = _new_thread(owner, general, "Tame thread", tok)
    with SessionLocal() as db:
        assert db.scalar(select(Subforum).where(Subforum.name == adults)).nsfw
        assert db.get(Thread, forced).nsfw and db.get(Thread, spicy).nsfw and not db.get(Thread, tame).nsfw
    page = owner.get(f"/t/{spicy}", headers={"Accept": "application/activity+json"}).json()
    assert page["sensitive"] is True
    assert owner.get(f"/t/{tame}", headers={"Accept": "application/activity+json"}).json()["sensitive"] is False
    assert owner.get(f"/f/{adults}", headers={"Accept": "application/activity+json"}).json()["sensitive"] is True
    assert "Spicy thread" in owner.get(f"/t/{spicy}").text      # the author always sees their own thread

    anon = make_client()
    listing = anon.get(f"/f/{general}").text
    assert "Tame thread" in listing and "Spicy thread" not in listing and "1 NSFW thread hidden" in listing
    gate = anon.get(f"/t/{spicy}").text
    assert "This thread in" in gate and "Spicy thread" not in gate.split("<main")[1]
    assert "Spicy thread" not in anon.get("/").text
    assert "Spicy thread" not in anon.get(f"/u/{owner_name}").text
    assert "Spicy thread" not in anon.get("/search", params={"q": "spicy"}).text
    assert "Spicy thread" not in anon.get(f"/f/{general}/feed.atom").text
    assert anon.get(f"/t/{spicy}/feed.atom").status_code == 404
    plain = make_client()
    register(plain, _uniq("tamereader"))
    assert "Spicy thread" not in plain.get("/unread").text

    adult = make_client()
    token = csrf_of(adult.get("/register").text)
    adult.post("/register", data={"username": _uniq("grownup"), "password": "password123",
                                  "show_nsfw": "true", "csrf": token})
    assert "Spicy thread" in adult.get("/unread").text         # before opening it marks it read
    listing = adult.get(f"/f/{general}").text
    assert "Spicy thread" in listing and "NSFW" in listing and "NSFW thread hidden" not in listing
    assert "Spicy thread" in adult.get(f"/t/{spicy}").text
    assert "Spicy thread" in adult.get(f"/f/{general}/feed.atom").text


def test_changing_a_threads_nsfw_mark(make_client, monkeypatch):
    from fedibbs.ap import outbound
    from fedibbs.db import SessionLocal
    from fedibbs.models import ModLogEntry, Thread, User

    sent = []
    monkeypatch.setattr(outbound, "thread_updated", lambda db, thread, actor: sent.append((thread.nsfw, actor.id)))
    admin, atok = _make_admin(make_client)
    author = make_client()
    author_name = _uniq("oops")
    tok = register(author, author_name)
    general, adults = _uniq("mixed"), _uniq("adultzone")
    author.post("/new-subforum", data={"name": general, "title": "Mixed", "csrf": tok})
    author.post("/new-subforum", data={"name": adults, "title": "Adult zone", "nsfw": "true", "csrf": tok})
    tid = _new_thread(author, general, "Accidentally spicy", tok, nsfw="true")
    with SessionLocal() as db:
        author_id = db.scalar(select(User.id).where(User.username == author_name))

    def nsfw():
        with SessionLocal() as db:
            t = db.get(Thread, tid)
            return t.nsfw, t.nsfw_admin

    # The author can take back their own mark, and put it back.
    assert "Remove NSFW mark" in author.get(f"/t/{tid}").text
    author.post(f"/t/{tid}/nsfw", data={"nsfw": "false", "csrf": tok})
    assert nsfw() == (False, None) and sent[-1] == (False, author_id)   # sent as the author's edit
    author.post(f"/t/{tid}/nsfw", data={"nsfw": "true", "csrf": tok})
    assert nsfw() == (True, None)

    # Other users can't touch it.
    other = make_client()
    otok = register(other, _uniq("bystander"))
    other.post("/nsfw", data={"show": "1", "adult": "true", "next": "/", "csrf": otok})
    assert "NSFW mark" not in other.get(f"/t/{tid}").text
    assert other.post(f"/t/{tid}/nsfw", data={"nsfw": "false", "csrf": otok}).status_code == 303
    assert nsfw() == (True, None)

    # An admin's mark sticks: the author can no longer remove it.
    author.post(f"/t/{tid}/nsfw", data={"nsfw": "false", "csrf": tok})
    admin.post(f"/t/{tid}/nsfw", data={"nsfw": "true", "csrf": atok})
    assert nsfw() == (True, "on") and sent[-1] == (True, author_id)
    assert "only an admin can remove the mark" in author.get(f"/t/{tid}").text
    author.post(f"/t/{tid}/nsfw", data={"nsfw": "false", "csrf": tok})
    assert nsfw() == (True, "on")
    admin.post(f"/t/{tid}/nsfw", data={"nsfw": "false", "csrf": atok})
    assert nsfw() == (False, "off")
    with SessionLocal() as db:
        actions = set(db.scalars(select(ModLogEntry.action).where(ModLogEntry.target.like(f"%/t/{tid}"))))
        assert {"mark_nsfw", "unmark_nsfw"} <= actions

    # In an NSFW subforum nobody can remove it, admins included.
    forced = _new_thread(author, adults, "Always spicy", tok)
    admin.post("/nsfw", data={"show": "1", "adult": "true", "next": "/", "csrf": atok})
    assert "Every thread in Adult zone is NSFW." in admin.get(f"/t/{forced}").text
    for client, token in ((admin, atok), (author, tok)):
        client.post(f"/t/{forced}/nsfw", data={"nsfw": "false", "csrf": token})
    with SessionLocal() as db:
        assert db.get(Thread, forced).nsfw is True



def test_a_failed_forum_list_keeps_what_nodeinfo_said(network):
    """A fedibbs server crawled before it had /api/directory: we still know what it is, and retry soon."""
    from fedibbs import discovery
    from fedibbs.db import SessionLocal
    from fedibbs.models import KnownInstance

    listing = network.pages.pop(f"https://{network.bbs}/api/directory")
    with SessionLocal() as db:
        inst = db.scalar(select(KnownInstance).where(KnownInstance.domain == network.bbs))
        inst.software = inst.name = None
        db.commit()
        discovery.crawl(db, inst)
        assert inst.status == "error" and inst.last_error.startswith("forum list:")
        assert inst.software == "fedibbs" and inst.name == "The fedibbs place"
        assert [c.name for c in inst.communities] == ["retro"]            # last good list kept
        network.pages[f"https://{network.bbs}/api/directory"] = listing
        discovery.crawl(db, inst)
        assert inst.status == "ok" and inst.failures == 0


def test_admin_can_crawl_everything_now(network, make_client, monkeypatch):
    from datetime import timedelta
    from fedibbs import discovery
    from fedibbs.db import SessionLocal
    from fedibbs.models import KnownInstance, utcnow

    started = []
    monkeypatch.setattr(discovery, "crawl_due", lambda limit=10: started.append(limit))
    with SessionLocal() as db:
        inst = db.scalar(select(KnownInstance).where(KnownInstance.domain == network.lemmy))
        inst.next_crawl_at = utcnow() + timedelta(days=2)
        db.commit()
    admin, tok = _make_admin(make_client)
    assert "Crawl all now" in admin.get("/admin/discover").text
    admin.post("/admin/discover", data={"action": "crawl_all", "csrf": tok})
    assert "in the background" in admin.get("/admin/discover").text
    with SessionLocal() as db:
        inst = db.scalar(select(KnownInstance).where(KnownInstance.domain == network.lemmy))
        assert inst.next_crawl_at <= utcnow()
    for _ in range(50):          # the round runs on its own thread
        if started:
            break
        import time
        time.sleep(0.02)
    assert started and started[0] >= 1000


def test_only_one_crawling_round_at_a_time(network):
    from fedibbs import discovery
    assert discovery._round.acquire(blocking=False)
    try:
        assert discovery.crawl_due() == 0
    finally:
        discovery._round.release()
