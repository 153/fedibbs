"""Full-text search index (SQLite FTS5) over threads and replies, filled from what's there now.

Revision ID: 0005
Revises: 0004
Create Date: 2026-12-09 00:25:18.416371

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = '0005'
down_revision: Union[str, Sequence[str], None] = '0004'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    # porter: "replies" finds "reply"; remove_diacritics: "cafe" finds "café".
    op.execute("CREATE VIRTUAL TABLE search_index USING fts5("
               "kind UNINDEXED, item_id UNINDEXED, thread_id UNINDEXED, title, body, "
               "tokenize = 'porter unicode61 remove_diacritics 2')")
    # Uses fedibbs.search to turn HTML into text, so a later change there applies when this runs.
    from fedibbs.search import rebuild
    rebuild(op.get_bind())


def downgrade() -> None:
    """Downgrade schema."""
    op.execute("DROP TABLE search_index")
