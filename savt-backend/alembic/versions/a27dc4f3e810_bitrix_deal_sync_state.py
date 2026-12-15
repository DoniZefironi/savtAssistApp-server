"""Persist the latest Bitrix deal reconciliation result."""

import sqlalchemy as sa
from alembic import op

revision = "a27dc4f3e810"
down_revision = "f2e8c1a6d405"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "bitrix_deal_sync_state",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=False),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("last_success_at", sa.DateTime(timezone=True)),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("checked", sa.Integer(), nullable=False),
        sa.Column("created", sa.Integer(), nullable=False),
        sa.Column("failed", sa.Integer(), nullable=False),
    )


def downgrade() -> None:
    op.drop_table("bitrix_deal_sync_state")
