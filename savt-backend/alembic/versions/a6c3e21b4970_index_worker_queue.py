"""Move indexing requests into a persistent worker queue."""

import sqlalchemy as sa
from alembic import op

revision = "a6c3e21b4970"
down_revision = "a27dc4f3e810"
branch_labels = None
depends_on = None


def upgrade() -> None:
    columns = (
        sa.Column("index_model", sa.String(160)),
        sa.Column("scope", sa.String(20)),
        sa.Column("source_id", sa.Integer()),
        sa.Column("project_id", sa.Integer()),
        sa.Column("force", sa.Boolean(), server_default=sa.false(), nullable=False),
        sa.Column("attempts", sa.Integer(), server_default="0", nullable=False),
        sa.Column("lease_token", sa.Uuid()),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("available_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
    )
    for column in columns:
        op.add_column("bot_reindex_jobs", column)
    op.create_index("ix_bot_reindex_claim", "bot_reindex_jobs", ["index_model", "status", "available_at"])
    op.create_index(
        "ix_bot_reindex_source", "bot_reindex_jobs", ["index_model", "scope", "source_id", "created_at"],
    )
    op.create_index(
        "uq_bot_reindex_queued_source", "bot_reindex_jobs", ["index_model", "scope", "source_id"],
        unique=True, postgresql_where=sa.text("status = 'queued' AND source_id IS NOT NULL"),
    )


def downgrade() -> None:
    op.execute(
        "UPDATE bot_reindex_jobs SET status = 'failed', finished_at = now() "
        "WHERE status IN ('queued', 'retrying', 'running')"
    )
    for name in ("uq_bot_reindex_queued_source", "ix_bot_reindex_source", "ix_bot_reindex_claim"):
        op.drop_index(name, table_name="bot_reindex_jobs")
    for name in ("available_at", "created_at", "lease_token", "attempts", "force",
                 "project_id", "source_id", "scope", "index_model"):
        op.drop_column("bot_reindex_jobs", name)
