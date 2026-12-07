"""Track warranty reminders per project and expiration date.

Revision ID: d34691ab72f0
Revises: f93bd6e1d3ac
"""

import sqlalchemy as sa
from alembic import op

revision = "d34691ab72f0"
down_revision = "f93bd6e1d3ac"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "project_warranty_notif_log",
        sa.Column("project_id", sa.Integer(), sa.ForeignKey("projects.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("ends_on", sa.Date(), primary_key=True),
        sa.Column("days_before", sa.Integer(), primary_key=True),
        sa.Column("sent_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
    )


def downgrade() -> None:
    op.drop_table("project_warranty_notif_log")
