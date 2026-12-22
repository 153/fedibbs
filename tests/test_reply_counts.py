"""A thread's reply count goes down when replies are deleted, whoever deletes them and however."""

from test_remote_moderators import PUBLIC, env  # noqa: F401  (a fixture)


def _count(e):
    e.db.expire_all()
    return e.thread.reply_count


def _reply(e, client=None, tok=None):
    r = (client or e.member).post(f"/t/{e.tid}/reply", data={"body": "more", "csrf": tok or e.mtok})
    return int(r.headers["location"].rsplit("#p", 1)[1])


def _remote_reply(e, user):
    e.count += 1
    note = f"https://{e.host}/notes/{e.count}"
    e.send("Create", {"type": "Note", "id": note, "attributedTo": user.ap_id, "content": "<p>hi</p>",
                      "inReplyTo": e.thread.ap_id, "to": [PUBLIC]}, user)
    return note


def test_deleting_and_restoring_one(env):
    e = env
    assert _count(e) == 1
    own = _reply(e)
    assert _count(e) == 2
    e.member.post(f"/p/{own}/delete", data={"csrf": e.mtok})               # its author
    assert _count(e) == 1
    e.member.post(f"/p/{own}/delete", data={"csrf": e.mtok})               # twice counts once
    assert _count(e) == 1
    listed = e.client.get(f"/f/{e.sf.name}").text
    assert '<span class="count">1</span>' in listed
    delete = e.send("Delete", e.post.ap_id, summary="no")                  # a moderator, on another server
    assert _count(e) == 0
    e.send("Undo", delete)
    assert _count(e) == 1
    _reply(e)
    assert _count(e) == 2


def test_deleted_by_another_server(env):
    e = env
    note = _remote_reply(e, e.fan)
    assert _count(e) == 2
    e.send("Delete", note, e.fan)
    assert _count(e) == 1


def test_everything_someone_posted(env):
    e = env
    _remote_reply(e, e.troll), _remote_reply(e, e.troll), _reply(e, e.client, e.tok)
    assert _count(e) == 4
    e.client.post(f"/f/{e.sf.name}/mod/ban", data={"target": e.troll.handle, "remove_content": "true", "csrf": e.tok})
    assert _count(e) == 2


def test_deleted_accounts(env):
    e = env
    _remote_reply(e, e.fan), _reply(e, e.client, e.tok)
    assert _count(e) == 3
    e.send("Delete", e.fan.ap_id, e.fan)
    assert _count(e) == 2
    e.member.post("/settings/delete", data={"password": "password123", "confirm": e.author.username,
                                                    "remove_content": "true", "csrf": e.mtok})
    assert _count(e) == 1


def test_the_migration_corrects_old_counts(env):
    from importlib import import_module
    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    e = env
    _reply(e)
    e.db.expire_all()
    e.post.deleted = True
    e.thread.reply_count = 7
    e.db.commit()
    with Operations.context(MigrationContext.configure(e.db.connection())):
        import_module("fedibbs.migrations.versions.0036_recount_replies").upgrade()
    e.db.commit()
    assert _count(e) == 1
