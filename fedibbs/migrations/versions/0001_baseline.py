"""Baseline: the schema fedibbs had when it started using Alembic (December 2026).

Databases made before then have no version recorded. For them this step only fills in
what an older version may lack (whole tables, columns that may be empty, and indexes),
the same catch-up the server used to do on every start. A new database gets everything.

The tables below are a frozen copy of the models at that point. Don't edit them to match
later models: later changes belong in later migrations.
"""

import sqlalchemy as sa
from alembic import op

revision = "0001"
down_revision = None
branch_labels = None
depends_on = None

meta = sa.MetaData()


def _table(name, *items):
    return sa.Table(name, meta, *items)


def _index(name, table, columns, unique=False):
    t = meta.tables[table]
    sa.Index(name, *(t.c[c] for c in columns), unique=unique)


_table('deliveries',
sa.Column('id', sa.Integer(), nullable=False),
sa.Column('inbox', sa.String(length=2048), nullable=False),
sa.Column('payload', sa.Text(), nullable=False),
sa.Column('signer_kind', sa.String(length=16), nullable=False),
sa.Column('signer_id', sa.Integer(), nullable=True),
sa.Column('status', sa.String(length=16), nullable=False),
sa.Column('attempts', sa.Integer(), nullable=False),
sa.Column('next_attempt_at', sa.DateTime(), nullable=False),
sa.Column('last_error', sa.Text(), nullable=True),
sa.Column('created_at', sa.DateTime(), nullable=False),
sa.PrimaryKeyConstraint('id')
)
_index('ix_deliveries_next_attempt_at', 'deliveries', ['next_attempt_at'], unique=False)
_index('ix_deliveries_status', 'deliveries', ['status'], unique=False)
_table('instance_blocks',
sa.Column('id', sa.Integer(), nullable=False),
sa.Column('domain', sa.String(length=255), nullable=False),
sa.Column('reason', sa.Text(), nullable=True),
sa.Column('created_at', sa.DateTime(), nullable=False),
sa.PrimaryKeyConstraint('id'),
sa.UniqueConstraint('domain')
)
_table('kv',
sa.Column('key', sa.String(length=128), nullable=False),
sa.Column('value', sa.Text(), nullable=False),
sa.PrimaryKeyConstraint('key')
)
_table('seen_activities',
sa.Column('id', sa.Integer(), nullable=False),
sa.Column('ap_id', sa.String(length=2048), nullable=False),
sa.Column('received_at', sa.DateTime(), nullable=False),
sa.PrimaryKeyConstraint('id'),
sa.UniqueConstraint('ap_id')
)
_table('users',
sa.Column('id', sa.Integer(), nullable=False),
sa.Column('username', sa.String(length=64), nullable=False),
sa.Column('domain', sa.String(length=255), nullable=False),
sa.Column('local', sa.Boolean(), nullable=False),
sa.Column('ap_id', sa.String(length=2048), nullable=False),
sa.Column('url', sa.String(length=2048), nullable=True),
sa.Column('inbox', sa.String(length=2048), nullable=True),
sa.Column('shared_inbox', sa.String(length=2048), nullable=True),
sa.Column('display_name', sa.String(length=255), nullable=True),
sa.Column('bio', sa.Text(), nullable=True),
sa.Column('avatar_url', sa.String(length=2048), nullable=True),
sa.Column('post_format', sa.String(length=16), nullable=True),
sa.Column('time_format', sa.String(length=16), nullable=True),
sa.Column('signature_source', sa.Text(), nullable=True),
sa.Column('signature_format', sa.String(length=16), nullable=True),
sa.Column('signature_html', sa.Text(), nullable=True),
sa.Column('public_key_pem', sa.Text(), nullable=True),
sa.Column('private_key_pem', sa.Text(), nullable=True),
sa.Column('password_hash', sa.String(length=255), nullable=True),
sa.Column('is_admin', sa.Boolean(), nullable=False),
sa.Column('is_suspended', sa.Boolean(), nullable=False),
sa.Column('created_at', sa.DateTime(), nullable=False),
sa.Column('published_at', sa.DateTime(), nullable=True),
sa.Column('fetched_at', sa.DateTime(), nullable=True),
sa.PrimaryKeyConstraint('id'),
sa.UniqueConstraint('ap_id'),
sa.UniqueConstraint('username', 'domain')
)
_index('ix_users_domain', 'users', ['domain'], unique=False)
_index('ix_users_local', 'users', ['local'], unique=False)
_index('ix_users_username', 'users', ['username'], unique=False)
_table('avatars',
sa.Column('id', sa.Integer(), nullable=False),
sa.Column('user_id', sa.Integer(), nullable=False),
sa.Column('data', sa.LargeBinary(), nullable=False),
sa.Column('created_at', sa.DateTime(), nullable=False),
sa.ForeignKeyConstraint(['user_id'], ['users.id'], ondelete='CASCADE'),
sa.PrimaryKeyConstraint('id')
)
_index('ix_avatars_user_id', 'avatars', ['user_id'], unique=False)
_table('drafts',
sa.Column('id', sa.Integer(), nullable=False),
sa.Column('user_id', sa.Integer(), nullable=False),
sa.Column('key', sa.String(length=64), nullable=False),
sa.Column('title', sa.String(length=300), nullable=True),
sa.Column('body', sa.Text(), nullable=False),
sa.Column('format', sa.String(length=16), nullable=True),
sa.Column('updated_at', sa.DateTime(), nullable=False),
sa.ForeignKeyConstraint(['user_id'], ['users.id'], ondelete='CASCADE'),
sa.PrimaryKeyConstraint('id'),
sa.UniqueConstraint('user_id', 'key')
)
_index('ix_drafts_user_id', 'drafts', ['user_id'], unique=False)
_table('messages',
sa.Column('id', sa.Integer(), nullable=False),
sa.Column('sender_id', sa.Integer(), nullable=False),
sa.Column('recipient_id', sa.Integer(), nullable=False),
sa.Column('content_html', sa.Text(), nullable=False),
sa.Column('source', sa.Text(), nullable=True),
sa.Column('source_format', sa.String(length=16), nullable=True),
sa.Column('read', sa.Boolean(), nullable=False),
sa.Column('sender_deleted', sa.Boolean(), nullable=False),
sa.Column('recipient_deleted', sa.Boolean(), nullable=False),
sa.Column('created_at', sa.DateTime(), nullable=False),
sa.ForeignKeyConstraint(['recipient_id'], ['users.id'], ondelete='CASCADE'),
sa.ForeignKeyConstraint(['sender_id'], ['users.id'], ondelete='CASCADE'),
sa.PrimaryKeyConstraint('id')
)
_index('ix_messages_created_at', 'messages', ['created_at'], unique=False)
_index('ix_messages_read', 'messages', ['read'], unique=False)
_index('ix_messages_recipient_id', 'messages', ['recipient_id'], unique=False)
_index('ix_messages_sender_id', 'messages', ['sender_id'], unique=False)
_table('subforums',
sa.Column('id', sa.Integer(), nullable=False),
sa.Column('name', sa.String(length=64), nullable=False),
sa.Column('domain', sa.String(length=255), nullable=False),
sa.Column('local', sa.Boolean(), nullable=False),
sa.Column('ap_id', sa.String(length=2048), nullable=False),
sa.Column('url', sa.String(length=2048), nullable=True),
sa.Column('title', sa.String(length=255), nullable=False),
sa.Column('description', sa.Text(), nullable=True),
sa.Column('inbox', sa.String(length=2048), nullable=True),
sa.Column('shared_inbox', sa.String(length=2048), nullable=True),
sa.Column('followers_url', sa.String(length=2048), nullable=True),
sa.Column('outbox_url', sa.String(length=2048), nullable=True),
sa.Column('public_key_pem', sa.Text(), nullable=True),
sa.Column('private_key_pem', sa.Text(), nullable=True),
sa.Column('posting_restricted_to_mods', sa.Boolean(), nullable=False),
sa.Column('creator_id', sa.Integer(), nullable=True),
sa.Column('created_at', sa.DateTime(), nullable=False),
sa.Column('fetched_at', sa.DateTime(), nullable=True),
sa.ForeignKeyConstraint(['creator_id'], ['users.id'], ondelete='SET NULL'),
sa.PrimaryKeyConstraint('id'),
sa.UniqueConstraint('ap_id'),
sa.UniqueConstraint('name', 'domain')
)
_index('ix_subforums_domain', 'subforums', ['domain'], unique=False)
_index('ix_subforums_local', 'subforums', ['local'], unique=False)
_index('ix_subforums_name', 'subforums', ['name'], unique=False)
_table('uploads',
sa.Column('id', sa.Integer(), nullable=False),
sa.Column('user_id', sa.Integer(), nullable=False),
sa.Column('filename', sa.String(length=255), nullable=False),
sa.Column('media_type', sa.String(length=127), nullable=False),
sa.Column('size', sa.Integer(), nullable=False),
sa.Column('data', sa.LargeBinary(), nullable=False),
sa.Column('created_at', sa.DateTime(), nullable=False),
sa.ForeignKeyConstraint(['user_id'], ['users.id'], ondelete='CASCADE'),
sa.PrimaryKeyConstraint('id')
)
_index('ix_uploads_user_id', 'uploads', ['user_id'], unique=False)
_table('modlog',
sa.Column('id', sa.Integer(), nullable=False),
sa.Column('subforum_id', sa.Integer(), nullable=True),
sa.Column('moderator_id', sa.Integer(), nullable=True),
sa.Column('action', sa.String(length=64), nullable=False),
sa.Column('target', sa.String(length=2048), nullable=False),
sa.Column('reason', sa.Text(), nullable=True),
sa.Column('created_at', sa.DateTime(), nullable=False),
sa.ForeignKeyConstraint(['moderator_id'], ['users.id'], ondelete='SET NULL'),
sa.ForeignKeyConstraint(['subforum_id'], ['subforums.id'], ondelete='SET NULL'),
sa.PrimaryKeyConstraint('id')
)
_index('ix_modlog_created_at', 'modlog', ['created_at'], unique=False)
_index('ix_modlog_subforum_id', 'modlog', ['subforum_id'], unique=False)
_table('subforum_bans',
sa.Column('id', sa.Integer(), nullable=False),
sa.Column('subforum_id', sa.Integer(), nullable=False),
sa.Column('user_id', sa.Integer(), nullable=False),
sa.Column('reason', sa.Text(), nullable=True),
sa.Column('created_at', sa.DateTime(), nullable=False),
sa.ForeignKeyConstraint(['subforum_id'], ['subforums.id'], ondelete='CASCADE'),
sa.ForeignKeyConstraint(['user_id'], ['users.id'], ondelete='CASCADE'),
sa.PrimaryKeyConstraint('id'),
sa.UniqueConstraint('subforum_id', 'user_id')
)
_index('ix_subforum_bans_subforum_id', 'subforum_bans', ['subforum_id'], unique=False)
_index('ix_subforum_bans_user_id', 'subforum_bans', ['user_id'], unique=False)
_table('subforum_moderators',
sa.Column('id', sa.Integer(), nullable=False),
sa.Column('subforum_id', sa.Integer(), nullable=False),
sa.Column('user_id', sa.Integer(), nullable=False),
sa.Column('created_at', sa.DateTime(), nullable=False),
sa.ForeignKeyConstraint(['subforum_id'], ['subforums.id'], ondelete='CASCADE'),
sa.ForeignKeyConstraint(['user_id'], ['users.id'], ondelete='CASCADE'),
sa.PrimaryKeyConstraint('id'),
sa.UniqueConstraint('subforum_id', 'user_id')
)
_index('ix_subforum_moderators_subforum_id', 'subforum_moderators', ['subforum_id'], unique=False)
_index('ix_subforum_moderators_user_id', 'subforum_moderators', ['user_id'], unique=False)
_table('subscriptions',
sa.Column('id', sa.Integer(), nullable=False),
sa.Column('subforum_id', sa.Integer(), nullable=False),
sa.Column('user_id', sa.Integer(), nullable=False),
sa.Column('accepted', sa.Boolean(), nullable=False),
sa.Column('follow_ap_id', sa.String(length=2048), nullable=True),
sa.Column('created_at', sa.DateTime(), nullable=False),
sa.ForeignKeyConstraint(['subforum_id'], ['subforums.id'], ondelete='CASCADE'),
sa.ForeignKeyConstraint(['user_id'], ['users.id'], ondelete='CASCADE'),
sa.PrimaryKeyConstraint('id'),
sa.UniqueConstraint('subforum_id', 'user_id')
)
_index('ix_subscriptions_subforum_id', 'subscriptions', ['subforum_id'], unique=False)
_index('ix_subscriptions_user_id', 'subscriptions', ['user_id'], unique=False)
_table('threads',
sa.Column('id', sa.Integer(), nullable=False),
sa.Column('subforum_id', sa.Integer(), nullable=False),
sa.Column('author_id', sa.Integer(), nullable=False),
sa.Column('local', sa.Boolean(), nullable=False),
sa.Column('ap_id', sa.String(length=2048), nullable=False),
sa.Column('url', sa.String(length=2048), nullable=True),
sa.Column('title', sa.String(length=300), nullable=False),
sa.Column('content_html', sa.Text(), nullable=False),
sa.Column('source', sa.Text(), nullable=True),
sa.Column('source_format', sa.String(length=16), nullable=True),
sa.Column('attachment_url', sa.String(length=2048), nullable=True),
sa.Column('attachment_type', sa.String(length=127), nullable=True),
sa.Column('attachment_name', sa.String(length=255), nullable=True),
sa.Column('locked', sa.Boolean(), nullable=False),
sa.Column('pinned', sa.Boolean(), nullable=False),
sa.Column('deleted', sa.Boolean(), nullable=False),
sa.Column('reply_count', sa.Integer(), nullable=False),
sa.Column('created_at', sa.DateTime(), nullable=False),
sa.Column('updated_at', sa.DateTime(), nullable=True),
sa.Column('last_activity_at', sa.DateTime(), nullable=False),
sa.Column('replies_fetched_at', sa.DateTime(), nullable=True),
sa.ForeignKeyConstraint(['author_id'], ['users.id'], ondelete='CASCADE'),
sa.ForeignKeyConstraint(['subforum_id'], ['subforums.id'], ondelete='CASCADE'),
sa.PrimaryKeyConstraint('id'),
sa.UniqueConstraint('ap_id')
)
_index('ix_threads_author_id', 'threads', ['author_id'], unique=False)
_index('ix_threads_last_activity_at', 'threads', ['last_activity_at'], unique=False)
_index('ix_threads_subforum_id', 'threads', ['subforum_id'], unique=False)
_table('posts',
sa.Column('id', sa.Integer(), nullable=False),
sa.Column('thread_id', sa.Integer(), nullable=False),
sa.Column('author_id', sa.Integer(), nullable=False),
sa.Column('parent_id', sa.Integer(), nullable=True),
sa.Column('local', sa.Boolean(), nullable=False),
sa.Column('ap_id', sa.String(length=2048), nullable=False),
sa.Column('url', sa.String(length=2048), nullable=True),
sa.Column('content_html', sa.Text(), nullable=False),
sa.Column('source', sa.Text(), nullable=True),
sa.Column('source_format', sa.String(length=16), nullable=True),
sa.Column('attachment_url', sa.String(length=2048), nullable=True),
sa.Column('attachment_type', sa.String(length=127), nullable=True),
sa.Column('attachment_name', sa.String(length=255), nullable=True),
sa.Column('deleted', sa.Boolean(), nullable=False),
sa.Column('created_at', sa.DateTime(), nullable=False),
sa.Column('updated_at', sa.DateTime(), nullable=True),
sa.ForeignKeyConstraint(['author_id'], ['users.id'], ondelete='CASCADE'),
sa.ForeignKeyConstraint(['parent_id'], ['posts.id'], ondelete='SET NULL'),
sa.ForeignKeyConstraint(['thread_id'], ['threads.id'], ondelete='CASCADE'),
sa.PrimaryKeyConstraint('id'),
sa.UniqueConstraint('ap_id')
)
_index('ix_posts_author_id', 'posts', ['author_id'], unique=False)
_index('ix_posts_created_at', 'posts', ['created_at'], unique=False)
_index('ix_posts_thread_id', 'posts', ['thread_id'], unique=False)
_table('thread_subscriptions',
sa.Column('id', sa.Integer(), nullable=False),
sa.Column('thread_id', sa.Integer(), nullable=False),
sa.Column('user_id', sa.Integer(), nullable=False),
sa.Column('created_at', sa.DateTime(), nullable=False),
sa.ForeignKeyConstraint(['thread_id'], ['threads.id'], ondelete='CASCADE'),
sa.ForeignKeyConstraint(['user_id'], ['users.id'], ondelete='CASCADE'),
sa.PrimaryKeyConstraint('id'),
sa.UniqueConstraint('thread_id', 'user_id')
)
_index('ix_thread_subscriptions_thread_id', 'thread_subscriptions', ['thread_id'], unique=False)
_index('ix_thread_subscriptions_user_id', 'thread_subscriptions', ['user_id'], unique=False)
_table('likes',
sa.Column('id', sa.Integer(), nullable=False),
sa.Column('user_id', sa.Integer(), nullable=False),
sa.Column('thread_id', sa.Integer(), nullable=True),
sa.Column('post_id', sa.Integer(), nullable=True),
sa.Column('ap_id', sa.String(length=2048), nullable=False),
sa.Column('created_at', sa.DateTime(), nullable=False),
sa.ForeignKeyConstraint(['post_id'], ['posts.id'], ondelete='CASCADE'),
sa.ForeignKeyConstraint(['thread_id'], ['threads.id'], ondelete='CASCADE'),
sa.ForeignKeyConstraint(['user_id'], ['users.id'], ondelete='CASCADE'),
sa.PrimaryKeyConstraint('id'),
sa.UniqueConstraint('ap_id'),
sa.UniqueConstraint('user_id', 'post_id'),
sa.UniqueConstraint('user_id', 'thread_id')
)
_index('ix_likes_post_id', 'likes', ['post_id'], unique=False)
_index('ix_likes_thread_id', 'likes', ['thread_id'], unique=False)
_index('ix_likes_user_id', 'likes', ['user_id'], unique=False)
_table('notifications',
sa.Column('id', sa.Integer(), nullable=False),
sa.Column('user_id', sa.Integer(), nullable=False),
sa.Column('kind', sa.String(length=16), nullable=False),
sa.Column('actor_id', sa.Integer(), nullable=False),
sa.Column('thread_id', sa.Integer(), nullable=False),
sa.Column('post_id', sa.Integer(), nullable=True),
sa.Column('read', sa.Boolean(), nullable=False),
sa.Column('created_at', sa.DateTime(), nullable=False),
sa.ForeignKeyConstraint(['actor_id'], ['users.id'], ondelete='CASCADE'),
sa.ForeignKeyConstraint(['post_id'], ['posts.id'], ondelete='CASCADE'),
sa.ForeignKeyConstraint(['thread_id'], ['threads.id'], ondelete='CASCADE'),
sa.ForeignKeyConstraint(['user_id'], ['users.id'], ondelete='CASCADE'),
sa.PrimaryKeyConstraint('id')
)
_index('ix_notifications_created_at', 'notifications', ['created_at'], unique=False)
_index('ix_notifications_post_id', 'notifications', ['post_id'], unique=False)
_index('ix_notifications_read', 'notifications', ['read'], unique=False)
_index('ix_notifications_thread_id', 'notifications', ['thread_id'], unique=False)
_index('ix_notifications_user_id', 'notifications', ['user_id'], unique=False)


def upgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)
    existing = set(insp.get_table_names())
    for table in meta.sorted_tables:
        if table.name not in existing:
            table.create(bind)  # with its indexes
            continue
        have = {c["name"] for c in insp.get_columns(table.name)}
        for col in table.columns:
            if col.name in have:
                continue
            if not col.nullable:
                raise RuntimeError(f"Can't add required column {table.name}.{col.name} to an old database. "
                                   "Restore a backup or start a new database.")
            op.add_column(table.name, sa.Column(col.name, col.type, nullable=True))
        have_indexes = {ix["name"] for ix in insp.get_indexes(table.name)}
        for ix in table.indexes:
            if ix.name not in have_indexes:
                ix.create(bind)


def downgrade() -> None:
    for table in reversed(meta.sorted_tables):
        op.drop_table(table.name)
