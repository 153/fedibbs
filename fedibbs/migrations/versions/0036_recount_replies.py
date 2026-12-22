"""correct the reply counts, which didn't go down when replies were deleted

Revision ID: 0036
Revises: 0035
Create Date: 2026-12-23
"""

from alembic import op

revision = "0036"
down_revision = "0035"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("UPDATE threads SET reply_count = "
               "(SELECT count(*) FROM posts WHERE posts.thread_id = threads.id AND posts.deleted = 0)")


def downgrade() -> None:
    pass    # the old counts were wrong; there's nothing to go back to
