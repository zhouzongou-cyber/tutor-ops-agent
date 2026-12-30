"""v4_trace_ttft_spans

Revision ID: 0005_v4_trace_ttft_spans
Revises: 0004_v3_rag_mcp_persistence
Create Date: 2026-12-30 17:20:00
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "0005_v4_trace_ttft_spans"
down_revision: Union[str, None] = "0004_v3_rag_mcp_persistence"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("llm_call_logs", sa.Column("trace_id", sa.String(length=36), nullable=True))
    op.add_column("llm_call_logs", sa.Column("ttft_ms", sa.Integer(), nullable=True))
    op.add_column("llm_call_logs", sa.Column("estimated_cost_usd", sa.Numeric(10, 6), nullable=True))
    op.add_column("llm_call_logs", sa.Column("spans_json", sa.JSON(), nullable=True))
    op.create_index("ix_llm_call_logs_trace_id", "llm_call_logs", ["trace_id"])


def downgrade() -> None:
    op.drop_index("ix_llm_call_logs_trace_id", table_name="llm_call_logs")
    op.drop_column("llm_call_logs", "spans_json")
    op.drop_column("llm_call_logs", "estimated_cost_usd")
    op.drop_column("llm_call_logs", "ttft_ms")
    op.drop_column("llm_call_logs", "trace_id")
