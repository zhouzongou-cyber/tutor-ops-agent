from datetime import date, datetime, time, timedelta
from sqlalchemy import and_, select
from sqlalchemy.dialects.postgresql import Range
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.exceptions import (
    BillingError,
    ClassroomConflictError,
    PersonConflictError,
    ResourceNotFoundError,
    ValidationError,
)
from app.models.domain import (
    ClassSession,
    Classroom,
    ClassroomReservation,
    PersonReservation,
    SessionRecord,
    Student,
    Teacher,
)
from app.services.scheduling_solver import (
    STANDARD_SLOTS,
    ensure_aware_datetime,
    validate_meal_and_operating_hours,
)


def make_time_range(start_time: datetime, end_time: datetime) -> Range[datetime]:
    """构造标准化时区的半开区间 [start, end)，允许 08:00-10:00 与 10:00-12:00 无缝连排不误报冲突"""
    aware_start = ensure_aware_datetime(start_time)
    aware_end = ensure_aware_datetime(end_time)
    if aware_start >= aware_end:
        raise ValidationError("开始时间必须早于结束时间")
    return Range(aware_start, aware_end, bounds="[)")


def create_reservation(
    db: Session,
    classroom_id: int,
    reserve_type: str,
    start_time: datetime,
    end_time: datetime,
    session_id: int | None = None,
    note: str | None = None,
    auto_commit: bool = True,
) -> ClassroomReservation:
    """
    创建教室占用记录（上课 / 外部出租 / 维修）。
    并发防撞由 PostgreSQL GiST ExcludeConstraint (uq_classroom_reservation_no_overlap) 兜底。
    """
    classroom = db.get(Classroom, classroom_id)
    if not classroom:
        raise ResourceNotFoundError(f"教室 ID={classroom_id} 不存在")
    if reserve_type == "session" and classroom.ac_status != "normal":
        raise ClassroomConflictError(
            f"教室 {classroom.code} 当前空调状态为 {classroom.ac_status}，无法排课"
        )

    reservation = ClassroomReservation(
        classroom_id=classroom_id,
        reserve_type=reserve_type,
        session_id=session_id,
        time_range=make_time_range(start_time, end_time),
        status="active",
        note=note,
    )
    db.add(reservation)
    try:
        if auto_commit:
            db.commit()
            db.refresh(reservation)
        else:
            db.flush()
    except IntegrityError as exc:
        db.rollback()
        err_text = str(exc.orig) if getattr(exc, "orig", None) else str(exc)
        if "uq_classroom_reservation_no_overlap" in err_text or "ExclusionViolation" in err_text:
            tz = settings.tz
            ls = start_time.astimezone(tz).strftime("%H:%M")
            le = end_time.astimezone(tz).strftime("%H:%M")
            raise ClassroomConflictError(
                f"教室 {classroom.code} 在 {ls}-{le} 已被占用（上课/外租/维修）",
                detail={"classroom_code": classroom.code},
            ) from exc
        raise
    return reservation


def release_session_reservation(db: Session, session_id: int) -> None:
    """释放某节课程对应的教室占用"""
    stmt = select(ClassroomReservation).where(
        and_(
            ClassroomReservation.session_id == session_id,
            ClassroomReservation.status == "active",
        )
    )
    for res in db.scalars(stmt).all():
        res.status = "released"
    db.flush()


def create_person_reservation(
    db: Session,
    person_type: str,
    person_id: int,
    start_time: datetime,
    end_time: datetime,
    session_id: int | None = None,
    note: str | None = None,
    person_label: str | None = None,
    auto_commit: bool = True,
) -> PersonReservation:
    """
    创建老师或学生时间区间占用记录。
    并发防分身由 PostgreSQL GiST ExcludeConstraint (uq_person_reservation_no_overlap) 兜底。
    """
    if person_type not in ("teacher", "student"):
        raise ValidationError(f"非法人员占用类型: {person_type}")

    reservation = PersonReservation(
        person_type=person_type,
        person_id=person_id,
        session_id=session_id,
        time_range=make_time_range(start_time, end_time),
        status="active",
        note=note,
    )
    db.add(reservation)
    try:
        if auto_commit:
            db.commit()
            db.refresh(reservation)
        else:
            db.flush()
    except IntegrityError as exc:
        db.rollback()
        err_text = str(exc.orig) if getattr(exc, "orig", None) else str(exc)
        if "uq_person_reservation_no_overlap" in err_text or "ExclusionViolation" in err_text:
            role_cn = "老师" if person_type == "teacher" else "学生"
            label = person_label or f"ID={person_id}"
            tz = settings.tz
            ls = start_time.astimezone(tz).strftime("%H:%M")
            le = end_time.astimezone(tz).strftime("%H:%M")
            raise PersonConflictError(
                f"{role_cn} {label} 在 {ls}-{le} 时段已有其他课程安排，禁止分身排课",
                detail={"person_type": person_type, "person_id": person_id},
            ) from exc
        raise
    return reservation


