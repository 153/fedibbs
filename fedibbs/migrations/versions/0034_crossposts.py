"""which thread a thread was crossposted from

Revision ID: 0034
Revises: 0033
Create Date: 2026-12-17 16:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = '0034'
down_revision: Union[str, Sequence[str], None] = '0033'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    with op.batch_alter_table('threads', schema=None) as batch_op:
        batch_op.add_column(sa.Column('crosspost_of_id', sa.Integer(), nullable=True))
        batch_op.create_index(batch_op.f('ix_threads_crosspost_of_id'), ['crosspost_of_id'], unique=False)
        batch_op.create_foreign_key('fk_threads_crosspost_of_id', 'threads', ['crosspost_of_id'], ['id'],
                                    ondelete='SET NULL')


def downgrade() -> None:
    """Downgrade schema."""
    with op.batch_alter_table('threads', schema=None) as batch_op:
        batch_op.drop_constraint('fk_threads_crosspost_of_id', type_='foreignkey')
        batch_op.drop_index(batch_op.f('ix_threads_crosspost_of_id'))
        batch_op.drop_column('crosspost_of_id')
