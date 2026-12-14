"""members can add tags to a subforum's list as they post; tags only moderators can use

Revision ID: 0030
Revises: 0029
Create Date: 2026-12-15 20:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = '0030'
down_revision: Union[str, Sequence[str], None] = '0029'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    with op.batch_alter_table('subforums', schema=None) as batch_op:
        batch_op.add_column(sa.Column('open_tags', sa.Boolean(), server_default='0', nullable=False))
    with op.batch_alter_table('subforum_tags', schema=None) as batch_op:
        batch_op.add_column(sa.Column('mod_only', sa.Boolean(), server_default='0', nullable=False))


def downgrade() -> None:
    """Downgrade schema."""
    with op.batch_alter_table('subforum_tags', schema=None) as batch_op:
        batch_op.drop_column('mod_only')
    with op.batch_alter_table('subforums', schema=None) as batch_op:
        batch_op.drop_column('open_tags')
