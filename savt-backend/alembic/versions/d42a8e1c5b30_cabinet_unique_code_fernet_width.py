"""Widen cabinets.unique_code to VARCHAR(300) for Fernet-encrypted cabinet numbers."""

import sqlalchemy as sa
from alembic import op

revision = "d42a8e1c5b30"
down_revision = "c91d4f7b8e20"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.alter_column(
        "cabinets",
        "unique_code",
        existing_type=sa.String(length=32),
        type_=sa.String(length=300),
        existing_nullable=True,
    )


def downgrade() -> None:
    op.alter_column(
        "cabinets",
        "unique_code",
        existing_type=sa.String(length=300),
        type_=sa.String(length=32),
        existing_nullable=True,
    )
