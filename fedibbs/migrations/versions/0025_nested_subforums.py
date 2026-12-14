"""subforums inside subforums

Revision ID: 0025
Revises: 0024
Create Date: 2026-12-15 12:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = '0025'
down_revision: Union[str, Sequence[str], None] = '0024'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    with op.batch_alter_table('subforums', schema=None) as batch_op:
        batch_op.add_column(sa.Column('parent_id', sa.Integer(), nullable=True))
        batch_op.create_index(batch_op.f('ix_subforums_parent_id'), ['parent_id'], unique=False)
        batch_op.create_foreign_key('fk_subforums_parent_id', 'subforums', ['parent_id'], ['id'],
                                    ondelete='SET NULL')


def downgrade() -> None:
    """Downgrade schema."""
    with op.batch_alter_table('subforums', schema=None) as batch_op:
        batch_op.drop_constraint('fk_subforums_parent_id', type_='foreignkey')
        batch_op.drop_index(batch_op.f('ix_subforums_parent_id'))
        batch_op.drop_column('parent_id')
