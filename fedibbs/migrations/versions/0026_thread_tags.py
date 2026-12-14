"""thread tags (prefixes) chosen from a subforum's list

Revision ID: 0026
Revises: 0025
Create Date: 2026-12-15 13:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = '0026'
down_revision: Union[str, Sequence[str], None] = '0025'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    op.create_table(
        'subforum_tags',
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('subforum_id', sa.Integer(), nullable=False),
        sa.Column('name', sa.String(length=32), nullable=False),
        sa.Column('colour', sa.String(length=16), server_default='grey', nullable=False),
        sa.Column('position', sa.Integer(), server_default='0', nullable=False),
        sa.ForeignKeyConstraint(['subforum_id'], ['subforums.id'], ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('id'),
    )
    with op.batch_alter_table('subforum_tags', schema=None) as batch_op:
        batch_op.create_index(batch_op.f('ix_subforum_tags_subforum_id'), ['subforum_id'], unique=False)
    with op.batch_alter_table('threads', schema=None) as batch_op:
        batch_op.add_column(sa.Column('tag_id', sa.Integer(), nullable=True))
        batch_op.create_index(batch_op.f('ix_threads_tag_id'), ['tag_id'], unique=False)
        batch_op.create_foreign_key('fk_threads_tag_id', 'subforum_tags', ['tag_id'], ['id'], ondelete='SET NULL')
    with op.batch_alter_table('subforums', schema=None) as batch_op:
        batch_op.add_column(sa.Column('require_tag', sa.Boolean(), server_default='0', nullable=False))


def downgrade() -> None:
    """Downgrade schema."""
    with op.batch_alter_table('subforums', schema=None) as batch_op:
        batch_op.drop_column('require_tag')
    with op.batch_alter_table('threads', schema=None) as batch_op:
        batch_op.drop_constraint('fk_threads_tag_id', type_='foreignkey')
        batch_op.drop_index(batch_op.f('ix_threads_tag_id'))
        batch_op.drop_column('tag_id')
    with op.batch_alter_table('subforum_tags', schema=None) as batch_op:
        batch_op.drop_index(batch_op.f('ix_subforum_tags_subforum_id'))
    op.drop_table('subforum_tags')
