"""One-off database maintenance tasks, run from the command line while the server is stopped."""

from __future__ import annotations

import sqlite3
from datetime import datetime
from pathlib import Path
from urllib.parse import urlsplit

from sqlalchemy import String, Text, inspect, text

from .config import settings
from .db import Base, engine

# Tables whose text may contain this server's own URLs. Deliberately not included:
# deliveries (already-signed outgoing messages), seen_activities, kv (keys).
URL_TABLES = ("users", "subforums", "threads", "posts", "subscriptions", "modlog", "messages")
SKIP_COLUMNS = {"password_hash", "public_key_pem", "private_key_pem", "post_format", "time_format",
                "source_format", "username", "name", "domain"}


class MaintenanceError(Exception):
    pass


def _origin(url: str) -> str:
    parts = urlsplit(url.strip())
    if parts.scheme not in ("http", "https") or not parts.netloc or parts.path not in ("", "/") \
            or parts.query or parts.fragment:
        raise MaintenanceError(f"not a site address like https://forum.example.com: {url!r}")
    return f"{parts.scheme}://{parts.netloc}"


def _url_columns() -> list[tuple[str, str]]:
    cols = []
    for name in URL_TABLES:
        table = Base.metadata.tables[name]
        for col in table.columns:
            if isinstance(col.type, (String, Text)) and col.name not in SKIP_COLUMNS:
                cols.append((name, col.name))
    return cols


def backup_database() -> Path:
    """Copy the SQLite database next to itself (consistent even in WAL mode)."""
    src = Path(settings.db_path)
    dest = src.with_name(f"{src.name}.backup-{datetime.now():%Y%m%d-%H%M%S}")
    with sqlite3.connect(src) as a, sqlite3.connect(dest) as b:
        a.backup(b)
    return dest


def change_url(old_url: str, new_url: str | None = None, *, dry_run: bool = False) -> dict[str, int]:
    """Rewrite this server's address from `old_url` to `new_url` (default: base_url from config).

    Updates the domain of local users and subforums, and every stored ActivityPub id,
    link and inbox that starts with the old address (including links inside posts).
    Returns {"table.column": rows changed}. Run with the server stopped.
    """
    from . import models  # noqa: F401  (register tables)

    old = _origin(old_url)
    new = _origin(new_url or settings.base_url)
    if old == new:
        raise MaintenanceError(f"the old and new addresses are the same ({new}).")
    old_domain, new_domain = urlsplit(old).netloc, urlsplit(new).netloc
    if not Path(settings.db_path).exists() or not inspect(engine).has_table("users"):
        raise MaintenanceError(f"no fedibbs database at {Path(settings.db_path).resolve()} "
                               "(check `db` in config.toml, and run this from the directory you run the server from).")
    changes: dict[str, int] = {}

    with engine.begin() as conn:
        # Local users and subforums: the domain part of their handles.
        for table, name_col in (("users", "username"), ("subforums", "name")):
            n = conn.execute(text(f"SELECT COUNT(*) FROM {table} WHERE local = 1 AND domain = :old"),
                             {"old": old_domain}).scalar()
            if not n:
                continue
            changes[f"{table}.domain"] = n
            clash = conn.execute(text(
                f"SELECT COUNT(*) FROM {table} a JOIN {table} b ON b.{name_col} = a.{name_col} "
                f"AND b.domain = :new WHERE a.local = 1 AND a.domain = :old"),
                {"old": old_domain, "new": new_domain}).scalar()
            if clash:
                raise MaintenanceError(
                    f"{clash} {table} exist under both {old_domain} and {new_domain} with the same name; "
                    "rename or remove one of each pair first.")
            if not dry_run:
                conn.execute(text(f"UPDATE {table} SET domain = :new WHERE local = 1 AND domain = :old"),
                             {"old": old_domain, "new": new_domain})

        # Every stored URL on the old address: whole values (ids, inboxes) and links inside
        # longer text (post HTML, bios). Matching "old/" avoids touching e.g. ":80001".
        params = {"old": old, "new": new, "old_slash": old + "/", "new_slash": new + "/"}
        for table, col in _url_columns():
            where = f"{col} = :old OR instr({col}, :old_slash) > 0"
            n = conn.execute(text(f"SELECT COUNT(*) FROM {table} WHERE {where}"), params).scalar()
            if not n:
                continue
            changes[f"{table}.{col}"] = n
            if not dry_run:
                conn.execute(text(
                    f"UPDATE {table} SET {col} = CASE WHEN {col} = :old THEN :new "
                    f"ELSE replace({col}, :old_slash, :new_slash) END WHERE {where}"), params)
    return changes
