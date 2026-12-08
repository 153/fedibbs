"""Full-text search (fedibbs/search.py)."""

import re

from conftest import register


def test_match_query_never_produces_fts_syntax():
    from fedibbs.search import match_query
    assert match_query("hello world") == '"hello" "world"'
    assert match_query('"exact phrase" other') == '"exact phrase" "other"'
    assert match_query('AND OR NOT ( ) * : ^ - "') is not None   # words, all quoted
    assert match_query('"unclosed') == '"unclosed"'
    assert match_query("*** ---") is None and match_query("") is None


def _hits(client, **params):
    page = client.get("/search", params=params).text
    return page, re.findall(r'<li class="search-hit">\s*<a class="title[^"]*" href="([^"]+)"', page)


def test_search_posts(make_client):
    a, b = make_client(), make_client()
    atok = register(a, "srch_alice")
    btok = register(b, "srch_bob")
    a.post("/new-subforum", data={"name": "srchone", "title": "Search one", "csrf": atok})
    a.post("/new-subforum", data={"name": "srchtwo", "title": "Search two", "csrf": atok})
    t1 = a.post("/f/srchone/new", data={"title": "Gardening tips", "body": "Tomatoes need <b>sun</b>.",
                                         "csrf": atok}).headers["location"]
    t2 = b.post("/f/srchtwo/new", data={"title": "Bicycle repair", "body": "Patch the inner tube.",
                                         "csrf": btok}).headers["location"]
    r = b.post(f"{t1}/reply", data={"body": "My tomato plants are thriving in the shade", "csrf": btok})
    reply = r.headers["location"].rsplit("#p", 1)[1]

    # Words in bodies and titles; stemming ("tomato" finds "Tomatoes"); snippets mark the match.
    page, hits = _hits(a, q="tomato")
    assert set(hits) == {t1, f"/p/{reply}"}
    assert "<mark>Tomatoes</mark>" in page or "<mark>tomato</mark>" in page
    assert "&lt;b&gt;" not in page                                     # HTML is gone from snippets
    assert _hits(a, q="bicycle")[1] == [t2]                             # title match
    assert _hits(a, q="tomato tube")[1] == []                           # every word must match
    assert _hits(a, q='"inner tube"')[1] == [t2]
    assert _hits(a, q='"tube inner"')[1] == []

    # Filters: subforum, author; newest first.
    assert _hits(a, q="tomato", f="srchtwo")[1] == []
    assert _hits(a, q="tomato", by="srch_bob")[1] == [f"/p/{reply}"]
    assert _hits(a, q="tomato", sort="new")[1][0] == f"/p/{reply}"
    assert "No user nobody_x" in _hits(a, q="tomato", by="nobody_x")[0]

    # Odd input is searched, not an error.
    assert a.get("/search", params={"q": 'tomato AND (" OR *'}).status_code == 200

    # Edits are re-indexed; deleted posts and deleted threads' replies disappear.
    tid2 = t2.split("/")[-1]
    b.post(f"/t/{tid2}/edit", data={"title": "Bicycle repair", "body": "Replace the chain.", "csrf": btok})
    assert _hits(a, q="tube")[1] == [] and _hits(a, q="chain")[1] == [t2]
    b.post(f"/p/{reply}/delete", data={"csrf": btok})
    assert _hits(a, q="shade")[1] == []
    a.post(f"{t1}/delete", data={"csrf": atok})
    assert _hits(a, q="tomato")[1] == []


def test_migration_indexes_existing_posts(tmp_path, monkeypatch):
    """0005 fills the index from posts that existed before it."""
    import sqlite3
    from alembic import command
    from sqlalchemy import create_engine, event, text
    import fedibbs.db as dbmod
    from fedibbs.config import settings
    path = tmp_path / "old.db"
    engine = create_engine(f"sqlite:///{path}")
    event.listen(engine, "connect", dbmod._sqlite_pragmas)
    monkeypatch.setattr(dbmod, "engine", engine)
    monkeypatch.setattr(settings, "db_path", str(path))
    cfg = dbmod.alembic_config()
    with engine.connect() as conn:
        cfg.attributes["connection"] = conn
        command.upgrade(cfg, "0004")
        conn.commit()
    with sqlite3.connect(path) as con:
        con.execute("INSERT INTO users (id, username, domain, local, ap_id, is_admin, is_suspended, created_at, "
                    "session_version) VALUES (1, 'u', 'x', 1, 'https://x/u/u', 0, 0, '2026-12-01', 0)")
        con.execute("INSERT INTO subforums (id, name, domain, local, ap_id, title, posting_restricted_to_mods, "
                    "created_at) VALUES (1, 'f', 'x', 1, 'https://x/f/f', 'F', 0, '2026-12-01')")
        con.execute("INSERT INTO threads (id, subforum_id, author_id, local, ap_id, title, content_html, locked, "
                    "pinned, deleted, reply_count, created_at, last_activity_at) VALUES (1, 1, 1, 1, "
                    "'https://x/t/1', 'Old news', '<p>Archived <em>content</em></p>', 0, 0, 0, 0, "
                    "'2026-12-01', '2026-12-01')")
    dbmod.migrate()
    with engine.connect() as conn:
        rows = conn.execute(text("SELECT kind, item_id, body FROM search_index WHERE search_index MATCH 'archived'")).all()
    engine.dispose()
    assert rows == [("t", 1, "Archived content")]