def release_session_person_reservations(
    db: Session,
    session_id: int,
    person_type: str | None = None,
    person_id: int | None = None,
) -> None:
    """释放某节课程对应的老师/学生时间区间占用（用于取消课次、调课重排或单人请假）"""
    conds = [
        PersonReservation.session_id == session_id,
        PersonReservation.status == "active",
    ]
    if person_type is not None:
        conds.append(PersonReservation.person_type == person_type)
    if person_id is not None:
        conds.append(PersonReservation.person_id == person_id)

    for res in db.scalars(select(PersonReservation).where(and_(*conds))).all():
        res.status = "released"
    db.flush()


def create_scheduled_session(
    db: Session,
    *,
    subject: str,
    class_mode: str,
    teacher_id: int,
    classroom_id: int,
    start_time: datetime,
    end_time: datetime,
    student_ids: list[int],
    requires_multimedia: bool = False,
    auto_commit: bool = True,
) -> ClassSession:
    """
    事务化创建排课课次：
    同时加锁写入 classroom_reservations + person_reservations(老师 + 全体学生)，实现室+师+生全维度 GiST 防撞。
    """
    validate_meal_and_operating_hours(start_time, end_time)

    if not student_ids:
        raise ValidationError("排课学生名单不能为空")
    if len(set(student_ids)) != len(student_ids):
        raise ValidationError("排课学生名单中存在重复的 student_id")

    teacher = db.get(Teacher, teacher_id)
    classroom = db.get(Classroom, classroom_id)
    if not teacher:
        raise ResourceNotFoundError(f"老师 ID={teacher_id} 不存在")
    if not classroom:
        raise ResourceNotFoundError(f"教室 ID={classroom_id} 不存在")

    students: list[Student] = []
    for sid in student_ids:
        stu = db.get(Student, sid)
        if not stu:
            raise ResourceNotFoundError(f"学生 ID={sid} 不存在")
        students.append(stu)

    if len(students) > classroom.capacity:
        raise ClassroomConflictError(
            f"教室 {classroom.code} 容量 {classroom.capacity} 不足（需容纳 {len(students)} 人）"
        )
    if requires_multimedia and not classroom.has_multimedia:
        raise ValidationError(f"教室 {classroom.code} 没有多媒体投屏设备")

    session = ClassSession(
        subject=subject,
        class_mode=class_mode,
        teacher_id=teacher_id,
        classroom_id=classroom_id,
        start_time=start_time,
        end_time=end_time,
        requires_multimedia=requires_multimedia,
    )
    db.add(session)
    db.flush()

    note_text = f"{subject} ({teacher.name})"
    create_reservation(
        db,
        classroom_id=classroom_id,
        reserve_type="session",
        start_time=start_time,
        end_time=end_time,
        session_id=session.id,
        note=note_text,
        auto_commit=False,
    )
    create_person_reservation(
        db,
        person_type="teacher",
        person_id=teacher.id,
        start_time=start_time,
        end_time=end_time,
        session_id=session.id,
        note=note_text,
        person_label=teacher.name,
        auto_commit=False,
    )
    for stu in students:
        create_person_reservation(
            db,
            person_type="student",
            person_id=stu.id,
            start_time=start_time,
            end_time=end_time,
            session_id=session.id,
            note=note_text,
            person_label=stu.name,
            auto_commit=False,
        )
        db.add(SessionRecord(session_id=session.id, student_id=stu.id, enrollment_type="regular"))

    if auto_commit:
        db.commit()
        db.refresh(session)
    else:
        db.flush()
    return session


def cancel_scheduled_session(
    db: Session,
    session_id: int,
    reason: str = "教务取消排课",
    auto_commit: bool = True,
) -> ClassSession:
    """事务化取消课次：校验财务红线，同时释放教室占用与全体师生时间占用"""
    session = db.scalar(
        select(ClassSession).where(ClassSession.id == session_id).with_for_update()
    )
    if not session:
        raise ResourceNotFoundError(f"课次 ID={session_id} 不存在")
    if session.status == "cancelled":
        raise ValidationError(f"课次 ID={session_id} 已处于取消状态")

    if session.payout_id is not None:
        raise BillingError(
            f"课次 ID={session.id} 已关联老师课酬结算单 (payout_id={session.payout_id})，请先红冲作废后再取消",
            detail={"payout_id": session.payout_id},
        )
    billed_ids = sorted({r.bill_id for r in session.records if r.bill_id is not None})
    if billed_ids:
        raise BillingError(
            f"课次 ID={session.id} 已关联学生结算账单 (bill_ids={billed_ids})，请先红冲作废后再取消",
            detail={"bill_ids": billed_ids},
        )

    release_session_reservation(db, session.id)
    release_session_person_reservations(db, session.id)
    session.status = "cancelled"
    if reason and not session.topic_taught:
        session.topic_taught = f"[已取消] {reason}"

    if auto_commit:
        db.commit()
        db.refresh(session)
    else:
        db.flush()
    return session


