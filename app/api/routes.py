from datetime import date, datetime
from fastapi import APIRouter, Depends, Query
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.exceptions import ClassroomConflictError, ResourceNotFoundError, ValidationError
from app.models.domain import (
    AgentActionDraft,
    ClassSession,
    Classroom,
    SessionRecord,
    Student,
    Teacher,
)
from app.schemas.dto import (
    AttendanceSubmit,
    ChatRequest,
    ClassroomOut,
    DisruptionRequest,
    DraftDecision,
    DropInCreate,
    ReservationCreate,
    SessionCreate,
    SettlementRequest,
)
from app.services.attendance_service import (
    enroll_drop_in_student,
    get_pending_catchups_for_session,
    submit_session_attendance,
)
from app.services.billing_service import (
    generate_student_settlement_bill,
    generate_teacher_payout,
    get_student_billing_preview,
)
from app.services.disruption_service import (
    commit_action_draft,
    create_action_draft,
    generate_reschedule_options,
)
from app.services.reservation_service import (
    create_reservation,
    find_available_classrooms,
    get_daily_classroom_timeline,
    set_classroom_ac_status,
)
from app.services.scheduling_solver import validate_meal_and_operating_hours

router = APIRouter(prefix="/api/v1", tags=["tutor-ops"])


@router.get("/classrooms", response_model=list[ClassroomOut])
def list_classrooms(db: Session = Depends(get_db)):
    return list(db.scalars(select(Classroom).order_by(Classroom.suite_name, Classroom.code)).all())


@router.get("/classrooms/timeline")
def daily_timeline(target_date: date = Query(default_factory=date.today), db: Session = Depends(get_db)):
    return {"date": str(target_date), "classrooms": get_daily_classroom_timeline(db, target_date)}


@router.get("/classrooms/available", response_model=list[ClassroomOut])
def query_available_classrooms(
    start_time: datetime,
    end_time: datetime,
    min_capacity: int = 1,
    requires_multimedia: bool = False,
    db: Session = Depends(get_db),
):
    return find_available_classrooms(
        db, start_time, end_time, min_capacity=min_capacity, requires_multimedia=requires_multimedia
    )


@router.patch("/classrooms/{classroom_code}/ac-status", response_model=ClassroomOut)
def update_ac_status(classroom_code: str, ac_status: str, db: Session = Depends(get_db)):
    return set_classroom_ac_status(db, classroom_code, ac_status)


@router.post("/reservations")
def create_external_or_maintenance_reservation(payload: ReservationCreate, db: Session = Depends(get_db)):
    res = create_reservation(
        db,
        classroom_id=payload.classroom_id,
        reserve_type=payload.reserve_type,
        start_time=payload.start_time,
        end_time=payload.end_time,
        note=payload.note,
    )
    return {"id": res.id, "status": res.status, "reserve_type": res.reserve_type}


@router.post("/sessions")
def create_class_session(payload: SessionCreate, db: Session = Depends(get_db)):
    validate_meal_and_operating_hours(payload.start_time, payload.end_time)

    teacher = db.get(Teacher, payload.teacher_id)
    classroom = db.get(Classroom, payload.classroom_id)
    if not teacher or not classroom:
        raise ResourceNotFoundError("老师或教室不存在")
    if len(payload.student_ids) > classroom.capacity:
        raise ClassroomConflictError(f"教室 {classroom.code} 容量 {classroom.capacity} 不足")
    if payload.requires_multimedia and not classroom.has_multimedia:
        raise ValidationError(f"教室 {classroom.code} 没有多媒体投屏设备")

    # 校验老师时间冲突
    teacher_conflict = db.scalar(
        select(ClassSession).where(
            ClassSession.teacher_id == payload.teacher_id,
            ClassSession.status != "cancelled",
            ClassSession.start_time < payload.end_time,
            ClassSession.end_time > payload.start_time,
        )
    )
    if teacher_conflict:
        raise ClassroomConflictError(f"老师 {teacher.name} 在该时段已有课次 ID={teacher_conflict.id}")

    session = ClassSession(
        subject=payload.subject,
        class_mode=payload.class_mode,
        teacher_id=payload.teacher_id,
        classroom_id=payload.classroom_id,
        start_time=payload.start_time,
        end_time=payload.end_time,
        requires_multimedia=payload.requires_multimedia,
    )
    db.add(session)
    db.flush()

    # PG GiST ExcludeConstraint 兜底防教室并发撞车
    create_reservation(
        db,
        classroom_id=payload.classroom_id,
        reserve_type="session",
        start_time=payload.start_time,
        end_time=payload.end_time,
        session_id=session.id,
        note=f"{payload.subject} ({teacher.name})",
        auto_commit=False,
    )

    for sid in payload.student_ids:
        db.add(SessionRecord(session_id=session.id, student_id=sid, enrollment_type="regular"))

    db.commit()
    db.refresh(session)
    return {"session_id": session.id, "classroom": classroom.code, "teacher": teacher.name}


