"""Database migrations (fedibbs/migrations): new databases, databases from before Alembic, upgrades."""

import sqlite3

import pytest
from sqlalchemy import create_engine, event, inspect

import fedibbs.db as dbmod
from fedibbs.config import settings


@pytest.fixture
def use_db(tmp_path, monkeypatch):
    """Point fedibbs.db (and backups) at a database file of the test's own."""
    def switch(name="db.sqlite"):
        path = tmp_path / name
        engine = create_engine(f"sqlite:///{path}")
        event.listen(engine, "connect", dbmod._sqlite_pragmas)
        monkeypatch.setattr(dbmod, "engine", engine)
        monkeypatch.setattr(settings, "db_path", str(path))
        engines.append(engine)
        return path
    engines = []
    yield switch
    for e in engines:
        e.dispose()


def _heads():
    return set(dbmod.migration_heads())


def _diff_with_models():
    from alembic.autogenerate import compare_metadata
    from alembic.migration import MigrationContext
    from fedibbs import models  # noqa: F401
    with dbmod.engine.connect() as c:
        ctx = MigrationContext.configure(c, opts={"compare_type": True, "include_object": dbmod.include_object})
        return compare_metadata(ctx, dbmod.Base.metadata)


def _version(path):
    with sqlite3.connect(path) as con:
        return {r[0] for r in con.execute("SELECT version_num FROM alembic_version")}


def test_new_database_matches_the_models(use_db, tmp_path):
    path = use_db()
    assert dbmod.migrate() is None          # nothing to back up
    assert _version(path) == _heads()
    # A model change without a migration fails here: run `python -m fedibbs new-migration "..."`.
    assert _diff_with_models() == []
    assert dbmod.migrate() is None          # already up to date
    assert not list(tmp_path.glob("*.backup-*"))


def test_database_from_before_alembic_is_upgraded_and_backed_up(use_db, tmp_path):
    path = use_db()
    # Roughly what an old version left behind: some tables, some columns, some rows, no version.
    con = sqlite3.connect(path)
    con.executescript("""
        CREATE TABLE users (id INTEGER PRIMARY KEY, username VARCHAR(64) NOT NULL, domain VARCHAR(255) NOT NULL,
            local BOOLEAN NOT NULL, ap_id VARCHAR(2048) NOT NULL UNIQUE, is_admin BOOLEAN NOT NULL,
            is_suspended BOOLEAN NOT NULL, created_at DATETIME NOT NULL, password_hash VARCHAR(255));
        INSERT INTO users VALUES (1, 'old', 'example.test', 1, 'https://example.test/u/old', 1, 0,
            '2026-12-01 10:00:00', 'scrypt$x');
        CREATE TABLE subforums (id INTEGER PRIMARY KEY, name VARCHAR(64) NOT NULL, domain VARCHAR(255) NOT NULL,
            local BOOLEAN NOT NULL, ap_id VARCHAR(2048) NOT NULL UNIQUE, title VARCHAR(255) NOT NULL,
            posting_restricted_to_mods BOOLEAN NOT NULL, created_at DATETIME NOT NULL,
            creator_id INTEGER REFERENCES users(id) ON DELETE SET NULL);
        INSERT INTO subforums VALUES (1, 'general', 'example.test', 1, 'https://example.test/f/general',
            'General', 0, '2026-12-01 10:00:00', 1);
    """)
    con.commit()
    con.close()

    backup = dbmod.migrate()
    assert backup is not None and backup.exists()
    with sqlite3.connect(backup) as con:   # the backup is the database as it was
        assert con.execute("SELECT username FROM users").fetchall() == [("old",)]
        assert not con.execute("SELECT 1 FROM sqlite_master WHERE name = 'alembic_version'").fetchall()

    assert _version(path) == _heads()
    insp = inspect(dbmod.engine)
    user_cols = {c["name"] for c in insp.get_columns("users")}
    assert {"avatar_url", "signature_html", "session_version"} <= user_cols
    assert {ix["name"] for ix in insp.get_indexes("users")} >= {"ix_users_username", "ix_users_domain"}
    assert insp.has_table("password_resets") and insp.has_table("likes")
    with sqlite3.connect(path) as con:
        # Rows kept; the new required column got its default.
        assert con.execute("SELECT username, session_version FROM users").fetchall() == [("old", 0)]
        assert con.execute("SELECT creator_id FROM subforums").fetchall() == [(1,)]


def test_database_from_a_newer_version_is_refused(use_db):
    path = use_db()
    dbmod.migrate()
    with sqlite3.connect(path) as con:
        con.execute("UPDATE alembic_version SET version_num = '9999'")
    with pytest.raises(RuntimeError, match="newer version"):
        dbmod.migrate()


def test_upgrade_from_the_baseline_keeps_data(use_db):
    """Upgrading from 0001 (the first Alembic version) to the newest keeps users and their rows."""
    from alembic import command
    path = use_db()
    cfg = dbmod.alembic_config()
    with dbmod.engine.connect() as conn:
        cfg.attributes["connection"] = conn
        command.upgrade(cfg, "0001")
        conn.commit()
    with sqlite3.connect(path) as con:
        con.execute("INSERT INTO users (id, username, domain, local, ap_id, is_admin, is_suspended, created_at) "
                    "VALUES (1, 'kept', 'example.test', 1, 'https://example.test/u/kept', 0, 0, '2026-12-01')")
        con.execute("INSERT INTO avatars (id, user_id, data, created_at) VALUES (1, 1, x'00', '2026-12-01')")
    assert dbmod.migrate() is not None
    with sqlite3.connect(path) as con:
        assert con.execute("SELECT username FROM users").fetchall() == [("kept",)]
        # Child rows survive the upgrade (foreign keys are off while it runs, so a rebuilt parent table
        # would not cascade-delete them).
        assert con.execute("SELECT user_id FROM avatars").fetchall() == [(1,)]
