"""admins can show remote subforums on the front page

Revision ID: 0027
Revises: 0026
Create Date: 2026-12-15 14:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = '0027'
down_revision: Union[str, Sequence[str], None] = '0026'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    with op.batch_alter_table('subforums', schema=None) as batch_op:
        batch_op.add_column(sa.Column('on_front_page', sa.Boolean(), server_default='0', nullable=False))


def downgrade() -> None:
    """Downgrade schema."""
    with op.batch_alter_table('subforums', schema=None) as batch_op:
        batch_op.drop_column('on_front_page')
