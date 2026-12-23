from datetime import date, datetime, time, timedelta
from sqlalchemy import and_, select
from sqlalchemy.dialects.postgresql import Range
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.exceptions import ClassroomConflictError, ResourceNotFoundError, ValidationError
from app.models.domain import Classroom, ClassroomReservation


def make_time_range(start_time: datetime, end_time: datetime) -> Range[datetime]:
    """构造半开区间 [start, end)，允许 08:00-10:00 与 10:00-12:00 无缝连排不误报冲突"""
    if start_time >= end_time:
        raise ValidationError("开始时间必须早于结束时间")
    return Range(start_time, end_time, bounds="[)")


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
            raise ClassroomConflictError(
                f"教室 {classroom.code} 在 {start_time.strftime('%H:%M')}-{end_time.strftime('%H:%M')} 已被占用（上课/外租/维修）",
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
    """供 Streamlit 演示台与 Agent 使用：获取某日 4套房8教室 全部占用时间轴"""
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

    res_by_room: dict[int, list[dict]] = {c.id: [] for c in classrooms}
    for r in reservations:
        lower = r.time_range.lower.astimezone(tz)
        upper = r.time_range.upper.astimezone(tz)
        res_by_room[r.classroom_id].append(
            {
                "reservation_id": r.id,
                "reserve_type": r.reserve_type,
                "session_id": r.session_id,
                "start": lower.strftime("%H:%M"),
                "end": upper.strftime("%H:%M"),
                "note": r.note or "",
            }
        )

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
