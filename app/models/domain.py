from datetime import date, datetime
from decimal import Decimal
import uuid

from sqlalchemy import (
    Boolean,
    Date,
    DateTime,
    ForeignKey,
    Index,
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
    """套房教室资产表（默认 4套房 8教室，支持动态增删改）"""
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
    rounding_variance: Mapped[Decimal] = mapped_column(
        Numeric(10, 2),
        default=Decimal("0.00"),
        server_default=text("0.00"),
        nullable=False,
    )
    payout_id: Mapped[int | None] = mapped_column(ForeignKey("teacher_payouts.id"))

    teacher: Mapped["Teacher"] = relationship()
    classroom: Mapped["Classroom"] = relationship()
    records: Mapped[list["SessionRecord"]] = relationship(
        back_populates="session",
        cascade="all, delete-orphan",
        foreign_keys="SessionRecord.session_id",
    )

    __table_args__ = (
        Index("ix_class_sessions_start_status", "start_time", "status"),
        Index("ix_class_sessions_teacher_start", "teacher_id", "start_time"),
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


class PersonReservation(Base):
    """
    老师与学生时间区间占用表：
    通过 PostgreSQL btree_gist + TSTZRANGE 半开区间排他约束，在数据库内核层杜绝同一老师或同一学生并发分身排课（含临时插班与调课）。
    """
    __tablename__ = "person_reservations"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    person_type: Mapped[str] = mapped_column(String(16), nullable=False)  # teacher | student
    person_id: Mapped[int] = mapped_column(Integer, nullable=False)
    session_id: Mapped[int | None] = mapped_column(ForeignKey("class_sessions.id"))
    time_range: Mapped[Range[datetime]] = mapped_column(TSTZRANGE, nullable=False)
    status: Mapped[str] = mapped_column(String(16), default="active", nullable=False)  # active | released
    note: Mapped[str | None] = mapped_column(String(255))

    __table_args__ = (
        ExcludeConstraint(
            ("person_type", "="),
            ("person_id", "="),
            ("time_range", "&&"),
            where=text("status = 'active'"),
            name="uq_person_reservation_no_overlap",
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

    session: Mapped["ClassSession"] = relationship(back_populates="records", foreign_keys=[session_id])
    student: Mapped["Student"] = relationship()

    __table_args__ = (
        UniqueConstraint("session_id", "student_id", name="uq_session_student"),
        Index("ix_session_records_student_catchup", "student_id", "catchup_status"),
        Index("ix_session_records_bill_id", "bill_id"),
    )


class SettlementBill(Base):
    """学生应收结算账单表（status: unpaid | paid | void）"""
    __tablename__ = "settlement_bills"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    student_id: Mapped[int] = mapped_column(ForeignKey("students.id"), nullable=False)
    period_start: Mapped[date] = mapped_column(Date, nullable=False)
    period_end: Mapped[date] = mapped_column(Date, nullable=False)
    attended_count: Mapped[int] = mapped_column(Integer, nullable=False)
    leave_count: Mapped[int] = mapped_column(Integer, nullable=False)
    total_amount: Mapped[Decimal] = mapped_column(Numeric(10, 2), nullable=False)
    status: Mapped[str] = mapped_column(String(16), default="unpaid", nullable=False)  # unpaid | paid | void
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    student: Mapped["Student"] = relationship()


class TeacherPayout(Base):
    """老师应付课酬结算单表（status: unpaid | paid | void）"""
    __tablename__ = "teacher_payouts"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    teacher_id: Mapped[int] = mapped_column(ForeignKey("teachers.id"), nullable=False)
    period_start: Mapped[date] = mapped_column(Date, nullable=False)
    period_end: Mapped[date] = mapped_column(Date, nullable=False)
    session_count: Mapped[int] = mapped_column(Integer, nullable=False)
    total_payout: Mapped[Decimal] = mapped_column(Numeric(10, 2), nullable=False)
    status: Mapped[str] = mapped_column(String(16), default="unpaid", nullable=False)  # unpaid | paid | void
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    teacher: Mapped["Teacher"] = relationship()


class IdempotencyRecord(Base):
    """独立请求幂等记录表：解耦业务明细表，保障高并发重试不重入"""
    __tablename__ = "idempotency_records"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    idempotency_key: Mapped[str] = mapped_column(String(128), unique=True, nullable=False)
    operation: Mapped[str] = mapped_column(String(64), nullable=False)
    resource_type: Mapped[str | None] = mapped_column(String(32))
    resource_id: Mapped[str | None] = mapped_column(String(64))
    response_json: Mapped[dict] = mapped_column(JSON, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class AgentActionDraft(Base):
    """Agent 写操作草案表（Human-in-the-Loop 人工审批护栏）"""
    __tablename__ = "agent_action_drafts"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    thread_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    action_type: Mapped[str] = mapped_column(String(32), nullable=False)
    summary: Mapped[str] = mapped_column(Text, nullable=False)
    payload_json: Mapped[dict] = mapped_column(JSON, nullable=False)
    validation_report_json: Mapped[dict] = mapped_column(JSON, nullable=False)
    status: Mapped[str] = mapped_column(String(16), default="pending", nullable=False)  # pending|confirmed|rejected
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    __table_args__ = (
        Index("ix_agent_drafts_thread_status", "thread_id", "status"),
    )


class AgentMessage(Base):
    """Agent 多轮对话记忆持久化表（按 thread_id 隔离上下文）"""
    __tablename__ = "agent_messages"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    thread_id: Mapped[str] = mapped_column(String(64), nullable=False)
    role: Mapped[str] = mapped_column(String(16), nullable=False)  # user | assistant | tool | system
    content: Mapped[str] = mapped_column(Text, default="", nullable=False)
    tool_calls_json: Mapped[list | dict | None] = mapped_column(JSON, nullable=True)
    tool_call_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    draft_ids_json: Mapped[list | None] = mapped_column(JSON, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    __table_args__ = (
        Index("ix_agent_messages_thread_id_id", "thread_id", "id"),
    )


class AuditLog(Base):
    """关键操作审计日志表（排课、财务结算/红冲、草案审批、基础资料变更、越权拦截）"""
    __tablename__ = "audit_logs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    actor_role: Mapped[str] = mapped_column(String(24), nullable=False)
    actor_name: Mapped[str | None] = mapped_column(String(64))
    action: Mapped[str] = mapped_column(String(64), nullable=False)
    resource_type: Mapped[str] = mapped_column(String(32), nullable=False)
    resource_id: Mapped[str | None] = mapped_column(String(64))
    summary: Mapped[str] = mapped_column(String(255), nullable=False)
    detail_json: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    __table_args__ = (
        Index("ix_audit_logs_created_at", "created_at"),
    )


class LLMCallLog(Base):
    """Agent LLM 调用可观测性日志表（Trace ID、TTFT 首字延迟、成本、嵌套 Span 与专家路由追踪）"""
    __tablename__ = "llm_call_logs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    trace_id: Mapped[str | None] = mapped_column(String(36), nullable=True, index=True)
    thread_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    model: Mapped[str] = mapped_column(String(64), nullable=False)
    agent_role: Mapped[str | None] = mapped_column(String(32), nullable=True)
    latency_ms: Mapped[int] = mapped_column(Integer, nullable=False)
    ttft_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    prompt_tokens: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    completion_tokens: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    total_tokens: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    estimated_cost_usd: Mapped[Decimal | None] = mapped_column(Numeric(10, 6), nullable=True)
    tool_calls_json: Mapped[list] = mapped_column(JSON, default=list, nullable=False)
    spans_json: Mapped[list | None] = mapped_column(JSON, nullable=True)
    status: Mapped[str] = mapped_column(String(16), default="success", nullable=False)  # success | error
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class KnowledgeDocument(Base):
    """V3 RAG 制度知识库文档表（存储机构请假/退费/课酬/外租/排课 SOP 原文）"""
    __tablename__ = "knowledge_documents"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    doc_key: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    title: Mapped[str] = mapped_column(String(160), nullable=False)
    category: Mapped[str] = mapped_column(String(32), default="policy", nullable=False)
    content_md: Mapped[str] = mapped_column(Text, nullable=False)
    chunk_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )

    chunks: Mapped[list["KnowledgeChunk"]] = relationship(
        back_populates="document",
        cascade="all, delete-orphan",
        order_by="KnowledgeChunk.chunk_index",
    )


class KnowledgeChunk(Base):
    """V3 RAG 切片与稠密向量存储表（支撑混合检索：Dense 向量余弦相似度 + BM25 + RRF + 重排）"""
    __tablename__ = "knowledge_chunks"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    document_id: Mapped[int] = mapped_column(
        ForeignKey("knowledge_documents.id", ondelete="CASCADE"), nullable=False
    )
    chunk_index: Mapped[int] = mapped_column(Integer, nullable=False)
    section_title: Mapped[str] = mapped_column(String(160), default="", nullable=False)
    content: Mapped[str] = mapped_column(Text, nullable=False)
    token_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    embedding_json: Mapped[list] = mapped_column(JSON, default=list, nullable=False)

    document: Mapped["KnowledgeDocument"] = relationship(back_populates="chunks")

    __table_args__ = (
        Index("ix_knowledge_chunks_doc_idx", "document_id", "chunk_index"),
    )


class LangGraphCheckpoint(Base):
    """V3 LangGraph 生产级 PostgreSQL 持久化检查点表（替代单机 MemorySaver，支持跨重启恢复 interrupt）"""
    __tablename__ = "langgraph_checkpoints"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    thread_id: Mapped[str] = mapped_column(String(64), nullable=False)
    checkpoint_ns: Mapped[str] = mapped_column(String(128), default="", nullable=False)
    checkpoint_id: Mapped[str] = mapped_column(String(64), nullable=False)
    parent_checkpoint_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    serializer_type: Mapped[str] = mapped_column(String(32), default="msgpack", nullable=False)
    checkpoint_b64: Mapped[str] = mapped_column(Text, nullable=False)
    metadata_b64: Mapped[str] = mapped_column(Text, nullable=False)
    writes_json: Mapped[list] = mapped_column(JSON, default=list, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )

    __table_args__ = (
        UniqueConstraint("thread_id", "checkpoint_ns", "checkpoint_id", name="uq_lg_checkpoint_key"),
        Index("ix_lg_checkpoints_thread_ns_id", "thread_id", "checkpoint_ns", "checkpoint_id"),
    )
