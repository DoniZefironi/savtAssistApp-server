"""Add separate user/staff read cursors on chats and search/history indexes on messages."""

import sqlalchemy as sa
from alembic import op

revision = "c91d4f7b8e20"
down_revision = "a6c3e21b4970"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("chats", sa.Column("user_last_read_message_id", sa.Integer(), nullable=True))
    op.add_column("chats", sa.Column("staff_last_read_message_id", sa.Integer(), nullable=True))

    # Инициализируем курсоры из текущего флага messages.is_read:
    # владелец читал чужие сообщения (оператор/бот), поддержка — сообщения владельца.
    op.execute(
        """
        UPDATE chats c
        SET user_last_read_message_id = (
                SELECT MAX(m.id)
                FROM messages m
                WHERE m.chat_id = c.id
                  AND m.sender_id <> c.user_id
                  AND m.is_read = true
                  AND m.deleted_at IS NULL
            ),
            staff_last_read_message_id = (
                SELECT MAX(m.id)
                FROM messages m
                WHERE m.chat_id = c.id
                  AND m.sender_id = c.user_id
                  AND m.is_read = true
                  AND m.deleted_at IS NULL
            )
        """
    )

    # История сообщений, курсоры before_id/after_id/around_id и превью последнего
    # сообщения работают по (chat_id, id DESC)
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_messages_chat_id_desc "
        "ON messages (chat_id, id DESC)"
    )

    # Ускорение ILIKE-поиска внутри чата и глобального поиска операторов
    op.execute("CREATE EXTENSION IF NOT EXISTS pg_trgm")
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_messages_text_trgm "
        "ON messages USING gin (text gin_trgm_ops) "
        "WHERE text IS NOT NULL AND deleted_at IS NULL"
    )


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS ix_messages_text_trgm")
    op.execute("DROP INDEX IF EXISTS ix_messages_chat_id_desc")
    op.drop_column("chats", "staff_last_read_message_id")
    op.drop_column("chats", "user_last_read_message_id")
