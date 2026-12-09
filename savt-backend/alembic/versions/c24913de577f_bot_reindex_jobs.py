"""Persist manual bot reindex jobs in PostgreSQL."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "c24913de577f"
down_revision = "d30ca14f8e71"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "bot_reindex_jobs",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("status", sa.String(32), nullable=False),
        sa.Column("heartbeat_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("finished_at", sa.DateTime(timezone=True)),
        sa.Column("stats", JSONB()),
    )


def downgrade() -> None:
    op.drop_table("bot_reindex_jobs")
