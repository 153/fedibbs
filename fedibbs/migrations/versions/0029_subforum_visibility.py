"""who can read a subforum: public (federated), or local-only for everyone, members or groups

Revision ID: 0029
Revises: 0028
Create Date: 2026-12-15 17:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = '0029'
down_revision: Union[str, Sequence[str], None] = '0028'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    with op.batch_alter_table('subforums', schema=None) as batch_op:
        batch_op.add_column(sa.Column('visibility', sa.String(length=16), server_default='public', nullable=False))


def downgrade() -> None:
    """Downgrade schema."""
    with op.batch_alter_table('subforums', schema=None) as batch_op:
        batch_op.drop_column('visibility')
