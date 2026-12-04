"""Command line: `python -m fedibbs serve`, `python -m fedibbs make-admin NAME`."""

from __future__ import annotations

import argparse
import logging
import sys


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="fedibbs")
    sub = parser.add_subparsers(dest="cmd", required=True)
    serve = sub.add_parser("serve", help="run the server")
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=8000)
    serve.add_argument("--proxy-headers", action="store_true", help="trust X-Forwarded-* from a reverse proxy")
    sub.add_parser("init-db", help="create database tables")
    admin = sub.add_parser("make-admin", help="grant admin to a local user")
    admin.add_argument("username")
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")

    if args.cmd == "serve":
        import uvicorn
        uvicorn.run("fedibbs.app:app", host=args.host, port=args.port, proxy_headers=args.proxy_headers)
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
    return 1


if __name__ == "__main__":
    sys.exit(main())
