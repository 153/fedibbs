"""where threads and replies went when threads were merged or split

Revision ID: 0032
Revises: 0031
Create Date: 2026-12-17 14:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = '0032'
down_revision: Union[str, Sequence[str], None] = '0031'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    op.create_table(
        'moved',
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('from_thread_id', sa.Integer(), nullable=True),
        sa.Column('from_post_id', sa.Integer(), nullable=True),
        sa.Column('to_thread_id', sa.Integer(), nullable=True),
        sa.Column('to_post_id', sa.Integer(), nullable=True),
        sa.Column('created_at', sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(['from_thread_id'], ['threads.id'], ondelete='CASCADE'),
        sa.ForeignKeyConstraint(['from_post_id'], ['posts.id'], ondelete='CASCADE'),
        sa.ForeignKeyConstraint(['to_thread_id'], ['threads.id'], ondelete='CASCADE'),
        sa.ForeignKeyConstraint(['to_post_id'], ['posts.id'], ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('from_thread_id'),
        sa.UniqueConstraint('from_post_id'),
    )
    with op.batch_alter_table('moved', schema=None) as batch_op:
        batch_op.create_index(batch_op.f('ix_moved_to_thread_id'), ['to_thread_id'], unique=False)
        batch_op.create_index(batch_op.f('ix_moved_to_post_id'), ['to_post_id'], unique=False)


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_table('moved')
