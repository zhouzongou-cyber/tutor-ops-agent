from decimal import Decimal
from sqlalchemy import and_, select
from sqlalchemy.orm import Session

from app.core.exceptions import ClassroomConflictError, ResourceNotFoundError, ValidationError
from app.models.domain import ClassSession, SessionRecord, Student
from app.services.billing_service import (
    BILLABLE_ATTENDANCE_STATUSES,
    compute_session_bilateral_billing,
)


def enroll_drop_in_student(db: Session, session_id: int, student_id: int) -> SessionRecord:
    """临时插班登记：校验教室剩余容量 + 学生个人时间冲突"""
    session = db.get(ClassSession, session_id)
    if not session or session.status != "scheduled":
        raise ResourceNotFoundError(f"课次 ID={session_id} 不存在或已结束/取消")

    student = db.get(Student, student_id)
    if not student:
        raise ResourceNotFoundError(f"学生 ID={student_id} 不存在")

    existing_ids = {r.student_id for r in session.records}
    if student_id in existing_ids:
        raise ValidationError(f"学生 {student.name} 已在课次 {session_id} 名单中")

    if len(existing_ids) + 1 > session.classroom.capacity:
        raise ClassroomConflictError(
            f"教室 {session.classroom.code} 容量上限为 {session.classroom.capacity} 人，无法再插班"
        )

    conflict = db.scalar(
        select(ClassSession)
        .join(SessionRecord, SessionRecord.session_id == ClassSession.id)
        .where(
            and_(
                SessionRecord.student_id == student_id,
                ClassSession.status != "cancelled",
                ClassSession.start_time < session.end_time,
                ClassSession.end_time > session.start_time,
            )
        )
    )
    if conflict:
        raise ClassroomConflictError(
            f"学生 {student.name} 在该时段已有课次 ID={conflict.id} ({conflict.subject})"
        )

    record = SessionRecord(
        session_id=session_id,
        student_id=student_id,
        enrollment_type="drop_in",
        attendance_status="pending",
    )
    db.add(record)
    if session.class_mode == "one_on_one" and len(existing_ids) + 1 > 1:
        session.class_mode = "small_class"

    db.commit()
    db.refresh(record)
    return record


def submit_session_attendance(
    db: Session,
    session_id: int,
    topic_taught: str,
    entries: list[dict],
    caught_up_record_ids: list[int] | None = None,
    idempotency_key: str | None = None,
) -> dict:
    """事务化提交整节课考勤并联动双边计费与待补进度状态机"""
    if idempotency_key:
        dup = db.scalar(
            select(SessionRecord).where(SessionRecord.idempotency_key == idempotency_key)
        )
        if dup:
            return {"status": "idempotent_replay", "session_id": dup.session_id}

    session = db.scalar(
        select(ClassSession).where(ClassSession.id == session_id).with_for_update()
    )
    if not session:
        raise ResourceNotFoundError(f"课次 ID={session_id} 不存在")
    if session.status == "cancelled":
        raise ValidationError("已取消的课次无法提交考勤")

    status_map = {e["student_id"]: e["status"] for e in entries}
    records = list(session.records)
    if not records:
        raise ValidationError("该课次下没有任何学生记录")

    attended_records: list[SessionRecord] = []
    leave_records: list[SessionRecord] = []

    for idx, rec in enumerate(records):
        new_status = status_map.get(rec.student_id, "present")
        rec.attendance_status = new_status
        if idx == 0 and idempotency_key:
            rec.idempotency_key = idempotency_key

        if new_status in BILLABLE_ATTENDANCE_STATUSES:
            attended_records.append(rec)
            rec.catchup_status = "none"
            rec.missed_topic = None
        elif new_status == "leave":
            leave_records.append(rec)
            rec.billable_amount = Decimal("0.00")
            rec.missed_topic = topic_taught
            rec.catchup_status = "pending"
        else:
            raise ValidationError(f"非法考勤状态: {new_status}")

    attended_count = len(attended_records)
    billing = compute_session_bilateral_billing(
        class_mode=session.class_mode,
        teacher_tier=session.teacher.tier,
        payout_strategy_name=session.teacher.payout_strategy,
        payout_config=session.teacher.payout_config,
        attended_count=attended_count,
    )

    for rec in attended_records:
        rec.billable_amount = billing.student_unit_fee

    session.topic_taught = topic_taught
    session.teacher_payout_snapshot = billing.teacher_payout
    session.status = "completed" if attended_count > 0 else "cancelled"

    resolved_catchups = []
    if caught_up_record_ids:
        old_records = db.scalars(
            select(SessionRecord).where(
                SessionRecord.id.in_(caught_up_record_ids),
                SessionRecord.catchup_status == "pending",
            )
        ).all()
        for old_rec in old_records:
            old_rec.catchup_status = "done"
            old_rec.caught_up_in_session_id = session.id
            resolved_catchups.append(
                {
                    "record_id": old_rec.id,
                    "student_id": old_rec.student_id,
                    "topic": old_rec.missed_topic,
                }
            )

    db.commit()
    return {
        "session_id": session.id,
        "session_status": session.status,
        "topic_taught": topic_taught,
        "attended_count": attended_count,
        "leave_count": len(leave_records),
        "teacher_payout": str(billing.teacher_payout),
        "student_unit_fee": str(billing.student_unit_fee),
        "total_student_revenue": str(billing.total_student_revenue),
        "resolved_catchups": resolved_catchups,
    }


def get_pending_catchups_for_session(db: Session, session_id: int) -> list[dict]:
    """课前智能提醒：查询即将上课的班级里有哪些学生有待补进度"""
    session = db.get(ClassSession, session_id)
    if not session:
        raise ResourceNotFoundError(f"课次 ID={session_id} 不存在")

    student_ids = [r.student_id for r in session.records]
    if not student_ids:
        return []

    stmt = (
        select(SessionRecord)
        .join(ClassSession, SessionRecord.session_id == ClassSession.id)
        .where(
            and_(
                SessionRecord.student_id.in_(student_ids),
                SessionRecord.catchup_status == "pending",
                ClassSession.subject == session.subject,
            )
        )
        .order_by(ClassSession.start_time)
    )
    rows = db.scalars(stmt).all()
    return [
        {
            "record_id": r.id,
            "student_id": r.student_id,
            "student_name": r.student.name,
            "missed_topic": r.missed_topic,
            "missed_date": r.session.start_time.strftime("%Y-%m-%d"),
        }
        for r in rows
    ]
