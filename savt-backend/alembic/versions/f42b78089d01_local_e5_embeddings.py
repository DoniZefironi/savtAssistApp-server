"""Хранить локальные 384-мерные векторы E5 рядом с облачными.

Revision ID: f42b78089d01
Revises: ea12f907b6a1
"""

import sqlalchemy as sa
from alembic import op
from pgvector.sqlalchemy import Vector

revision = "f42b78089d01"
down_revision = "ea12f907b6a1"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("embeddings", sa.Column("embedding_e5", Vector(384)))
    op.alter_column("embeddings", "embedding", existing_type=Vector(256), nullable=True)
    op.create_check_constraint(
        "ck_embeddings_vector_model", "embeddings",
        "(index_model = 'local:intfloat/multilingual-e5-small' "
        "AND embedding_e5 IS NOT NULL AND embedding IS NULL) OR "
        "(index_model <> 'local:intfloat/multilingual-e5-small' "
        "AND embedding_e5 IS NULL AND embedding IS NOT NULL)",
    )
    op.execute(
        "CREATE INDEX ix_embeddings_hnsw_e5 ON embeddings USING hnsw "
        "(embedding_e5 vector_cosine_ops) "
        "WHERE index_model = 'local:intfloat/multilingual-e5-small'"
    )


def downgrade() -> None:
    op.execute("DELETE FROM embeddings WHERE index_model = 'local:intfloat/multilingual-e5-small'")
    op.drop_index("ix_embeddings_hnsw_e5", table_name="embeddings")
    op.drop_constraint("ck_embeddings_vector_model", "embeddings", type_="check")
    op.alter_column("embeddings", "embedding", existing_type=Vector(256), nullable=False)
    op.drop_column("embeddings", "embedding_e5")
