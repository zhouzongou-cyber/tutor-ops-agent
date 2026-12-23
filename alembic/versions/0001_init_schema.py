"""init_schema_with_gist_exclusion

Revision ID: 0001_init_schema
Revises:
Create Date: 2026-12-23 20:00:00
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision: str = "0001_init_schema"
down_revision: Union[str, None] = None
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # 关键：GiST 排他约束支持 int4 等值匹配必须先开启 btree_gist 扩展
    op.execute("CREATE EXTENSION IF NOT EXISTS btree_gist;")

    op.create_table(
        "classrooms",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("code", sa.String(length=32), nullable=False, unique=True),
        sa.Column("suite_name", sa.String(length=32), nullable=False),
        sa.Column("room_position", sa.String(length=16), nullable=False),
        sa.Column("capacity", sa.Integer(), nullable=False),
        sa.Column("has_multimedia", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("ac_status", sa.String(length=16), nullable=False, server_default=sa.text("'normal'")),
    )

    op.create_table(
        "teachers",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("name", sa.String(length=64), nullable=False),
        sa.Column("subject", sa.String(length=32), nullable=False),
        sa.Column("tier", sa.String(length=24), nullable=False),
        sa.Column("payout_strategy", sa.String(length=32), nullable=False),
        sa.Column("payout_config", sa.JSON(), nullable=False),
    )

    op.create_table(
        "students",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("name", sa.String(length=64), nullable=False),
        sa.Column("grade_level", sa.String(length=24), nullable=False),
        sa.Column("parent_contact", sa.String(length=64), nullable=True),
    )

    op.create_table(
        "settlement_bills",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("student_id", sa.Integer(), sa.ForeignKey("students.id"), nullable=False),
        sa.Column("period_start", sa.Date(), nullable=False),
        sa.Column("period_end", sa.Date(), nullable=False),
        sa.Column("attended_count", sa.Integer(), nullable=False),
        sa.Column("leave_count", sa.Integer(), nullable=False),
        sa.Column("total_amount", sa.Numeric(10, 2), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False, server_default=sa.text("'unpaid'")),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()")),
    )

    op.create_table(
        "teacher_payouts",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("teacher_id", sa.Integer(), sa.ForeignKey("teachers.id"), nullable=False),
        sa.Column("period_start", sa.Date(), nullable=False),
        sa.Column("period_end", sa.Date(), nullable=False),
        sa.Column("session_count", sa.Integer(), nullable=False),
        sa.Column("total_payout", sa.Numeric(10, 2), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False, server_default=sa.text("'unpaid'")),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()")),
    )

    op.create_table(
        "class_sessions",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("subject", sa.String(length=32), nullable=False),
        sa.Column("class_mode", sa.String(length=16), nullable=False),
        sa.Column("teacher_id", sa.Integer(), sa.ForeignKey("teachers.id"), nullable=False),
        sa.Column("classroom_id", sa.Integer(), sa.ForeignKey("classrooms.id"), nullable=False),
        sa.Column("start_time", sa.DateTime(timezone=True), nullable=False),
        sa.Column("end_time", sa.DateTime(timezone=True), nullable=False),
        sa.Column("requires_multimedia", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("status", sa.String(length=16), nullable=False, server_default=sa.text("'scheduled'")),
        sa.Column("topic_taught", sa.String(length=255), nullable=True),
        sa.Column("teacher_payout_snapshot", sa.Numeric(10, 2), nullable=False, server_default=sa.text("0.00")),
        sa.Column("payout_id", sa.Integer(), sa.ForeignKey("teacher_payouts.id"), nullable=True),
    )

    op.create_table(
        "classroom_reservations",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("classroom_id", sa.Integer(), sa.ForeignKey("classrooms.id"), nullable=False),
        sa.Column("reserve_type", sa.String(length=24), nullable=False),
        sa.Column("session_id", sa.Integer(), sa.ForeignKey("class_sessions.id"), nullable=True),
        sa.Column("time_range", postgresql.TSTZRANGE(), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False, server_default=sa.text("'active'")),
        sa.Column("note", sa.String(length=255), nullable=True),
        postgresql.ExcludeConstraint(
            ("classroom_id", "="),
            ("time_range", "&&"),
            where=sa.text("status = 'active'"),
            name="uq_classroom_reservation_no_overlap",
            using="gist",
        ),
    )

    op.create_table(
        "session_records",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("session_id", sa.Integer(), sa.ForeignKey("class_sessions.id"), nullable=False),
        sa.Column("student_id", sa.Integer(), sa.ForeignKey("students.id"), nullable=False),
        sa.Column("enrollment_type", sa.String(length=16), nullable=False, server_default=sa.text("'regular'")),
        sa.Column("attendance_status", sa.String(length=16), nullable=False, server_default=sa.text("'pending'")),
        sa.Column("billable_amount", sa.Numeric(10, 2), nullable=False, server_default=sa.text("0.00")),
        sa.Column("missed_topic", sa.String(length=255), nullable=True),
        sa.Column("catchup_status", sa.String(length=16), nullable=False, server_default=sa.text("'none'")),
        sa.Column("caught_up_in_session_id", sa.Integer(), sa.ForeignKey("class_sessions.id"), nullable=True),
        sa.Column("bill_id", sa.Integer(), sa.ForeignKey("settlement_bills.id"), nullable=True),
        sa.Column("idempotency_key", sa.String(length=64), nullable=True, unique=True),
        sa.UniqueConstraint("session_id", "student_id", name="uq_session_student"),
    )

    op.create_table(
        "agent_action_drafts",
        sa.Column("id", sa.String(length=36), primary_key=True),
        sa.Column("action_type", sa.String(length=32), nullable=False),
        sa.Column("summary", sa.Text(), nullable=False),
        sa.Column("payload_json", sa.JSON(), nullable=False),
        sa.Column("validation_report_json", sa.JSON(), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False, server_default=sa.text("'pending'")),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()")),
    )


def downgrade() -> None:
    op.drop_table("agent_action_drafts")
    op.drop_table("session_records")
    op.drop_table("classroom_reservations")
    op.drop_table("class_sessions")
    op.drop_table("teacher_payouts")
    op.drop_table("settlement_bills")
    op.drop_table("students")
    op.drop_table("teachers")
    op.drop_table("classrooms")
