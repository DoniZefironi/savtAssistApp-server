"""Разделить эмбеддинги Яндекса и AIAI.BY.

Revision ID: ea12f907b6a1
Revises: c5e2a9d7f163
"""

import sqlalchemy as sa

from alembic import op

revision = "ea12f907b6a1"
down_revision = "c5e2a9d7f163"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("embeddings", sa.Column(
        "index_model", sa.String(160), nullable=False, server_default="yandex:text-search",
    ))
    op.create_index("ix_embeddings_index_model", "embeddings", ["index_model"])
    op.execute("DROP INDEX IF EXISTS ix_embeddings_hnsw")
    op.execute(
        "CREATE INDEX ix_embeddings_hnsw_yandex ON embeddings USING hnsw "
        "(embedding vector_cosine_ops) WHERE index_model = 'yandex:text-search'"
    )
    op.execute(
        "CREATE INDEX ix_embeddings_hnsw_aiai ON embeddings USING hnsw "
        "(embedding vector_cosine_ops) WHERE index_model = 'aiai:text-embedding-3-small'"
    )


def downgrade() -> None:
    op.execute("DELETE FROM embeddings WHERE index_model <> 'yandex:text-search'")
    op.drop_index("ix_embeddings_hnsw_aiai", table_name="embeddings")
    op.drop_index("ix_embeddings_hnsw_yandex", table_name="embeddings")
    op.drop_index("ix_embeddings_index_model", table_name="embeddings")
    op.drop_column("embeddings", "index_model")
    op.execute(
        "CREATE INDEX ix_embeddings_hnsw ON embeddings USING hnsw (embedding vector_cosine_ops)"
    )
