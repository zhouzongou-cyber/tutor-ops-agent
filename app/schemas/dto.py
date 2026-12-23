from datetime import date, datetime
from decimal import Decimal
from typing import Literal
from pydantic import BaseModel, ConfigDict, Field


class ClassroomOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: int
    code: str
    suite_name: str
    room_position: str
    capacity: int
    has_multimedia: bool
    ac_status: str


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


class DisruptionRequest(BaseModel):
    session_id: int
    reason: str
    preferred_period: Literal["morning", "afternoon", "evening", "any"] = "morning"
    target_date: date | None = None


class ChatRequest(BaseModel):
    message: str
    thread_id: str = "default"


class DraftDecision(BaseModel):
    selected_option_index: int = 0
