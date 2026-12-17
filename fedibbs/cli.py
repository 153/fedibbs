"""Command line: `python -m fedibbs serve`, `python -m fedibbs make-admin NAME`."""

from __future__ import annotations

import argparse
import logging
import sys


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="fedibbs")
    sub = parser.add_subparsers(dest="cmd", required=True)
    serve = sub.add_parser("serve", help="run the server")
    serve.add_argument("--host", help="listen address (default: from config.toml, else 127.0.0.1)")
    serve.add_argument("--port", type=int, help="listen port (default: from config.toml, else 8000)")
    serve.add_argument("--proxy-headers", action="store_true", default=None,
                       help="trust X-Forwarded-* from a reverse proxy")
    sub.add_parser("init-db", help="create the database, or upgrade it to this version (backing it up first)")
    newmig = sub.add_parser("new-migration", help="(developers) write a migration for changes to models.py")
    newmig.add_argument("message", help='what it changes, e.g. "add password resets"')
    newmig.add_argument("--empty", action="store_true", help="don't compare with the models; write an empty one")
    trans = sub.add_parser("translations", help="(developers, translators) update the translation files from the code")
    trans.add_argument("--add", metavar="CODE", help="start a new language, e.g. fr or pt-BR")
    sub.add_parser("make-smilies", help="(developers) redraw the smilie pictures in fedibbs/static/smilies")
    reset = sub.add_parser("reset-link", help="make a one-time link that lets a local user set a new password")
    reset.add_argument("username")
    admin = sub.add_parser("make-admin", help="grant admin to a local user")
    admin.add_argument("username")
    chg = sub.add_parser("change-url", help="rewrite this server's old address (e.g. http://localhost:8000) "
                                            "to the base_url in config.toml; stop the server first")
    chg.add_argument("old_url", help="the address the data was created under, e.g. http://localhost:8000")
    chg.add_argument("--dry-run", action="store_true", help="only show what would change")
    args = parser.parse_args(argv)

    if args.cmd == "translations":
        from babel import UnknownLocaleError
        from .translate import update
        try:
            for code, done, total in update(args.add):
                print(f"{code}: {done} of {total} texts translated")
        except (UnknownLocaleError, ValueError) as e:
            print(f"error: {e}", file=sys.stderr)
            return 1
        return 0
    if args.cmd == "change-url":
        from .config import settings
        from .maintenance import MaintenanceError, backup_database, change_url
        try:
            changes = change_url(args.old_url, dry_run=True)
            if not changes:
                print(f"Nothing in {settings.db_path} uses {args.old_url}.")
                return 0
            verb = "Would change" if args.dry_run else "Changing"
            print(f"{verb} {args.old_url} -> {settings.base_url} in {settings.db_path}:")
            for where, n in changes.items():
                print(f"  {where}: {n} row{'s' if n != 1 else ''}")
            if args.dry_run:
                return 0
            print(f"Backed up the database to {backup_database()}")
            change_url(args.old_url)
        except MaintenanceError as e:
            print(f"error: {e}", file=sys.stderr)
            return 1
        print("Done. Restart the server.")
        return 0

    if args.cmd == "make-smilies":
        from pathlib import Path
        from .smilies import draw_all
        folder = Path(__file__).parent / "static" / "smilies"
        print(f"Wrote {len(draw_all(folder))} pictures to {folder}")
        return 0
    if args.cmd == "new-migration":
        return _new_migration(args.message, autogenerate=not args.empty)

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")

    if args.cmd == "serve":
        import uvicorn
        from .config import settings
        uvicorn.run(
            "fedibbs.app:app",
            host=args.host or settings.host,
            port=args.port or settings.port,
            proxy_headers=args.proxy_headers if args.proxy_headers is not None else settings.proxy_headers,
        )
        return 0

    from .db import init_db
    init_db()
    if args.cmd == "init-db":
        print("Database ready.")
        return 0

    if args.cmd == "make-admin":
        from sqlalchemy import select
        from .db import session_scope
        from .models import User
        with session_scope() as db:
            user = db.scalar(select(User).where(User.local.is_(True), User.username == args.username.lower()))
            if user is None:
                print(f"No local user {args.username}", file=sys.stderr)
                return 1
            user.is_admin = True
        print(f"{args.username} is now an admin.")
        return 0
    if args.cmd == "reset-link":
        from sqlalchemy import select
        from . import services
        from .db import session_scope
        from .models import User
        with session_scope() as db:
            user = db.scalar(select(User).where(User.local.is_(True), User.username == args.username.lower()))
            if user is None:
                print(f"No local user {args.username}", file=sys.stderr)
                return 1
            url, reset = services.create_password_reset(db, user, created_by=None)
            expires = reset.expires_at
        print(f"Password reset link for {args.username} (works once, until {expires:%Y-%m-%d %H:%M} UTC):")
        print(url)
        return 0
    return 1


def _new_migration(message: str, autogenerate: bool) -> int:
    """Write fedibbs/migrations/versions/NNNN_<message>.py, numbered after the newest one.

    The models are compared with a throwaway database built from the existing migrations,
    so the database in config.toml is neither needed nor touched."""
    import tempfile
    from pathlib import Path
    from alembic import command
    from sqlalchemy import create_engine, event
    from . import db as dbmod

    heads = dbmod.migration_heads()
    if len(heads) != 1:
        print(f"error: expected one newest migration, found {', '.join(heads)}", file=sys.stderr)
        return 1
    rev_id = f"{int(heads[0]) + 1:04d}"
    with tempfile.TemporaryDirectory(prefix="fedibbs-migration-") as tmp:
        scratch = create_engine(f"sqlite:///{Path(tmp) / 'scratch.db'}")
        event.listen(scratch, "connect", dbmod._sqlite_pragmas)
        real, dbmod.engine = dbmod.engine, scratch
        try:
            if autogenerate:
                dbmod.migrate(backup=False)
            script = command.revision(dbmod.alembic_config(), message=message, autogenerate=autogenerate,
                                      rev_id=rev_id)
        finally:
            dbmod.engine = real
            scratch.dispose()
    print(f"Wrote {script.path}. Read it and fix it up before committing:")
    print("autogenerate misses renames (it sees a drop and an add) and data changes.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
