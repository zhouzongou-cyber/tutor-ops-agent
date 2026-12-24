"""v2_composite_indexes_for_high_frequency_queries

Revision ID: 0003_v2_indexes_and_perf
Revises: 0002_v2_enterprise_upgrade
Create Date: 2026-12-24 17:00:00
"""
from typing import Sequence, Union

from alembic import op

revision: str = "0003_v2_indexes_and_perf"
down_revision: Union[str, None] = "0002_v2_enterprise_upgrade"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_index("ix_class_sessions_start_status", "class_sessions", ["start_time", "status"])
    op.create_index("ix_class_sessions_teacher_start", "class_sessions", ["teacher_id", "start_time"])
    op.create_index("ix_session_records_student_catchup", "session_records", ["student_id", "catchup_status"])
    op.create_index("ix_session_records_bill_id", "session_records", ["bill_id"])
    op.create_index("ix_agent_drafts_thread_status", "agent_action_drafts", ["thread_id", "status"])
    op.create_index("ix_audit_logs_created_at", "audit_logs", ["created_at"])


def downgrade() -> None:
    op.drop_index("ix_audit_logs_created_at", table_name="audit_logs")
    op.drop_index("ix_agent_drafts_thread_status", table_name="agent_action_drafts")
    op.drop_index("ix_session_records_bill_id", table_name="session_records")
    op.drop_index("ix_session_records_student_catchup", table_name="session_records")
    op.drop_index("ix_class_sessions_teacher_start", table_name="class_sessions")
    op.drop_index("ix_class_sessions_start_status", table_name="class_sessions")
