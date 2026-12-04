"""Поддержка старых QR со ссылками на папки Google Drive.

Revision ID: f93bd6e1d3ac
Revises: f42b78089d01
"""

import sqlalchemy as sa
from alembic import op

revision = "f93bd6e1d3ac"
down_revision = "f42b78089d01"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("cabinets", sa.Column("legacy_qr_url", sa.String(length=200), nullable=True))
    op.create_index(op.f("ix_cabinets_legacy_qr_url"), "cabinets", ["legacy_qr_url"], unique=True)


def downgrade() -> None:
    op.drop_index(op.f("ix_cabinets_legacy_qr_url"), table_name="cabinets")
    op.drop_column("cabinets", "legacy_qr_url")
