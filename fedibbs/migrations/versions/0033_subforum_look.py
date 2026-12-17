"""a logo and custom CSS for subforums, and a setting to read them without the CSS

Revision ID: 0033
Revises: 0032
Create Date: 2026-12-17 15:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = '0033'
down_revision: Union[str, Sequence[str], None] = '0032'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    op.create_table(
        'subforum_logos',
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('subforum_id', sa.Integer(), nullable=False),
        sa.Column('data', sa.LargeBinary(), nullable=False),
        sa.Column('created_at', sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(['subforum_id'], ['subforums.id'], ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('id'),
    )
    with op.batch_alter_table('subforum_logos', schema=None) as batch_op:
        batch_op.create_index(batch_op.f('ix_subforum_logos_subforum_id'), ['subforum_id'], unique=False)
    with op.batch_alter_table('subforums', schema=None) as batch_op:
        batch_op.add_column(sa.Column('logo_url', sa.String(length=2048), nullable=True))
        batch_op.add_column(sa.Column('custom_css', sa.Text(), nullable=True))
    with op.batch_alter_table('users', schema=None) as batch_op:
        batch_op.add_column(sa.Column('plain_subforums', sa.Boolean(), server_default='0', nullable=False))


def downgrade() -> None:
    """Downgrade schema."""
    with op.batch_alter_table('users', schema=None) as batch_op:
        batch_op.drop_column('plain_subforums')
    with op.batch_alter_table('subforums', schema=None) as batch_op:
        batch_op.drop_column('custom_css')
        batch_op.drop_column('logo_url')
    op.drop_table('subforum_logos')
