"""v2_enterprise_upgrade_person_gist_financial_agent_observability

Revision ID: 0002_v2_enterprise_upgrade
Revises: 0001_init_schema
Create Date: 2026-12-23 23:00:00
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision: str = "0002_v2_enterprise_upgrade"
down_revision: Union[str, None] = "0001_init_schema"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute("CREATE EXTENSION IF NOT EXISTS btree_gist;")

    # 1. class_sessions 增加 rounding_variance 显式记录专业老师小班均摊 1 分钱尾差
    op.add_column(
        "class_sessions",
        sa.Column("rounding_variance", sa.Numeric(10, 2), nullable=False, server_default=sa.text("0.00")),
    )

    # 2. agent_action_drafts 增加 thread_id 关联多轮会话与 LangGraph 检查点
    op.add_column(
        "agent_action_drafts",
        sa.Column("thread_id", sa.String(length=64), nullable=True),
    )

    # 3. 独立幂等表 idempotency_records，平滑迁移 V1 挂载在 session_records 上的幂等键并解耦旧列
    op.create_table(
        "idempotency_records",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("idempotency_key", sa.String(length=128), nullable=False, unique=True),
        sa.Column("operation", sa.String(length=64), nullable=False),
        sa.Column("resource_type", sa.String(length=32), nullable=True),
        sa.Column("resource_id", sa.String(length=64), nullable=True),
        sa.Column("response_json", sa.JSON(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()")),
    )

    op.execute(
        """
        INSERT INTO idempotency_records (idempotency_key, operation, resource_type, resource_id, response_json)
        SELECT
            idempotency_key,
            'submit_attendance',
            'class_session',
            CAST(session_id AS VARCHAR),
            json_build_object('status', 'idempotent_replay', 'session_id', session_id)
        FROM session_records
        WHERE idempotency_key IS NOT NULL
        ON CONFLICT (idempotency_key) DO NOTHING;
        """
    )
    op.drop_column("session_records", "idempotency_key")

    # 4. 师生时间区间排他约束表 person_reservations（btree_gist + TSTZRANGE 半开区间）
    op.create_table(
        "person_reservations",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("person_type", sa.String(length=16), nullable=False),
        sa.Column("person_id", sa.Integer(), nullable=False),
        sa.Column("session_id", sa.Integer(), sa.ForeignKey("class_sessions.id"), nullable=True),
        sa.Column("time_range", postgresql.TSTZRANGE(), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False, server_default=sa.text("'active'")),
        sa.Column("note", sa.String(length=255), nullable=True),
        postgresql.ExcludeConstraint(
            ("person_type", "="),
            ("person_id", "="),
            ("time_range", "&&"),
            where=sa.text("status = 'active'"),
            name="uq_person_reservation_no_overlap",
            using="gist",
        ),
    )

    # 安全回填已有 V1 排课中的老师与非请假学生时间占用，确保旧数据即刻受 GiST 锁保护
    op.execute(
        """
        INSERT INTO person_reservations (person_type, person_id, session_id, time_range, status, note)
        SELECT
            'teacher',
            cs.teacher_id,
            cs.id,
            tstzrange(cs.start_time, cs.end_time, '[)'),
            'active',
            cs.subject
        FROM class_sessions cs
        WHERE cs.status != 'cancelled'
          AND cs.start_time < cs.end_time
          AND NOT EXISTS (
              SELECT 1 FROM class_sessions cs2
              WHERE cs2.id < cs.id
                AND cs2.teacher_id = cs.teacher_id
                AND cs2.status != 'cancelled'
                AND cs2.start_time < cs2.end_time
                AND tstzrange(cs2.start_time, cs2.end_time, '[)') && tstzrange(cs.start_time, cs.end_time, '[)')
          );
        """
    )
    op.execute(
        """
        INSERT INTO person_reservations (person_type, person_id, session_id, time_range, status, note)
        SELECT
            'student',
            sr.student_id,
            cs.id,
            tstzrange(cs.start_time, cs.end_time, '[)'),
            'active',
            cs.subject
        FROM session_records sr
        JOIN class_sessions cs ON cs.id = sr.session_id
        WHERE cs.status != 'cancelled'
          AND sr.attendance_status != 'leave'
          AND cs.start_time < cs.end_time
          AND NOT EXISTS (
              SELECT 1
              FROM session_records sr2
              JOIN class_sessions cs2 ON cs2.id = sr2.session_id
              WHERE sr2.id < sr.id
                AND sr2.student_id = sr.student_id
                AND cs2.status != 'cancelled'
                AND sr2.attendance_status != 'leave'
                AND cs2.start_time < cs2.end_time
                AND tstzrange(cs2.start_time, cs2.end_time, '[)') && tstzrange(cs.start_time, cs.end_time, '[)')
          );
        """
    )

    # 5. Agent 多轮会话记忆表 agent_messages
    op.create_table(
        "agent_messages",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("thread_id", sa.String(length=64), nullable=False),
        sa.Column("role", sa.String(length=16), nullable=False),
        sa.Column("content", sa.Text(), nullable=False, server_default=sa.text("''")),
        sa.Column("tool_calls_json", sa.JSON(), nullable=True),
        sa.Column("tool_call_id", sa.String(length=64), nullable=True),
        sa.Column("draft_ids_json", sa.JSON(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()")),
    )
    op.create_index("ix_agent_messages_thread_id_id", "agent_messages", ["thread_id", "id"])

    # 6. 操作审计日志表 audit_logs
    op.create_table(
        "audit_logs",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("actor_role", sa.String(length=24), nullable=False),
        sa.Column("actor_name", sa.String(length=64), nullable=True),
        sa.Column("action", sa.String(length=64), nullable=False),
        sa.Column("resource_type", sa.String(length=32), nullable=False),
        sa.Column("resource_id", sa.String(length=64), nullable=True),
        sa.Column("summary", sa.String(length=255), nullable=False),
        sa.Column("detail_json", sa.JSON(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()")),
    )

    # 7. LLM 可观测性日志表 llm_call_logs
    op.create_table(
        "llm_call_logs",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("thread_id", sa.String(length=64), nullable=False),
        sa.Column("model", sa.String(length=64), nullable=False),
        sa.Column("latency_ms", sa.Integer(), nullable=False),
        sa.Column("prompt_tokens", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("completion_tokens", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("total_tokens", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("tool_calls_json", sa.JSON(), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False, server_default=sa.text("'success'")),
        sa.Column("error_message", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()")),
    )
    op.create_index("ix_llm_call_logs_thread_id", "llm_call_logs", ["thread_id"])


def downgrade() -> None:
    op.drop_index("ix_llm_call_logs_thread_id", table_name="llm_call_logs")
    op.drop_table("llm_call_logs")
    op.drop_table("audit_logs")
    op.drop_index("ix_agent_messages_thread_id_id", table_name="agent_messages")
    op.drop_table("agent_messages")
    op.drop_table("person_reservations")

    op.add_column(
        "session_records",
        sa.Column("idempotency_key", sa.String(length=64), nullable=True, unique=True),
    )
    op.drop_table("idempotency_records")
    op.drop_column("agent_action_drafts", "thread_id")
    op.drop_column("class_sessions", "rounding_variance")
