"""conversations

Private messages were between two local users, each message with its recipient and read and
deleted flags. They move into conversations of two or more people, local or remote: each pair
who wrote to each other becomes a conversation, and each person's read and deleted flags become
a place in it ("read up to message N", "deleted up to message N").

Revision ID: 0020
Revises: 0019
Create Date: 2026-12-10 05:04:53.292854

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = '0020'
down_revision: Union[str, Sequence[str], None] = '0019'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    op.create_table('conversations',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('ap_id', sa.String(length=2048), nullable=True),
    sa.Column('created_at', sa.DateTime(), nullable=False),
    sa.Column('last_message_at', sa.DateTime(), nullable=False),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('ap_id')
    )
    with op.batch_alter_table('conversations', schema=None) as batch_op:
        batch_op.create_index(batch_op.f('ix_conversations_last_message_at'), ['last_message_at'], unique=False)

    op.create_table('conversation_members',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('conversation_id', sa.Integer(), nullable=False),
    sa.Column('user_id', sa.Integer(), nullable=False),
    sa.Column('last_read_id', sa.Integer(), server_default='0', nullable=False),
    sa.Column('cleared_id', sa.Integer(), server_default='0', nullable=False),
    sa.ForeignKeyConstraint(['conversation_id'], ['conversations.id'], ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['user_id'], ['users.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('conversation_id', 'user_id')
    )
    with op.batch_alter_table('conversation_members', schema=None) as batch_op:
        batch_op.create_index(batch_op.f('ix_conversation_members_conversation_id'), ['conversation_id'], unique=False)
        batch_op.create_index(batch_op.f('ix_conversation_members_user_id'), ['user_id'], unique=False)

    with op.batch_alter_table('messages', schema=None) as batch_op:
        batch_op.add_column(sa.Column('conversation_id', sa.Integer(), nullable=True))
        batch_op.add_column(sa.Column('ap_id', sa.String(length=2048), nullable=True))
        batch_op.add_column(sa.Column('deleted', sa.Boolean(), server_default='0', nullable=False))
        batch_op.add_column(sa.Column('updated_at', sa.DateTime(), nullable=True))

    with op.batch_alter_table('users', schema=None) as batch_op:
        batch_op.add_column(sa.Column('chat_messages', sa.Boolean(), server_default='0', nullable=False))

    _pairs_into_conversations()

    with op.batch_alter_table('messages', schema=None) as batch_op:
        batch_op.drop_index(batch_op.f('ix_messages_read'))
        batch_op.drop_index(batch_op.f('ix_messages_recipient_id'))
        batch_op.drop_column('recipient_id')
        batch_op.drop_column('recipient_deleted')
        batch_op.drop_column('sender_deleted')
        batch_op.drop_column('read')
        batch_op.alter_column('conversation_id', existing_type=sa.Integer(), nullable=False)
        batch_op.create_index(batch_op.f('ix_messages_conversation_id'), ['conversation_id'], unique=False)
        batch_op.create_index(batch_op.f('ix_messages_ap_id'), ['ap_id'], unique=True)
        batch_op.create_foreign_key('fk_messages_conversation_id', 'conversations', ['conversation_id'], ['id'],
                                    ondelete='CASCADE')


def downgrade() -> None:
    """Downgrade schema. Only conversations between two people fit the old table; messages in
    larger ones are dropped."""
    with op.batch_alter_table('messages', schema=None) as batch_op:
        batch_op.add_column(sa.Column('read', sa.BOOLEAN(), server_default='0', nullable=False))
        batch_op.add_column(sa.Column('sender_deleted', sa.BOOLEAN(), server_default='0', nullable=False))
        batch_op.add_column(sa.Column('recipient_deleted', sa.BOOLEAN(), server_default='0', nullable=False))
        batch_op.add_column(sa.Column('recipient_id', sa.INTEGER(), nullable=True))

    _conversations_into_pairs()

    with op.batch_alter_table('messages', schema=None) as batch_op:
        batch_op.drop_constraint('fk_messages_conversation_id', type_='foreignkey')
        batch_op.drop_index(batch_op.f('ix_messages_ap_id'))
        batch_op.drop_index(batch_op.f('ix_messages_conversation_id'))
        batch_op.alter_column('recipient_id', existing_type=sa.INTEGER(), nullable=False)
        batch_op.create_foreign_key('fk_messages_recipient_id', 'users', ['recipient_id'], ['id'], ondelete='CASCADE')
        batch_op.create_index(batch_op.f('ix_messages_recipient_id'), ['recipient_id'], unique=False)
        batch_op.create_index(batch_op.f('ix_messages_read'), ['read'], unique=False)
        batch_op.drop_column('updated_at')
        batch_op.drop_column('deleted')
        batch_op.drop_column('ap_id')
        batch_op.drop_column('conversation_id')

    with op.batch_alter_table('users', schema=None) as batch_op:
        batch_op.drop_column('chat_messages')

    with op.batch_alter_table('conversation_members', schema=None) as batch_op:
        batch_op.drop_index(batch_op.f('ix_conversation_members_user_id'))
        batch_op.drop_index(batch_op.f('ix_conversation_members_conversation_id'))

    op.drop_table('conversation_members')
    with op.batch_alter_table('conversations', schema=None) as batch_op:
        batch_op.drop_index(batch_op.f('ix_conversations_last_message_at'))

    op.drop_table('conversations')


def _pairs_into_conversations() -> None:
    conn = op.get_bind()
    rows = conn.execute(sa.text(
        "SELECT id, sender_id, recipient_id, read, sender_deleted, recipient_deleted, created_at "
        "FROM messages ORDER BY id")).all()
    pairs: dict[tuple[int, int], list] = {}
    for row in rows:
        pairs.setdefault(tuple(sorted((row.sender_id, row.recipient_id))), []).append(row)
    for (a, b), msgs in pairs.items():
        conv_id = conn.execute(sa.text(
            "INSERT INTO conversations (created_at, last_message_at) VALUES (:first, :last) RETURNING id"),
            {"first": msgs[0].created_at, "last": msgs[-1].created_at}).scalar_one()
        for user in sorted({a, b}):
            # Read up to just before the first message still unread for them (all of it if none is).
            unread = [m.id for m in msgs if m.recipient_id == user and not m.read and m.sender_id != user]
            last_read = unread[0] - 1 if unread else msgs[-1].id
            # Deleting a conversation flagged every message in it at the time, so the flags are a prefix.
            cleared = max((m.id for m in msgs if (m.sender_id == user and m.sender_deleted)
                           or (m.recipient_id == user and m.recipient_deleted)), default=0)
            conn.execute(sa.text(
                "INSERT INTO conversation_members (conversation_id, user_id, last_read_id, cleared_id) "
                "VALUES (:c, :u, :r, :d)"), {"c": conv_id, "u": user, "r": last_read, "d": cleared})
        ids = [m.id for m in msgs]
        for i in range(0, len(ids), 500):
            chunk = ids[i:i + 500]
            conn.execute(sa.text(
                f"UPDATE messages SET conversation_id = :c WHERE id IN ({','.join(str(x) for x in chunk)})"),
                {"c": conv_id})


def _conversations_into_pairs() -> None:
    conn = op.get_bind()
    members: dict[int, list] = {}
    for row in conn.execute(sa.text(
            "SELECT conversation_id, user_id, last_read_id, cleared_id FROM conversation_members")).all():
        members.setdefault(row.conversation_id, []).append(row)
    for conv_id, people in members.items():
        if len(people) != 2:
            conn.execute(sa.text("DELETE FROM messages WHERE conversation_id = :c"), {"c": conv_id})
            continue
        for me, other in (people, people[::-1]):
            conn.execute(sa.text(
                "UPDATE messages SET recipient_id = :other, read = (id <= :read), "
                "recipient_deleted = (id <= :o_cleared) WHERE conversation_id = :c AND sender_id = :me"),
                {"other": other.user_id, "read": other.last_read_id, "o_cleared": other.cleared_id,
                 "c": conv_id, "me": me.user_id})
            conn.execute(sa.text(
                "UPDATE messages SET sender_deleted = (id <= :cleared) "
                "WHERE conversation_id = :c AND sender_id = :me"),
                {"cleared": me.cleared_id, "c": conv_id, "me": me.user_id})
    conn.execute(sa.text("DELETE FROM messages WHERE recipient_id IS NULL"))
