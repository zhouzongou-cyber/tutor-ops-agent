from decimal import Decimal
from sqlalchemy import and_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.exceptions import (
    BillingError,
    ClassroomConflictError,
    ResourceNotFoundError,
    ValidationError,
)
from app.models.domain import (
    ClassSession,
    IdempotencyRecord,
    PersonReservation,
    SessionRecord,
    Student,
)
from app.services.billing_service import (
    BILLABLE_ATTENDANCE_STATUSES,
    compute_session_bilateral_billing,
)
from app.services.reservation_service import (
    create_person_reservation,
    release_session_person_reservations,
    release_session_reservation,
)


def enroll_drop_in_student(db: Session, session_id: int, student_id: int) -> SessionRecord:
    """
    临时插班登记：
    - SELECT ... FOR UPDATE 锁课次防并发超载
    - 校验财务红线（已结算课次禁止事后插班篡改）
    - 写入 person_reservations 由 PostgreSQL GiST 排他约束兜底防学生并发分身
    """
    session = db.scalar(
        select(ClassSession).where(ClassSession.id == session_id).with_for_update()
    )
    if not session or session.status != "scheduled":
        raise ResourceNotFoundError(f"课次 ID={session_id} 不存在或已结束/取消")

    if session.payout_id is not None or any(r.bill_id is not None for r in session.records):
        raise BillingError(f"课次 ID={session_id} 已关联结算单据，禁止插班修改")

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

    create_person_reservation(
        db,
        person_type="student",
        person_id=student_id,
        start_time=session.start_time,
        end_time=session.end_time,
        session_id=session.id,
        note=f"{session.subject}(临时插班)",
        person_label=student.name,
        auto_commit=False,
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
    """
    事务化提交/修正整节课考勤并联动双边计费、均摊尾差落库与待补进度状态机：
    1. 独立 idempotency_records 表幂等防重入
    2. 强制财务红线校验：若已关联未作废的学生账单(bill_id)或老师课酬单(payout_id)，严禁静默篡改，必须先红冲(void)
    """
    if idempotency_key:
        existing_idem = db.scalar(
            select(IdempotencyRecord).where(IdempotencyRecord.idempotency_key == idempotency_key)
        )
        if existing_idem:
            return {
                **existing_idem.response_json,
                "status": "idempotent_replay",
                "session_id": session_id,
            }

    session = db.scalar(
        select(ClassSession).where(ClassSession.id == session_id).with_for_update()
    )
    if not session:
        raise ResourceNotFoundError(f"课次 ID={session_id} 不存在")

    # 双检锁（Double-Checked Locking）：拿到课次 FOR UPDATE 行锁后二次核验幂等表，防止同毫秒并发请求穿透首轮查询
    if idempotency_key:
        existing_after_lock = db.scalar(
            select(IdempotencyRecord).where(IdempotencyRecord.idempotency_key == idempotency_key)
        )
        if existing_after_lock:
            return {
                **existing_after_lock.response_json,
                "status": "idempotent_replay",
                "session_id": session_id,
            }

    if session.status == "cancelled":
        raise ValidationError("已取消的课次无法提交考勤")

    # 财务红线：已出账单或课酬单严禁静默篡改，必须先红冲作废
    if session.payout_id is not None:
        raise BillingError(
            f"课次 ID={session.id} 已关联老师课酬结算单 (payout_id={session.payout_id})，禁止静默篡改考勤；请先执行红冲作废(void)释放明细后再修改。",
            detail={"payout_id": session.payout_id},
        )

    records = list(
        db.scalars(
            select(SessionRecord)
            .where(SessionRecord.session_id == session_id)
            .with_for_update()
        ).all()
    )
    if not records:
        raise ValidationError("该课次下没有任何学生记录")

    billed_ids = sorted({r.bill_id for r in records if r.bill_id is not None})
    if billed_ids:
        raise BillingError(
            f"课次 ID={session.id} 已有学生明细关联结算账单 (bill_ids={billed_ids})，禁止静默篡改考勤；请先执行账单红冲作废(void)释放明细后再修改。",
            detail={"bill_ids": billed_ids},
        )

    status_map = {e["student_id"]: e["status"] for e in entries}
    attended_records: list[SessionRecord] = []
    leave_records: list[SessionRecord] = []

    for rec in records:
        new_status = status_map.get(rec.student_id, "present")
        rec.attendance_status = new_status

        if new_status in BILLABLE_ATTENDANCE_STATUSES:
            attended_records.append(rec)
            rec.catchup_status = "none"
            rec.missed_topic = None
            has_active_lock = db.scalar(
                select(PersonReservation.id).where(
                    and_(
                        PersonReservation.session_id == session.id,
                        PersonReservation.person_type == "student",
                        PersonReservation.person_id == rec.student_id,
                        PersonReservation.status == "active",
                    )
                )
            )
            if not has_active_lock:
                create_person_reservation(
                    db,
                    person_type="student",
                    person_id=rec.student_id,
                    start_time=session.start_time,
                    end_time=session.end_time,
                    session_id=session.id,
                    note=session.subject,
                    person_label=rec.student.name,
                    auto_commit=False,
                )
        elif new_status == "leave":
            leave_records.append(rec)
            rec.billable_amount = Decimal("0.00")
            rec.missed_topic = topic_taught
            rec.catchup_status = "pending"
            release_session_person_reservations(
                db, session.id, person_type="student", person_id=rec.student_id
            )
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
    session.rounding_variance = billing.rounding_variance
    if attended_count > 0:
        session.status = "completed"
    else:
        session.status = "cancelled"
        release_session_reservation(db, session.id)
        release_session_person_reservations(db, session.id)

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

    response_payload = {
        "session_id": session.id,
        "session_status": session.status,
        "topic_taught": topic_taught,
        "attended_count": attended_count,
        "leave_count": len(leave_records),
        "teacher_payout": str(billing.teacher_payout),
        "student_unit_fee": str(billing.student_unit_fee),
        "total_student_revenue": str(billing.total_student_revenue),
        "rounding_variance": str(billing.rounding_variance),
        "resolved_catchups": resolved_catchups,
    }

    if idempotency_key:
        db.add(
            IdempotencyRecord(
                idempotency_key=idempotency_key,
                operation="submit_attendance",
                resource_type="class_session",
                resource_id=str(session.id),
                response_json=response_payload,
            )
        )

    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        if idempotency_key:
            winner = db.scalar(
                select(IdempotencyRecord).where(IdempotencyRecord.idempotency_key == idempotency_key)
            )
            if winner:
                return {
                    **winner.response_json,
                    "status": "idempotent_replay",
                    "session_id": session_id,
                }
        raise
    return response_payload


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
