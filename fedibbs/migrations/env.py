"""Alembic environment. fedibbs runs migrations itself (fedibbs.db.migrate), passing its own
connection in `config.attributes["connection"]`; without one (e.g. autogenerate), it connects
to the configured database."""

from __future__ import annotations

from alembic import context

from fedibbs import models  # noqa: F401  (register tables)
from fedibbs.db import Base, engine, include_object


def _run(connection) -> None:
    context.configure(
        connection=connection,
        target_metadata=Base.metadata,
        # SQLite can't change most column/constraint definitions in place; batch mode
        # rebuilds the table (create new, copy rows, drop old, rename) when needed.
        render_as_batch=True,
        compare_type=True,
        include_object=include_object,
    )
    with context.begin_transaction():
        context.run_migrations()


if context.is_offline_mode():
    raise SystemExit("fedibbs migrations run against a database; offline (SQL script) mode isn't supported.")

conn = context.config.attributes.get("connection")
if conn is not None:
    _run(conn)
else:
    with engine.connect() as conn:
        _run(conn)
        conn.commit()
