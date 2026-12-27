"""v3_rag_knowledge_and_postgres_checkpointer

Revision ID: 0004_v3_rag_mcp_persistence
Revises: 0003_v2_indexes_and_perf
Create Date: 2026-12-27 16:30:00
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "0004_v3_rag_mcp_persistence"
down_revision: Union[str, None] = "0003_v2_indexes_and_perf"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("llm_call_logs", sa.Column("agent_role", sa.String(length=32), nullable=True))

    op.create_table(
        "knowledge_documents",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("doc_key", sa.String(length=64), nullable=False, unique=True),
        sa.Column("title", sa.String(length=160), nullable=False),
        sa.Column("category", sa.String(length=32), nullable=False, server_default="policy"),
        sa.Column("content_md", sa.Text(), nullable=False),
        sa.Column("chunk_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
    )

    op.create_table(
        "knowledge_chunks",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column(
            "document_id",
            sa.Integer(),
            sa.ForeignKey("knowledge_documents.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("chunk_index", sa.Integer(), nullable=False),
        sa.Column("section_title", sa.String(length=160), nullable=False, server_default=""),
        sa.Column("content", sa.Text(), nullable=False),
        sa.Column("token_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("embedding_json", sa.JSON(), nullable=False),
    )
    op.create_index("ix_knowledge_chunks_doc_idx", "knowledge_chunks", ["document_id", "chunk_index"])

    op.create_table(
        "langgraph_checkpoints",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("thread_id", sa.String(length=64), nullable=False),
        sa.Column("checkpoint_ns", sa.String(length=128), nullable=False, server_default=""),
        sa.Column("checkpoint_id", sa.String(length=64), nullable=False),
        sa.Column("parent_checkpoint_id", sa.String(length=64), nullable=True),
        sa.Column("serializer_type", sa.String(length=32), nullable=False, server_default="msgpack"),
        sa.Column("checkpoint_b64", sa.Text(), nullable=False),
        sa.Column("metadata_b64", sa.Text(), nullable=False),
        sa.Column("writes_json", sa.JSON(), nullable=False),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.UniqueConstraint("thread_id", "checkpoint_ns", "checkpoint_id", name="uq_lg_checkpoint_key"),
    )
    op.create_index(
        "ix_lg_checkpoints_thread_ns_id",
        "langgraph_checkpoints",
        ["thread_id", "checkpoint_ns", "checkpoint_id"],
    )


def downgrade() -> None:
    op.drop_index("ix_lg_checkpoints_thread_ns_id", table_name="langgraph_checkpoints")
    op.drop_table("langgraph_checkpoints")
    op.drop_index("ix_knowledge_chunks_doc_idx", table_name="knowledge_chunks")
    op.drop_table("knowledge_chunks")
    op.drop_table("knowledge_documents")
    op.drop_column("llm_call_logs", "agent_role")