@router.post("/sessions/{session_id}/drop-in")
def add_drop_in_student(session_id: int, payload: DropInCreate, db: Session = Depends(get_db)):
    rec = enroll_drop_in_student(db, session_id, payload.student_id)
    return {"record_id": rec.id, "enrollment_type": rec.enrollment_type}


@router.post("/sessions/{session_id}/attendance")
def submit_attendance(session_id: int, payload: AttendanceSubmit, db: Session = Depends(get_db)):
    return submit_session_attendance(
        db,
        session_id=session_id,
        topic_taught=payload.topic_taught,
        entries=[e.model_dump() for e in payload.entries],
        caught_up_record_ids=payload.caught_up_record_ids,
        idempotency_key=payload.idempotency_key,
    )


@router.get("/sessions/{session_id}/pending-catchups")
def list_pending_catchups(session_id: int, db: Session = Depends(get_db)):
    return {"session_id": session_id, "pending_catchups": get_pending_catchups_for_session(db, session_id)}


@router.get("/students/{student_id}/billing-preview")
def preview_student_billing(
    student_id: int,
    period_start: date,
    period_end: date,
    db: Session = Depends(get_db),
):
    return get_student_billing_preview(db, student_id, period_start, period_end)


@router.post("/students/{student_id}/settlement")
def settle_student(student_id: int, payload: SettlementRequest, db: Session = Depends(get_db)):
    bill = generate_student_settlement_bill(db, student_id, payload.period_start, payload.period_end)
    return {
        "bill_id": bill.id,
        "attended_count": bill.attended_count,
        "leave_count": bill.leave_count,
        "total_amount": str(bill.total_amount),
    }


@router.post("/teachers/{teacher_id}/payout")
def settle_teacher(teacher_id: int, payload: SettlementRequest, db: Session = Depends(get_db)):
    payout = generate_teacher_payout(db, teacher_id, payload.period_start, payload.period_end)
    return {
        "payout_id": payout.id,
        "session_count": payout.session_count,
        "total_payout": str(payout.total_payout),
    }


@router.post("/disruptions/propose")
def propose_disruption_reschedule(payload: DisruptionRequest, db: Session = Depends(get_db)):
    report = generate_reschedule_options(
        db,
        session_id=payload.session_id,
        reason=payload.reason,
        preferred_period=payload.preferred_period,
        target_date=payload.target_date,
    )
    draft = create_action_draft(
        db,
        action_type="reschedule",
        summary=f"课次#{payload.session_id} 突发调控草案（原因：{payload.reason}）",
        payload=payload.model_dump(mode="json"),
        validation_report=report,
    )
    return {"draft_id": draft.id, "status": draft.status, "report": report}


@router.get("/drafts")
def list_drafts(status: str = "pending", db: Session = Depends(get_db)):
    stmt = select(AgentActionDraft).order_by(AgentActionDraft.created_at.desc())
    if status != "all":
        stmt = stmt.where(AgentActionDraft.status == status)
    drafts = db.scalars(stmt).all()
    return [
        {
            "id": d.id,
            "action_type": d.action_type,
            "summary": d.summary,
            "status": d.status,
            "validation_report": d.validation_report_json,
            "created_at": d.created_at.isoformat() if d.created_at else None,
        }
        for d in drafts
    ]


@router.post("/drafts/{draft_id}/confirm")
def confirm_draft(draft_id: str, payload: DraftDecision, db: Session = Depends(get_db)):
    return commit_action_draft(db, draft_id, selected_option_index=payload.selected_option_index)


@router.post("/drafts/{draft_id}/reject")
def reject_draft(draft_id: str, db: Session = Depends(get_db)):
    draft = db.get(AgentActionDraft, draft_id)
    if not draft:
        raise ResourceNotFoundError(f"草案 ID={draft_id} 不存在")
    draft.status = "rejected"
    db.commit()
    return {"draft_id": draft.id, "status": "rejected"}


@router.post("/agent/chat")
def agent_chat(payload: ChatRequest, db: Session = Depends(get_db)):
    from app.agent.graph import run_tutor_agent

    return run_tutor_agent(db, user_message=payload.message, thread_id=payload.thread_id)
