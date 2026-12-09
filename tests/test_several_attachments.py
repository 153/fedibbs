"""Several attachments per thread or reply: posting, editing, federating, and the upgrade from one."""

import io
import re
import sqlite3

from conftest import register
from test_polls import PUBLIC, _uid, remote  # noqa: F401  (remote is a fixture)

AP = {"Accept": "application/activity+json"}


def _png(color):
    from PIL import Image
    buf = io.BytesIO()
    Image.new("RGB", (40, 30), color).save(buf, "PNG")
    return buf.getvalue()


def _files(*names):
    colors = [(200, 0, 0), (0, 200, 0), (0, 0, 200), (200, 200, 0), (0, 200, 200), (200, 0, 200)]
    return [("attachment", (n, _png(colors[i % len(colors)]), "image/png")) for i, n in enumerate(names)]


def test_several_attachments(make_client):
    c = make_client()
    tok = register(c, "multipics")
    c.post("/new-subforum", data={"name": "multipicsf", "title": "Multi pics", "csrf": tok})
    assert 'name="attachment" multiple' in c.get("/f/multipicsf/new").text

    r = c.post("/f/multipicsf/new", data={"title": "Three", "body": "pics", "csrf": tok},
               files=_files("a.png", "b.png", "c.png"))
    tid = int(re.match(r"/t/(\d+)", r.headers["location"]).group(1))
    page = c.get(f"/t/{tid}").text
    assert 'class="attachment gallery several"' in page
    assert [n for n in re.findall(r'alt="([abc]\.png)"', page)] == ["a.png", "b.png", "c.png"]
    obj = c.get(f"/t/{tid}", headers=AP).json()
    assert [a["name"] for a in obj["attachment"]] == ["a.png", "b.png", "c.png"]
    assert obj["image"]["url"] == obj["attachment"][0]["url"]

    # The limit (4 by default) counts what's there already.
    r = c.post("/f/multipicsf/new", data={"title": "Too many", "body": "x", "csrf": tok},
               files=_files(*(f"{i}.png" for i in range(5))))
    assert r.status_code == 400 and "up to 4 attachments" in r.text
    r = c.post(f"/t/{tid}/edit", data={"title": "Three", "body": "pics", "csrf": tok},
               files=_files("d.png", "e.png"), follow_redirects=True)
    assert "up to 4 attachments" in r.text

    # Edit: remove one, add one; the new one goes last and the removed file is gone.
    form = c.get(f"/t/{tid}/edit").text
    ids = re.findall(r'name="remove_attachment" value="(\d+)"', form)
    assert len(ids) == 3
    b_url = re.findall(r'href="(/uploads/\d+/b\.png)"', form)[0]
    c.post(f"/t/{tid}/edit", data={"title": "Three", "body": "pics", "remove_attachment": ids[1], "csrf": tok},
           files=_files("d.png"))
    obj = c.get(f"/t/{tid}", headers=AP).json()
    assert [a["name"] for a in obj["attachment"]] == ["a.png", "c.png", "d.png"]
    assert c.get(b_url).status_code == 404

    # A reply can be just files; a non-image is a download link beside the images.
    r = c.post(f"/t/{tid}/reply", data={"body": "", "csrf": tok},
               files=[*_files("x.png"), ("attachment", ("notes.txt", b"hello", "text/plain"))])
    assert r.status_code == 303
    from fedibbs.config import settings
    settings.upload_types = [*settings.upload_types, "txt"]
    try:
        c.post(f"/t/{tid}/reply", data={"body": "", "csrf": tok},
               files=[*_files("y.png"), ("attachment", ("notes.txt", b"hello", "text/plain"))])
        page = c.get(f"/t/{tid}").text
        assert 'class="attachment files"' in page and ">notes.txt</a>" in page and 'alt="y.png"' in page
    finally:
        settings.upload_types.remove("txt")


