"""Reporting posts, the moderators' review queue, and reports arriving from other servers."""

import re

from conftest import csrf_of, register


def _setup(make_client, prefix):
    """An admin who owns a subforum with a thread and a reply, a moderator, and two members."""
    from fedibbs.db import session_scope
    from fedibbs.models import User
    admin, mod, member, author = make_client(), make_client(), make_client(), make_client()
    atok = register(admin, f"{prefix}_admin")
    mtok = register(mod, f"{prefix}_mod")
    utok = register(member, f"{prefix}_member")
    wtok = register(author, f"{prefix}_author")
    with session_scope() as db:
        db.query(User).filter_by(username=f"{prefix}_admin", local=True).one().is_admin = True
    sf = f"{prefix}sf"
    assert admin.post("/new-subforum", data={"name": sf, "title": "Reports test", "csrf": atok}).status_code == 303
    admin.post(f"/f/{sf}/mod/moderators", data={"target": f"{prefix}_mod", "csrf": atok})
    r = author.post(f"/f/{sf}/new", data={"title": "Reportable", "body": "Buy cheap watches", "csrf": wtok})
    thread = r.headers["location"]
    author.post(f"{thread}/reply", data={"body": "More spam here", "csrf": wtok})
    post_id = int(re.search(r'id="p(\d+)"', author.get(thread).text).group(1))
    return dict(admin=admin, atok=atok, mod=mod, mtok=mtok, member=member, utok=utok, author=author,
                wtok=wtok, sf=sf, thread=thread, post_id=post_id)


def test_report_a_post_and_handle_it(make_client):
    c = _setup(make_client, "rep1")
    member, mod = c["member"], c["mod"]

    page = member.get(c["thread"]).text
    assert f'href="{c["thread"]}/report"' in page and f'href="/p/{c["post_id"]}/report"' in page
    assert f'{c["thread"]}/report' not in c["author"].get(c["thread"]).text   # not on your own posts

    form = member.get(f"/p/{c['post_id']}/report")
    assert form.status_code == 200 and "More spam here" in form.text
    assert member.post(f"/p/{c['post_id']}/report", data={"reason": "", "csrf": c["utok"]}).status_code == 400
    r = member.post(f"/p/{c['post_id']}/report", data={"reason": "Spam", "csrf": c["utok"]})
    assert r.status_code == 303
    # Reporting again while it's open updates the reason rather than adding another report.
    member.post(f"/p/{c['post_id']}/report", data={"reason": "Spam, twice", "csrf": c["utok"]})
    # Your own posts can't be reported.
    assert c["author"].post(f"{c['thread']}/report",
                            data={"reason": "x", "csrf": c["wtok"]}).status_code == 400

    # Members can't see the queue; moderators and admins can, with a count in the header.
    assert member.get("/reports").status_code == 403
    assert "Reports (" not in member.get("/").text
    assert "Reports (1)" in mod.get("/").text and "Reports (1)" in c["admin"].get("/").text
    queue = mod.get("/reports").text
    assert "Spam, twice" in queue and "More spam here" in queue and queue.count('class="card report"') == 1
    assert "(1 open)" in mod.get(f"/f/{c['sf']}/mod").text

    rid = int(re.search(r'id="r(\d+)"', queue).group(1))
    # Dismiss, see it under Handled, reopen.
    assert mod.post(f"/reports/{rid}", data={"action": "dismiss", "csrf": c["mtok"]}).status_code == 303
    assert "No open reports" in mod.get("/reports").text
    assert "Dismissed" in mod.get("/reports?status=closed").text
    mod.post(f"/reports/{rid}", data={"action": "reopen", "csrf": c["mtok"]})
    assert "Reports (1)" in mod.get("/").text

    # Delete the post from the queue: the post is gone, the report resolved, the deletion logged.
    mod.post(f"/reports/{rid}", data={"action": "delete", "reason": "spam", "csrf": c["mtok"]})
    assert "Reports (" not in mod.get("/").text
    assert "[deleted]" in c["admin"].get(c["thread"]).text
    assert "Resolved" in mod.get("/reports?status=closed").text
    log = c["admin"].get("/modlog").text
    assert "delete post" in log and "spam" in log
    assert "Spam, twice" not in log   # reports themselves stay private