def find_available_classrooms(
    db: Session,
    start_time: datetime,
    end_time: datetime,
    min_capacity: int = 1,
    requires_multimedia: bool = False,
    exclude_session_id: int | None = None,
) -> list[Classroom]:
    """确定性查询某时段可用教室：自动排除空调损坏、容量不足、投屏不满足、以及存在上课/外租/维修占用的教室"""
    target_range = make_time_range(start_time, end_time)

    conflict_conds = [
        ClassroomReservation.status == "active",
        ClassroomReservation.time_range.op("&&")(target_range),
    ]
    if exclude_session_id is not None:
        conflict_conds.append(
            (ClassroomReservation.session_id.is_(None))
            | (ClassroomReservation.session_id != exclude_session_id)
        )

    busy_room_ids = set(
        db.scalars(select(ClassroomReservation.classroom_id).where(and_(*conflict_conds))).all()
    )

    stmt = select(Classroom).where(
        Classroom.ac_status == "normal",
        Classroom.capacity >= min_capacity,
    )
    if requires_multimedia:
        stmt = stmt.where(Classroom.has_multimedia.is_(True))

    candidates = [c for c in db.scalars(stmt).all() if c.id not in busy_room_ids]
    # 优先推荐容量最贴合的教室（避免 1 对 1 浪费 12 人唯一投屏大教室）
    candidates.sort(key=lambda c: (c.has_multimedia and not requires_multimedia, c.capacity, c.code))
    return candidates


def query_daily_classroom_availability_slots(
    db: Session,
    target_date: date,
    min_capacity: int | None = None,
    requires_multimedia: bool | None = None,
    match_mode: str = "and",
    period: str = "all",
) -> dict:
    """
    按一天 5 个标准 2 小时槽位 (08-10, 10-12, 13-15, 15-17, 18-20) 精确查询教室可用性：
    - 严格区分 match_mode='or'（满足投屏 或 容量>=min_capacity 任一条件）与 match_mode='and'（同时满足）
    - 解决将“今天有哪些带投屏或者能坐10人的空教室”误查为全天 12 小时零占用或同时满足的真实 Bad Case
    """
    if match_mode not in ("and", "or"):
        raise ValidationError("match_mode 必须为 'and' 或 'or'")
    if period not in ("all", "morning", "afternoon", "evening"):
        raise ValidationError("period 必须为 all / morning / afternoon / evening")

    tz = settings.tz
    all_normal_rooms = list(
        db.scalars(
            select(Classroom)
            .where(Classroom.ac_status == "normal")
            .order_by(Classroom.suite_name, Classroom.code)
        ).all()
    )

    has_cap_filter = min_capacity is not None and min_capacity > 1
    has_mm_filter = bool(requires_multimedia)

    matched_rooms: list[Classroom] = []
    for room in all_normal_rooms:
        if has_cap_filter and has_mm_filter:
            if match_mode == "or":
                ok = room.has_multimedia or (room.capacity >= int(min_capacity))
            else:
                ok = room.has_multimedia and (room.capacity >= int(min_capacity))
        elif has_cap_filter:
            ok = room.capacity >= int(min_capacity)
        elif has_mm_filter:
            ok = room.has_multimedia
        else:
            ok = True
        if ok:
            matched_rooms.append(room)

    day_start = datetime.combine(target_date, time(0, 0), tzinfo=tz)
    day_end = day_start + timedelta(days=1)
    day_range = make_time_range(day_start, day_end)

    active_reservations = list(
        db.scalars(
            select(ClassroomReservation).where(
                ClassroomReservation.status == "active",
                ClassroomReservation.time_range.op("&&")(day_range),
            )
        ).all()
    )

    selected_slots = [
        (sh, eh, p) for (sh, eh, p) in STANDARD_SLOTS if period == "all" or p == period
    ]

    room_results = []
    by_slot: list[dict] = []

    for sh, eh, p in selected_slots:
        slot_start = datetime.combine(target_date, time(sh, 0), tzinfo=tz)
        slot_end = datetime.combine(target_date, time(eh, 0), tzinfo=tz)
        slot_label = f"{sh:02d}:00-{eh:02d}:00"
        free_codes = []
        for room in matched_rooms:
            busy = any(
                r.classroom_id == room.id
                and r.time_range.lower < slot_end
                and r.time_range.upper > slot_start
                for r in active_reservations
            )
            if not busy:
                free_codes.append(room.code)
        by_slot.append({"slot": slot_label, "period": p, "available_classrooms": free_codes})

    for room in matched_rooms:
        free_slots = []
        occupied_slots = []
        for sh, eh, _p in selected_slots:
            slot_start = datetime.combine(target_date, time(sh, 0), tzinfo=tz)
            slot_end = datetime.combine(target_date, time(eh, 0), tzinfo=tz)
            slot_label = f"{sh:02d}:00-{eh:02d}:00"
            overlapping = [
                r
                for r in active_reservations
                if r.classroom_id == room.id
                and r.time_range.lower < slot_end
                and r.time_range.upper > slot_start
            ]
            if overlapping:
                occupied_slots.append(
                    {
                        "slot": slot_label,
                        "reserve_type": overlapping[0].reserve_type,
                        "note": overlapping[0].note or "",
                    }
                )
            else:
                free_slots.append(slot_label)

        if free_slots:
            room_results.append(
                {
                    "classroom_id": room.id,
                    "code": room.code,
                    "suite_name": room.suite_name,
                    "room_position": room.room_position,
                    "capacity": room.capacity,
                    "has_multimedia": room.has_multimedia,
                    "free_slots": free_slots,
                    "occupied_slots": occupied_slots,
                    "is_all_day_free": len(occupied_slots) == 0,
                }
            )

    return {
        "date": str(target_date),
        "match_mode": match_mode,
        "period": period,
        "filters": {
            "min_capacity": min_capacity,
            "requires_multimedia": bool(requires_multimedia),
        },
        "classrooms": room_results,
        "by_slot": by_slot,
    }