def test_remote_post_with_several_attachments(remote):
    from fedibbs.models import Thread
    page_id = f"https://other.example/t/pics-{_uid()}"

    def send(attachments):
        page = {"type": "Page", "id": page_id, "attributedTo": remote.other.ap_id,
                "audience": remote.group.ap_id, "to": [remote.group.ap_id, PUBLIC], "name": "Holiday",
                "content": "<p>sea</p>", "published": "2026-12-09T00:00:00Z", "attachment": attachments}
        remote.send({"type": "Announce", "id": f"{remote.group.ap_id}/a/{_uid()}", "actor": remote.group.ap_id,
                     "to": [PUBLIC], "object": {"type": "Create" if not sent else "Update",
                                                "id": f"{page_id}/{_uid()}", "actor": remote.other.ap_id,
                                                "to": [PUBLIC], "object": page}}, remote.group)
        sent.append(1)
        remote.db.expire_all()
        return remote.db.query(Thread).filter_by(ap_id=page_id).one()

    sent = []
    photos = [{"type": "Image", "url": f"https://other.example/m/{i}.jpg", "mediaType": "image/jpeg",
               "name": f"photo {i}"} for i in range(3)]
    t = send(photos)
    assert [(a.url, a.name) for a in t.attachments] == [(f"https://other.example/m/{i}.jpg", f"photo {i}")
                                                        for i in range(3)]
    t = send(photos[1:])            # an edit that drops one
    assert [a.name for a in t.attachments] == ["photo 1", "photo 2"]


def test_upgrade_moves_single_attachments(tmp_path, monkeypatch):
    """0019 moves each post's one attachment into the attachments table."""
    from alembic import command
    from sqlalchemy import create_engine, event
    import fedibbs.db as dbmod
    from fedibbs.config import settings
    path = tmp_path / "old.sqlite"
    engine = create_engine(f"sqlite:///{path}")
    event.listen(engine, "connect", dbmod._sqlite_pragmas)
    monkeypatch.setattr(dbmod, "engine", engine)
    monkeypatch.setattr(settings, "db_path", str(path))
    try:
        cfg = dbmod.alembic_config()
        with engine.connect() as conn:
            cfg.attributes["connection"] = conn
            command.upgrade(cfg, "0018")
            conn.commit()
        with sqlite3.connect(path) as con:
            con.execute("INSERT INTO users (id, username, domain, local, ap_id, is_admin, is_suspended, created_at) "
                        "VALUES (1, 'u', 'x.test', 1, 'https://x.test/u/u', 0, 0, '2026-12-01')")
            con.execute("INSERT INTO subforums (id, name, domain, local, ap_id, title, posting_restricted_to_mods, "
                        "created_at, position) VALUES (1, 'f', 'x.test', 1, 'https://x.test/f/f', 'F', 0, '2026-12-01', 0)")
            con.execute("INSERT INTO uploads (id, user_id, filename, media_type, size, data, created_at) "
                        "VALUES (7, 1, 'cat.png', 'image/png', 1, x'00', '2026-12-01')")
            con.execute("INSERT INTO threads (id, subforum_id, author_id, local, ap_id, title, content_html, locked, "
                        "pinned, deleted, held, reply_count, created_at, last_activity_at, attachment_url, "
                        "attachment_type, attachment_name) VALUES (1, 1, 1, 1, 'https://x.test/t/1', 'T', '', 0, 0, 0, 0, "
                        "0, '2026-12-01', '2026-12-01', '/uploads/7/cat.png', 'image/png', 'cat.png')")
            con.execute("INSERT INTO posts (id, thread_id, author_id, local, ap_id, content_html, deleted, held, "
                        "created_at, attachment_url, attachment_type) VALUES (1, 1, 1, 0, 'https://y.test/p/1', '', 0, 0, "
                        "'2026-12-01', 'https://y.test/a.pdf', 'application/pdf')")
        with engine.connect() as conn:
            # As dbmod.migrate() does: rebuilding threads and posts must not cascade into attachments.
            conn.exec_driver_sql("PRAGMA foreign_keys=OFF")
            conn.commit()
            cfg.attributes["connection"] = conn
            command.upgrade(cfg, "0019")
            conn.commit()
        with sqlite3.connect(path) as con:
            rows = con.execute("SELECT thread_id, post_id, position, url, media_type, name, upload_id "
                               "FROM attachments ORDER BY id").fetchall()
            assert rows == [(1, None, 0, "/uploads/7/cat.png", "image/png", "cat.png", 7),
                            (None, 1, 0, "https://y.test/a.pdf", "application/pdf", None, None)]
            cols = [r[1] for r in con.execute("PRAGMA table_info(threads)")]
            assert "attachment_url" not in cols
        with engine.connect() as conn:
            conn.exec_driver_sql("PRAGMA foreign_keys=OFF")
            conn.commit()
            cfg.attributes["connection"] = conn
            command.downgrade(cfg, "0018")
            conn.commit()
        with sqlite3.connect(path) as con:
            assert con.execute("SELECT attachment_url FROM threads").fetchall() == [("/uploads/7/cat.png",)]
            assert con.execute("SELECT attachment_url FROM posts").fetchall() == [("https://y.test/a.pdf",)]
    finally:
        engine.dispose()