def test_deleting_reported_content_resolves_its_reports(make_client):
    c = _setup(make_client, "rep2")
    c["member"].post(f"{c['thread']}/report", data={"reason": "Opening post is spam", "csrf": c["utok"]})
    c["member"].post(f"/p/{c['post_id']}/report", data={"reason": "Reply too", "csrf": c["utok"]})
    assert "Reports (2)" in c["mod"].get("/").text
    # Deleting the whole thread from the thread page resolves both.
    c["mod"].post(f"{c['thread']}/delete", data={"reason": "spam", "csrf": c["mtok"]})
    assert "Reports (" not in c["mod"].get("/").text


def test_moderators_only_see_their_own_subforums_reports(make_client):
    c = _setup(make_client, "rep3")
    other = _setup(make_client, "rep4")
    other["member"].post(f"{other['thread']}/report", data={"reason": "Elsewhere", "csrf": other["utok"]})
    assert "Elsewhere" not in c["mod"].get("/reports").text
    rid = int(re.search(r'id="r(\d+)"', other["mod"].get("/reports").text).group(1))
    assert c["mod"].post(f"/reports/{rid}", data={"action": "dismiss", "csrf": c["mtok"]}).status_code == 303
    assert "Reports (1)" in other["mod"].get("/").text   # c's moderator couldn't dismiss it
    assert "Elsewhere" in c["admin"].get("/reports").text   # admins see every report


def _remote_user(db, name, domain):
    from fedibbs.models import User
    u = User(username=name, domain=domain, local=False, ap_id=f"https://{domain}/u/{name}",
             inbox=f"https://{domain}/u/{name}/inbox")
    db.add(u)
    db.flush()
    return u


def test_incoming_flags(make_client):
    from fedibbs.ap import inbox
    from fedibbs.db import session_scope
    from fedibbs.models import Report, Thread, User
    c = _setup(make_client, "rep5")
    with session_scope() as db:
        thread = db.get(Thread, int(c["thread"].split("/")[-1]))
        lemmy_user = _remote_user(db, "reporter", "lemmy.example")
        # Lemmy: a user Flags a post, addressed to the subforum.
        inbox.handle(db, {"id": "https://lemmy.example/activities/flag/1", "type": "Flag",
                          "actor": lemmy_user.ap_id, "to": [thread.subforum.ap_id], "object": thread.ap_id,
                          "summary": "<p>Spam &amp; scams</p>"}, lemmy_user)
        # Mastodon: the instance actor Flags a local account and a post that isn't here.
        masto = _remote_user(db, "mastodon.example", "mastodon.example")
        target = db.query(User).filter_by(username="rep5_author", local=True).one()
        inbox.handle(db, {"id": "https://mastodon.example/flags/2", "type": "Flag", "actor": masto.ap_id,
                          "object": [target.ap_id, "https://mastodon.example/statuses/9"],
                          "content": "Harassment"}, masto)
        # A Flag about content on another server is ignored.
        inbox.handle(db, {"id": "https://lemmy.example/activities/flag/3", "type": "Flag",
                          "actor": lemmy_user.ap_id, "object": "https://elsewhere.example/post/1",
                          "summary": "not ours"}, lemmy_user)
        reports = {r.reason: r for r in db.query(Report).filter(Report.origin_domain.isnot(None))}
        assert set(reports) == {"Spam & scams", "Harassment"}
        assert reports["Spam & scams"].subforum_id == thread.subforum_id
        assert reports["Harassment"].subforum_id is None and reports["Harassment"].target_user_id == target.id

    mod_queue = c["mod"].get("/reports").text
    assert "Spam &amp; scams" in mod_queue and "via lemmy.example" in mod_queue
    assert "Harassment" not in mod_queue                    # account reports go to admins only
    assert "Harassment" in c["admin"].get("/reports").text
