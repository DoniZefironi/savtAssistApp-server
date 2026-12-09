"""Reserve an old QR link only for an active cabinet."""

import sqlalchemy as sa
from alembic import op

revision = "a6c34e9bd802"
down_revision = "d34691ab72f0"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.drop_index("ix_cabinets_legacy_qr_url", table_name="cabinets")
    op.create_index(
        "ix_cabinets_legacy_qr_url", "cabinets", ["legacy_qr_url"], unique=True,
        postgresql_where=sa.text("deleted_at IS NULL AND legacy_qr_url IS NOT NULL"),
    )


def downgrade() -> None:
    op.drop_index("ix_cabinets_legacy_qr_url", table_name="cabinets")
    op.create_index("ix_cabinets_legacy_qr_url", "cabinets", ["legacy_qr_url"], unique=True)
