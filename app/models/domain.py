from datetime import date, datetime
from decimal import Decimal
import uuid

from sqlalchemy import (
    Boolean,
    Date,
    DateTime,
    ForeignKey,
    Integer,
    JSON,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import ExcludeConstraint, Range, TSTZRANGE
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.database import Base


class Classroom(Base):
    """4套房 8教室资产表"""
    __tablename__ = "classrooms"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    code: Mapped[str] = mapped_column(String(32), unique=True, nullable=False)
    suite_name: Mapped[str] = mapped_column(String(32), nullable=False)
    room_position: Mapped[str] = mapped_column(String(16), nullable=False)  # outer | inner
    capacity: Mapped[int] = mapped_column(Integer, nullable=False)
    has_multimedia: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    ac_status: Mapped[str] = mapped_column(String(16), default="normal", nullable=False)  # normal | broken


class Teacher(Base):
    """老师表：区分兼职大学生(part_time)与专业初中老师(pro)"""
    __tablename__ = "teachers"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(64), nullable=False)
    subject: Mapped[str] = mapped_column(String(32), nullable=False)
    tier: Mapped[str] = mapped_column(String(24), nullable=False)  # part_time | pro
    payout_strategy: Mapped[str] = mapped_column(String(32), nullable=False)  # fixed_per_session | headcount_tiered
    payout_config: Mapped[dict] = mapped_column(JSON, default=dict, nullable=False)


class Student(Base):
    """学生基础表"""
    __tablename__ = "students"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(64), nullable=False)
    grade_level: Mapped[str] = mapped_column(String(24), nullable=False)
    parent_contact: Mapped[str | None] = mapped_column(String(64))


class ClassSession(Base):
    """排课课次表：一对一与小班统一抽象"""
    __tablename__ = "class_sessions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    subject: Mapped[str] = mapped_column(String(32), nullable=False)
    class_mode: Mapped[str] = mapped_column(String(16), nullable=False)  # one_on_one | small_class
    teacher_id: Mapped[int] = mapped_column(ForeignKey("teachers.id"), nullable=False)
    classroom_id: Mapped[int] = mapped_column(ForeignKey("classrooms.id"), nullable=False)
    start_time: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    end_time: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    requires_multimedia: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    status: Mapped[str] = mapped_column(String(16), default="scheduled", nullable=False)  # scheduled|completed|cancelled
    topic_taught: Mapped[str | None] = mapped_column(String(255))

    teacher_payout_snapshot: Mapped[Decimal] = mapped_column(Numeric(10, 2), default=Decimal("0.00"), nullable=False)
    payout_id: Mapped[int | None] = mapped_column(ForeignKey("teacher_payouts.id"))

    teacher: Mapped["Teacher"] = relationship()
    classroom: Mapped["Classroom"] = relationship()
    records: Mapped[list["SessionRecord"]] = relationship(
        back_populates="session",
        cascade="all, delete-orphan",
        foreign_keys="SessionRecord.session_id",
    )


class ClassroomReservation(Base):
    """统一教室资源占用表：上课、外部出租、空调维修全走此表防撞"""
    __tablename__ = "classroom_reservations"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    classroom_id: Mapped[int] = mapped_column(ForeignKey("classrooms.id"), nullable=False)
    reserve_type: Mapped[str] = mapped_column(String(24), nullable=False)  # session | external_rental | maintenance
    session_id: Mapped[int | None] = mapped_column(ForeignKey("class_sessions.id"))
    time_range: Mapped[Range[datetime]] = mapped_column(TSTZRANGE, nullable=False)
    status: Mapped[str] = mapped_column(String(16), default="active", nullable=False)  # active | released
    note: Mapped[str | None] = mapped_column(String(255))

    classroom: Mapped["Classroom"] = relationship()

    __table_args__ = (
        ExcludeConstraint(
            ("classroom_id", "="),
            ("time_range", "&&"),
            where=text("status = 'active'"),
            name="uq_classroom_reservation_no_overlap",
            using="gist",
        ),
    )


class SessionRecord(Base):
    """课次考勤、插班、动态计费与补进度追踪表"""
    __tablename__ = "session_records"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    session_id: Mapped[int] = mapped_column(ForeignKey("class_sessions.id"), nullable=False)
    student_id: Mapped[int] = mapped_column(ForeignKey("students.id"), nullable=False)
    enrollment_type: Mapped[str] = mapped_column(String(16), default="regular", nullable=False)  # regular | drop_in
    # pending | present | late | early_leave | leave
    attendance_status: Mapped[str] = mapped_column(String(16), default="pending", nullable=False)
    billable_amount: Mapped[Decimal] = mapped_column(Numeric(10, 2), default=Decimal("0.00"), nullable=False)

    missed_topic: Mapped[str | None] = mapped_column(String(255))
    catchup_status: Mapped[str] = mapped_column(String(16), default="none", nullable=False)  # none | pending | done
    caught_up_in_session_id: Mapped[int | None] = mapped_column(ForeignKey("class_sessions.id"))

    bill_id: Mapped[int | None] = mapped_column(ForeignKey("settlement_bills.id"))
    idempotency_key: Mapped[str | None] = mapped_column(String(64), unique=True)

    session: Mapped["ClassSession"] = relationship(back_populates="records", foreign_keys=[session_id])
    student: Mapped["Student"] = relationship()

    __table_args__ = (
        UniqueConstraint("session_id", "student_id", name="uq_session_student"),
    )


class SettlementBill(Base):
    """学生应收结算账单表"""
    __tablename__ = "settlement_bills"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    student_id: Mapped[int] = mapped_column(ForeignKey("students.id"), nullable=False)
    period_start: Mapped[date] = mapped_column(Date, nullable=False)
    period_end: Mapped[date] = mapped_column(Date, nullable=False)
    attended_count: Mapped[int] = mapped_column(Integer, nullable=False)
    leave_count: Mapped[int] = mapped_column(Integer, nullable=False)
    total_amount: Mapped[Decimal] = mapped_column(Numeric(10, 2), nullable=False)
    status: Mapped[str] = mapped_column(String(16), default="unpaid", nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class TeacherPayout(Base):
    """老师应付课酬结算单表"""
    __tablename__ = "teacher_payouts"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    teacher_id: Mapped[int] = mapped_column(ForeignKey("teachers.id"), nullable=False)
    period_start: Mapped[date] = mapped_column(Date, nullable=False)
    period_end: Mapped[date] = mapped_column(Date, nullable=False)
    session_count: Mapped[int] = mapped_column(Integer, nullable=False)
    total_payout: Mapped[Decimal] = mapped_column(Numeric(10, 2), nullable=False)
    status: Mapped[str] = mapped_column(String(16), default="unpaid", nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class AgentActionDraft(Base):
    """Agent 写操作草案表（Human-in-the-Loop 人工审批护栏）"""
    __tablename__ = "agent_action_drafts"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    action_type: Mapped[str] = mapped_column(String(32), nullable=False)
    summary: Mapped[str] = mapped_column(Text, nullable=False)
    payload_json: Mapped[dict] = mapped_column(JSON, nullable=False)
    validation_report_json: Mapped[dict] = mapped_column(JSON, nullable=False)
    status: Mapped[str] = mapped_column(String(16), default="pending", nullable=False)  # pending|confirmed|rejected
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
