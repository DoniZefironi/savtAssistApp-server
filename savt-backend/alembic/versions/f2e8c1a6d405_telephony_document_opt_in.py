"""Add per-document opt-in for telephone answers."""

import sqlalchemy as sa
from alembic import op

revision = "f2e8c1a6d405"
down_revision = "c24913de577f"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "documents",
        sa.Column("allow_telephony_answers", sa.Boolean(), server_default=sa.false(), nullable=False),
    )


def downgrade() -> None:
    op.drop_column("documents", "allow_telephony_answers")
