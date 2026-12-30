from datetime import date, datetime
from typing import Any, Literal
from pydantic import BaseModel, ConfigDict, Field


# ==================== 教室资产 CRUD ====================
class ClassroomOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: int
    code: str
    suite_name: str
    room_position: str
    capacity: int
    has_multimedia: bool
    ac_status: str


class ClassroomCreate(BaseModel):
    code: str = Field(min_length=1, max_length=32)
    suite_name: str = Field(min_length=1, max_length=32)
    room_position: Literal["outer", "inner"] = "outer"
    capacity: int = Field(ge=1, le=100)
    has_multimedia: bool = False
    ac_status: Literal["normal", "broken"] = "normal"


class ClassroomUpdate(BaseModel):
    code: str | None = Field(default=None, min_length=1, max_length=32)
    suite_name: str | None = Field(default=None, min_length=1, max_length=32)
    room_position: Literal["outer", "inner"] | None = None
    capacity: int | None = Field(default=None, ge=1, le=100)
    has_multimedia: bool | None = None
    ac_status: Literal["normal", "broken"] | None = None


# ==================== 老师档案 CRUD ====================
class TeacherOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: int
    name: str
    subject: str
    tier: str
    payout_strategy: str
    payout_config: dict[str, Any]


class TeacherCreate(BaseModel):
    name: str = Field(min_length=1, max_length=64)
    subject: str = Field(min_length=1, max_length=32)
    tier: Literal["part_time", "pro"]
    payout_strategy: Literal["fixed_per_session", "headcount_tiered"]
    payout_config: dict[str, Any] = Field(default_factory=dict)


class TeacherUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=64)
    subject: str | None = Field(default=None, min_length=1, max_length=32)
    tier: Literal["part_time", "pro"] | None = None
    payout_strategy: Literal["fixed_per_session", "headcount_tiered"] | None = None
    payout_config: dict[str, Any] | None = None


# ==================== 学生档案 CRUD ====================
class StudentOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: int
    name: str
    grade_level: str
    parent_contact: str | None = None


class StudentCreate(BaseModel):
    name: str = Field(min_length=1, max_length=64)
    grade_level: str = Field(min_length=1, max_length=24)
    parent_contact: str | None = Field(default=None, max_length=64)


class StudentUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=64)
    grade_level: str | None = Field(default=None, min_length=1, max_length=24)
    parent_contact: str | None = Field(default=None, max_length=64)


# ==================== 排课、占用与 OR-Tools 批量求解 ====================
class ReservationCreate(BaseModel):
    classroom_id: int
    reserve_type: Literal["external_rental", "maintenance"]
    start_time: datetime
    end_time: datetime
    note: str | None = None


class SessionCreate(BaseModel):
    subject: str
    class_mode: Literal["one_on_one", "small_class"]
    teacher_id: int
    classroom_id: int
    start_time: datetime
    end_time: datetime
    student_ids: list[int] = Field(min_length=1)
    requires_multimedia: bool = False


class SessionCancelRequest(BaseModel):
    reason: str = "教务取消排课"


class ScheduleTaskInput(BaseModel):
    task_id: str | None = None
    subject: str
    class_mode: Literal["one_on_one", "small_class"] | None = None
    teacher_id: int
    student_ids: list[int] = Field(min_length=1)
    min_capacity: int | None = Field(default=None, ge=1)
    requires_multimedia: bool = False


class ScheduleOptimizeRequest(BaseModel):
    target_date: date
    tasks: list[ScheduleTaskInput] = Field(min_length=1)
    commit: bool = False
    create_draft: bool = False


# ==================== 考勤、插班与双边结算 ====================
class DropInCreate(BaseModel):
    student_id: int


class AttendanceEntry(BaseModel):
    student_id: int
    status: Literal["present", "late", "early_leave", "leave"]


class AttendanceSubmit(BaseModel):
    topic_taught: str
    entries: list[AttendanceEntry]
    caught_up_record_ids: list[int] = Field(default_factory=list)
    idempotency_key: str | None = None


class SettlementRequest(BaseModel):
    period_start: date
    period_end: date


# ==================== 应急调课与 Agent / HITL ====================
class DisruptionRequest(BaseModel):
    session_id: int
    reason: str
    preferred_period: Literal["morning", "afternoon", "evening", "any"] = "morning"
    target_date: date | None = None
    preferred_classroom_code: str | None = None
    preferred_teacher_name: str | None = None
    preferred_start_hour: int | None = Field(default=None, ge=8, le=19)
    preferred_end_hour: int | None = Field(default=None, ge=9, le=20)


class ChatRequest(BaseModel):
    message: str
    thread_id: str = "default"


class DraftDecision(BaseModel):
    selected_option_index: int = 0


class AgentResumeRequest(BaseModel):
    action: Literal["confirm", "reject"] = "confirm"
    draft_id: str | None = None
    selected_option_index: int = 0


class KnowledgeDocUpsert(BaseModel):
    doc_key: str = Field(..., min_length=2, max_length=64)
    title: str = Field(..., min_length=2, max_length=160)
    category: str = Field(default="policy", max_length=32)
    content_md: str = Field(..., min_length=10)


class KnowledgeSearchRequest(BaseModel):
    query: str = Field(..., min_length=1, max_length=300)
    top_k: int = Field(default=4, ge=1, le=10)
    mode: Literal["hybrid_rerank", "dense", "bm25"] = "hybrid_rerank"


class LoginRequest(BaseModel):
    username: str = Field(..., min_length=1, max_length=64)
    password: str = Field(..., min_length=1, max_length=128)


class CsvImportRequest(BaseModel):
    csv_text: str = Field(..., min_length=3, max_length=200000)