def set_classroom_ac_status(
    db: Session,
    classroom_code: str,
    ac_status: str,
) -> Classroom:
    """标记教室空调故障/恢复正常"""
    classroom = db.scalar(select(Classroom).where(Classroom.code == classroom_code))
    if not classroom:
        raise ResourceNotFoundError(f"未找到编号为 {classroom_code} 的教室")
    if ac_status not in ("normal", "broken"):
        raise ValidationError("ac_status 必须为 normal 或 broken")

    classroom.ac_status = ac_status
    db.commit()
    db.refresh(classroom)
    return classroom


def get_daily_classroom_timeline(db: Session, target_date: date) -> list[dict]:
    """供前端看板与 Agent 使用：获取某日全部套房教室占用时间轴及关联课次详情"""
    tz = settings.tz
    day_start = datetime.combine(target_date, time(0, 0), tzinfo=tz)
    day_end = day_start + timedelta(days=1)
    day_range = make_time_range(day_start, day_end)

    classrooms = db.scalars(select(Classroom).order_by(Classroom.suite_name, Classroom.code)).all()
    reservations = db.scalars(
        select(ClassroomReservation).where(
            ClassroomReservation.status == "active",
            ClassroomReservation.time_range.op("&&")(day_range),
        )
    ).all()

    session_ids = [r.session_id for r in reservations if r.session_id is not None]
    session_map: dict[int, ClassSession] = {}
    if session_ids:
        for s in db.scalars(select(ClassSession).where(ClassSession.id.in_(session_ids))).all():
            session_map[s.id] = s

    res_by_room: dict[int, list[dict]] = {c.id: [] for c in classrooms}
    for r in reservations:
        lower = r.time_range.lower.astimezone(tz)
        upper = r.time_range.upper.astimezone(tz)
        item: dict = {
            "reservation_id": r.id,
            "reserve_type": r.reserve_type,
            "session_id": r.session_id,
            "start": lower.strftime("%H:%M"),
            "end": upper.strftime("%H:%M"),
            "note": r.note or "",
        }
        if r.session_id and r.session_id in session_map:
            sess = session_map[r.session_id]
            item.update(
                {
                    "subject": sess.subject,
                    "class_mode": sess.class_mode,
                    "session_status": sess.status,
                    "teacher_id": sess.teacher_id,
                    "teacher_name": sess.teacher.name,
                    "requires_multimedia": sess.requires_multimedia,
                    "student_names": [rec.student.name for rec in sess.records],
                    "student_count": len(sess.records),
                }
            )
        res_by_room[r.classroom_id].append(item)

    for items in res_by_room.values():
        items.sort(key=lambda x: x["start"])

    return [
        {
            "classroom_id": c.id,
            "code": c.code,
            "suite_name": c.suite_name,
            "room_position": c.room_position,
            "capacity": c.capacity,
            "has_multimedia": c.has_multimedia,
            "ac_status": c.ac_status,
            "reservations": res_by_room[c.id],
        }
        for c in classrooms
    ]
