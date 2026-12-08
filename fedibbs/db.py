from __future__ import annotations

from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

from sqlalchemy import create_engine, event, inspect
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

from .config import settings


class Base(DeclarativeBase):
    pass


engine = create_engine(
    f"sqlite:///{settings.db_path}",
    connect_args={"check_same_thread": False, "timeout": 30},
)


@event.listens_for(engine, "connect")
def _sqlite_pragmas(dbapi_conn, _record):
    cur = dbapi_conn.cursor()
    cur.execute("PRAGMA journal_mode=WAL")
    cur.execute("PRAGMA foreign_keys=ON")
    cur.execute("PRAGMA busy_timeout=30000")
    cur.close()


SessionLocal = sessionmaker(bind=engine, expire_on_commit=False)


def init_db() -> None:
    """Create the database, or bring an existing one up to date, by running any pending migrations."""
    migrate()


def alembic_config():
    from alembic.config import Config

    cfg = Config()
    cfg.set_main_option("script_location", "fedibbs:migrations")
    cfg.set_main_option("file_template", "%%(rev)s_%%(slug)s")
    return cfg


def include_object(obj, name, type_, reflected, compare_to) -> bool:
    """For Alembic's comparisons: leave out tables the models don't describe (the search index)."""
    from .search import is_search_table
    if type_ == "table" and name and is_search_table(name):
        return False
    return True


def migration_heads() -> tuple[str, ...]:
    from alembic.script import ScriptDirectory

    return tuple(ScriptDirectory.from_config(alembic_config()).get_heads())


def migrate(backup: bool = True) -> Path | None:
    """Upgrade the database to the newest migration.

    An existing database that needs upgrading is backed up first (next to it, like
    `change-url` does) and the backup's path is returned. Returns None when nothing was
    backed up: a new database, an up-to-date one, or backup=False.
    """
    import logging

    from alembic import command

    from . import models  # noqa: F401  (register tables)

    log = logging.getLogger("fedibbs")
    heads = migration_heads()
    with engine.connect() as conn:
        current = _current_heads(conn)
        has_tables = bool(inspect(conn).get_table_names())
        conn.rollback()
    if current == set(heads):
        return None
    if not _known(current):
        raise RuntimeError(f"The database is at migration {', '.join(sorted(current))}, which this version of "
                           "fedibbs doesn't know: it was probably used by a newer version. Upgrade fedibbs.")

    saved = None
    if backup and has_tables:
        from .maintenance import backup_database
        saved = backup_database()
        log.info("Backed up the database to %s before upgrading it", saved)

    cfg = alembic_config()
    with engine.connect() as conn:
        # A rebuilt table is dropped and recreated; with foreign keys on, dropping a parent
        # table would cascade-delete its children's rows. The pragma only works outside a transaction.
        conn.exec_driver_sql("PRAGMA foreign_keys=OFF")
        conn.commit()
        try:
            cfg.attributes["connection"] = conn
            command.upgrade(cfg, "head")
            conn.commit()
            problems = conn.exec_driver_sql("PRAGMA foreign_key_check").fetchall()
            conn.rollback()
            if problems:
                log.warning("After upgrading, %d rows point at rows that don't exist (PRAGMA foreign_key_check)",
                            len(problems))
        finally:
            conn.rollback()
            conn.exec_driver_sql("PRAGMA foreign_keys=ON")
            conn.commit()
    log.info("Database upgraded to migration %s", ", ".join(heads))
    return saved


def _current_heads(conn) -> set[str]:
    from alembic.migration import MigrationContext

    return set(MigrationContext.configure(conn).get_current_heads())


def _known(revisions: set[str]) -> bool:
    from alembic.script import ScriptDirectory
    from alembic.util import CommandError

    script = ScriptDirectory.from_config(alembic_config())
    try:
        script.get_revisions(tuple(revisions))
    except CommandError:
        return False
    return True


def get_db() -> Iterator[Session]:
    """FastAPI dependency: one session per request."""
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


@contextmanager
def session_scope() -> Iterator[Session]:
    db = SessionLocal()
    try:
        yield db
        db.commit()
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()
