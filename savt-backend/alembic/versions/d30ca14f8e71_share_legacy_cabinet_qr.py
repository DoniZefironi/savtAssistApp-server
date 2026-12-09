"""Allow one legacy QR link to identify several cabinets."""

import sqlalchemy as sa
from alembic import op

revision = "d30ca14f8e71"
down_revision = "a6c34e9bd802"
branch_labels = None
depends_on = None


def _replace_index(*, unique: bool) -> None:
    op.drop_index("ix_cabinets_legacy_qr_url", table_name="cabinets")
    op.create_index(
        "ix_cabinets_legacy_qr_url", "cabinets", ["legacy_qr_url"], unique=unique,
        postgresql_where=sa.text("deleted_at IS NULL AND legacy_qr_url IS NOT NULL"),
    )


def upgrade() -> None:
    _replace_index(unique=False)


def downgrade() -> None:
    _replace_index(unique=True)
