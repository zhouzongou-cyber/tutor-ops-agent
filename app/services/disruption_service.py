from datetime import date, datetime, time, timedelta
from decimal import Decimal
import re
from sqlalchemy import and_, select
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.exceptions import BillingError, ClassroomConflictError, ResourceNotFoundError, ValidationError
from app.models.domain import (
    AgentActionDraft,
    ClassSession,
    Classroom,
    ClassroomReservation,
    PersonReservation,
    Student,
    Teacher,
)
from app.services.reservation_service import (
    cancel_scheduled_session,
    create_person_reservation,
    create_reservation,
    create_scheduled_session,
    find_available_classrooms,
    make_time_range,
    release_session_person_reservations,
    release_session_reservation,
)
from app.services.scheduling_solver import (
    STANDARD_SLOTS,
    get_person_daily_sessions,
    score_candidate_slot,
    validate_meal_and_operating_hours,
)


def _overlaps(s1: datetime, e1: datetime, s2: datetime, e2: datetime) -> bool:
    return s1 < e2 and e1 > s2


def _get_daily_suite_reservations(
    db: Session,
    target_date: date,
    exclude_session_id: int | None = None,
) -> dict[str, dict[int, list[tuple[int, int]]]]:
    """
    查询某日各套房下各教室的已占用小时区间，供套房里外间起止对齐打分 (same_suite_neighbor_intervals) 使用：
    返回结构：{suite_name: {classroom_id: [(start_hour, end_hour), ...]}}
    """
    tz = settings.tz
    day_start = datetime.combine(target_date, time(0, 0), tzinfo=tz)
    day_end = day_start + timedelta(days=1)
    day_range = make_time_range(day_start, day_end)

    conds = [
        ClassroomReservation.status == "active",
        ClassroomReservation.time_range.op("&&")(day_range),
    ]
    if exclude_session_id is not None:
        conds.append(
            (ClassroomReservation.session_id.is_(None))
            | (ClassroomReservation.session_id != exclude_session_id)
        )

    rows = db.execute(
        select(Classroom.suite_name, Classroom.id, ClassroomReservation.time_range)
        .join(Classroom, Classroom.id == ClassroomReservation.classroom_id)
        .where(and_(*conds))
    ).all()

    suite_map: dict[str, dict[int, list[tuple[int, int]]]] = {}
    for suite_name, room_id, tr in rows:
        sh = tr.lower.astimezone(tz).hour
        eh = tr.upper.astimezone(tz).hour
        suite_map.setdefault(suite_name, {}).setdefault(room_id, []).append((sh, eh))
    return suite_map


def _neighbor_intervals_for_room(
    suite_map: dict[str, dict[int, list[tuple[int, int]]]],
    room: Classroom,
) -> list[tuple[int, int]]:
    room_map = suite_map.get(room.suite_name, {})
    return [
        iv
        for cid, intervals in room_map.items()
        if cid != room.id
        for iv in intervals
    ]


def _extract_room_code_from_reason(db: Session, reason: str, current_code: str) -> str | None:
    """兜底解析：若用户在 reason 文本中写明了目标教室编号（如 '换至 201-里'），自动识别该目标教室"""
    matches = re.findall(r"\d{3}-[里外]", reason or "")
    for code in reversed(matches):
        if code != current_code:
            exists = db.scalar(select(Classroom.code).where(Classroom.code == code))
            if exists:
                return code
    return None


def generate_reschedule_options(
    db: Session,
    session_id: int,
    reason: str,
    preferred_period: str = "morning",
    target_date: date | None = None,
    now_override: datetime | None = None,
    preferred_classroom_code: str | None = None,
    preferred_teacher_name: str | None = None,
    preferred_start_hour: int | None = None,
    preferred_end_hour: int | None = None,
) -> dict:
    """
    三级应急重排与定向调课引擎（支持老师定向申请换教室/换时段/指定代课 + 突发故障重排）：
    - 定向优先（方案 0）：若指定了 preferred_classroom_code / preferred_start_hour / preferred_teacher_name，
      先执行硬约束校验（容量、空调、投屏、禁排窗、室/师/生防撞），合规时直接以最高优先级(Score 200)置顶供管理员拍板；
      不合规时在 warnings 中明确给出冲突原因。
    - 方案 A：原时段平替空教室（列出多间可选空教室，同套房对齐优先） 或 原时段同科目代课老师（带换档次价格预警）
    - 方案 B：全员无冲突改期（按同半天紧凑度 + 同套房里外间对齐打分排序）
    - 方案 C：最小代价拆分（冲突学生免收费 + 挂起待补进度）
    """
    session = db.get(ClassSession, session_id)
    if not session:
        raise ResourceNotFoundError(f"课次 ID={session_id} 不存在")
    if session.status != "scheduled":
        raise ValidationError(
            f"课次 ID={session.id} 当前状态为 '{session.status}'，仅待上课(scheduled)状态的课次允许申请调课或换老师"
        )

    tz = settings.tz
    now = now_override or datetime.now(tz)
    orig_date = session.start_time.astimezone(tz).date()
    orig_sh = session.start_time.astimezone(tz).hour
    orig_eh = session.end_time.astimezone(tz).hour
    base_date = target_date or orig_date
    student_ids = [r.student_id for r in session.records]
    student_name_map = {r.student_id: r.student.name for r in session.records}
    headcount = max(1, len(student_ids))

    if not preferred_classroom_code:
        preferred_classroom_code = _extract_room_code_from_reason(db, reason, session.classroom.code)

    warnings: list[str] = []
    options: list[dict] = []
    seen_keys: set[tuple[int, int, str, str]] = set()

    def _add_option(opt: dict) -> None:
        key = (
            int(opt["new_classroom_id"]),
            int(opt["new_teacher_id"]),
            str(opt["new_start_time"]),
            str(opt["new_end_time"]),
        )
        if key not in seen_keys:
            seen_keys.add(key)
            options.append(opt)

    # ==================== 0. 定向诉求优先校验（如老师指定换去 201-里 或指定时间/代课老师） ====================
    has_targeted_request = any(
        x is not None
        for x in (
            preferred_classroom_code,
            preferred_teacher_name,
            preferred_start_hour,
            preferred_end_hour,
        )
    )
    if has_targeted_request:
        t_start = (
            datetime.combine(base_date, time(preferred_start_hour, 0), tzinfo=tz)
            if preferred_start_hour is not None
            else (
                datetime.combine(base_date, time(orig_sh, 0), tzinfo=tz)
                if target_date is not None
                else session.start_time
            )
        )
        t_end = (
            datetime.combine(base_date, time(preferred_end_hour, 0), tzinfo=tz)
            if preferred_end_hour is not None
            else (
                datetime.combine(base_date, time(orig_eh, 0), tzinfo=tz)
                if target_date is not None
                else session.end_time
            )
        )

        target_valid = True
        try:
            validate_meal_and_operating_hours(t_start, t_end)
        except ValidationError as exc:
            warnings.append(f"指定时段不可用：{exc.message}")
            target_valid = False

        target_teacher = session.teacher
        if preferred_teacher_name:
            cand_t = db.scalar(
                select(Teacher).where(Teacher.name.contains(preferred_teacher_name))
            )
            if not cand_t:
                warnings.append(f"未找到指定的代课老师 '{preferred_teacher_name}'")
                target_valid = False
            else:
                target_teacher = cand_t

        target_room: Classroom | None = None
        if preferred_classroom_code:
            target_room = db.scalar(
                select(Classroom).where(Classroom.code == preferred_classroom_code)
            )
            if not target_room:
                warnings.append(f"未找到指定的目标教室 '{preferred_classroom_code}'")
                target_valid = False
            else:
                if target_room.ac_status != "normal":
                    warnings.append(f"指定教室 {target_room.code} 当前空调故障，无法排入")
                    target_valid = False
                elif target_room.capacity < headcount:
                    warnings.append(
                        f"指定教室 {target_room.code} 容量为 {target_room.capacity} 人，不足以容纳本班 {headcount} 名学生"
                    )
                    target_valid = False
                elif session.requires_multimedia and not target_room.has_multimedia:
                    warnings.append(f"本节课需要多媒体投屏，但指定教室 {target_room.code} 无投屏设备")
                    target_valid = False

        if target_valid:
            t_range = make_time_range(t_start, t_end)
            if target_room is not None:
                room_busy = db.scalar(
                    select(ClassroomReservation).where(
                        and_(
                            ClassroomReservation.classroom_id == target_room.id,
                            ClassroomReservation.status == "active",
                            ClassroomReservation.time_range.op("&&")(t_range),
                            (ClassroomReservation.session_id.is_(None))
                            | (ClassroomReservation.session_id != session.id),
                        )
                    )
                )
                if room_busy:
                    warnings.append(
                        f"指定教室 {target_room.code} 在 {t_start.astimezone(tz).strftime('%H:%M')}-{t_end.astimezone(tz).strftime('%H:%M')} 已被占用（{room_busy.reserve_type}: {room_busy.note or ''}）"
                    )
                    target_valid = False
            else:
                avail_for_target = find_available_classrooms(
                    db,
                    t_start,
                    t_end,
                    min_capacity=headcount,
                    requires_multimedia=session.requires_multimedia,
                    exclude_session_id=session.id,
                )
                if not avail_for_target:
                    warnings.append("指定时段无满足容量与设备要求的空闲教室")
                    target_valid = False
                else:
                    target_room = avail_for_target[0]

        if target_valid and target_room is not None:
            t_range = make_time_range(t_start, t_end)
            # 校验目标老师在目标时段是否冲突
            t_busy = db.scalar(
                select(PersonReservation.id).where(
                    and_(
                        PersonReservation.person_type == "teacher",
                        PersonReservation.person_id == target_teacher.id,
                        PersonReservation.status == "active",
                        PersonReservation.time_range.op("&&")(t_range),
                        (PersonReservation.session_id.is_(None))
                        | (PersonReservation.session_id != session.id),
                    )
                )
            )
            if t_busy:
                warnings.append(f"老师 {target_teacher.name} 在指定时段已有其他排课冲突")
            else:
                # 校验学生冲突
                conflict_sids = []
                for sid in student_ids:
                    s_busy = db.scalar(
                        select(PersonReservation.id).where(
                            and_(
                                PersonReservation.person_type == "student",
                                PersonReservation.person_id == sid,
                                PersonReservation.status == "active",
                                PersonReservation.time_range.op("&&")(t_range),
                                (PersonReservation.session_id.is_(None))
                                | (PersonReservation.session_id != session.id),
                            )
                        )
                    )
                    if s_busy:
                        conflict_sids.append(sid)

                price_alert = None
                if target_teacher.tier != session.teacher.tier:
                    price_alert = (
                        f"价格变动预警：原老师({session.teacher.name})为 {session.teacher.tier}，"
                        f"新老师({target_teacher.name})为 {target_teacher.tier}，换老师会导致学生课时费变动！"
                    )

                same_time = t_start == session.start_time and t_end == session.end_time
                time_desc = (
                    "原时段不变"
                    if same_time
                    else f"改至 {t_start.astimezone(tz).strftime('%Y-%m-%d %H:%M')}-{t_end.astimezone(tz).strftime('%H:%M')}"
                )
                conflict_names = [student_name_map[sid] for sid in conflict_sids]

                _add_option(
                    {
                        "tier": "A_TARGETED_REQUEST",
                        "title": (
                            f"指定申请方案（{time_desc}，教室 {target_room.code}，任课老师 {target_teacher.name}"
                            + (f"，{'、'.join(conflict_names)} 冲突转请假待补" if conflict_names else "")
                            + "）"
                        ),
                        "action": "reschedule_with_leave" if conflict_sids else "swap_classroom",
                        "new_classroom_id": target_room.id,
                        "new_classroom_code": target_room.code,
                        "new_teacher_id": target_teacher.id,
                        "new_teacher_name": target_teacher.name,
                        "new_start_time": t_start.isoformat(),
                        "new_end_time": t_end.isoformat(),
                        "conflicting_student_ids": conflict_sids,
                        "conflicting_student_names": conflict_names,
                        "price_alert": price_alert,
                        "score": 200 - 15 * len(conflict_sids),
                        "notes": [
                            "完全匹配申请人指定目标且通过全部硬约束校验",
                            f"教室 {target_room.code} 容量 {target_room.capacity} 人（满足 {headcount} 人需求）",
                        ]
                        + ([price_alert] if price_alert else []),
                    }
                )

    # 判断诉求意图：是否为纯换教室诉求 vs 老师请假/代课/改期诉求
    is_room_change_intent = bool(preferred_classroom_code) or any(
        k in reason for k in ("空调", "教室", "换房", "换到", "换至", "挪到")
    )
    is_teacher_leave_intent = bool(preferred_teacher_name) or any(
        k in reason for k in ("看病", "有事", "请假", "代课", "来不了", "换老师")
    )
    # 若仅含“老师”但实为“老师申请换教室”，不误触发换代课老师
    if not is_room_change_intent and "老师" in reason:
        is_teacher_leave_intent = True

    candidate_dates = [base_date]
    if (
        not (is_room_change_intent and not is_teacher_leave_intent)
        and preferred_period == "morning"
        and base_date == now.date()
        and now.hour >= 10
    ):
        warnings.append(
            f"当前时间已为 {now.strftime('%H:%M')}，今日上午(08:00-12:00)已不足 2 小时完整课时，已自动补充明日上午备选方案。"
        )
        candidate_dates.append(base_date + timedelta(days=1))

    # ==================== 1. 方案 A1：原时段平替其他可用空教室（展示多间候选而非仅第 1 间） ====================
    if is_room_change_intent:
        alt_rooms = find_available_classrooms(
            db,
            session.start_time,
            session.end_time,
            min_capacity=headcount,
            requires_multimedia=session.requires_multimedia,
            exclude_session_id=session.id,
        )
        alt_rooms = [r for r in alt_rooms if r.id != session.classroom_id]
        if alt_rooms:
            orig_suite_map = _get_daily_suite_reservations(
                db, orig_date, exclude_session_id=session.id
            )
            scored_rooms = []
            for idx, r_cand in enumerate(alt_rooms):
                n_ivs = _neighbor_intervals_for_room(orig_suite_map, r_cand)
                aligned = any(ns == orig_sh and ne == orig_eh for ns, ne in n_ivs)
                cand_bonus = 10 if aligned else 0
                r_notes = [
                    "师生时间零扰动",
                    f"容量 {r_cand.capacity} 人满足 {headcount} 人需求",
                ]
                if aligned:
                    r_notes.append("套房里外间起止对齐减少穿行干扰(+10)")
                scored_rooms.append((150 + cand_bonus, -idx, r_cand, r_notes))

            scored_rooms.sort(key=lambda x: (x[0], x[1]), reverse=True)
            for r_score, _neg_idx, r_cand, r_notes in scored_rooms[:4]:
                _add_option(
                    {
                        "tier": "A_ROOM_SWAP",
                        "title": f"方案 A（时间老师不变，平移至空教室 {r_cand.code}）",
                        "action": "swap_classroom",
                        "new_classroom_id": r_cand.id,
                        "new_classroom_code": r_cand.code,
                        "new_teacher_id": session.teacher_id,
                        "new_start_time": session.start_time.isoformat(),
                        "new_end_time": session.end_time.isoformat(),
                        "conflicting_student_ids": [],
                        "price_alert": None,
                        "score": r_score,
                        "notes": r_notes,
                    }
                )
        elif session.requires_multimedia:
            # 真实教培兜底：当唯一多媒体投屏教室突发空调/设施故障时，自动提供空调正常的普通空教室降级白板授课方案
            fallback_rooms = [
                r
                for r in find_available_classrooms(
                    db,
                    session.start_time,
                    session.end_time,
                    min_capacity=headcount,
                    requires_multimedia=False,
                    exclude_session_id=session.id,
                )
                if r.id != session.classroom_id
            ]
            for r_cand in fallback_rooms[:2]:
                _add_option(
                    {
                        "tier": "A_ROOM_SWAP_NO_MM",
                        "title": f"方案 A（应急降级无投屏：时间老师不变，平移至空调正常教室 {r_cand.code} 改用白板授课）",
                        "action": "swap_classroom",
                        "new_classroom_id": r_cand.id,
                        "new_classroom_code": r_cand.code,
                        "new_teacher_id": session.teacher_id,
                        "new_start_time": session.start_time.isoformat(),
                        "new_end_time": session.end_time.isoformat(),
                        "conflicting_student_ids": [],
                        "price_alert": None,
                        "score": 140,
                        "notes": [
                            "唯一投屏教室故障应急兜底（需改用白板授课）",
                            f"师生时间零扰动，教室 {r_cand.code} 容量 {r_cand.capacity} 人满足需求",
                        ],
                    }
                )

    # ==================== 2. 方案 A2：原时段同科目老师代课 ====================
    if is_teacher_leave_intent:
        same_subject_teachers = db.scalars(
            select(Teacher).where(
                Teacher.subject == session.subject,
                Teacher.id != session.teacher_id,
            )
        ).all()
        session_range = make_time_range(session.start_time, session.end_time)
        for sub_t in same_subject_teachers:
            busy_session = db.scalar(
                select(ClassSession).where(
                    and_(
                        ClassSession.teacher_id == sub_t.id,
                        ClassSession.status != "cancelled",
                        ClassSession.start_time < session.end_time,
                        ClassSession.end_time > session.start_time,
                    )
                )
            )
            busy_lock = db.scalar(
                select(PersonReservation.id).where(
                    and_(
                        PersonReservation.person_type == "teacher",
                        PersonReservation.person_id == sub_t.id,
                        PersonReservation.status == "active",
                        PersonReservation.time_range.op("&&")(session_range),
                    )
                )
            )
            if not busy_session and not busy_lock:
                price_alert = None
                if sub_t.tier != session.teacher.tier:
                    price_alert = (
                        f"价格变动预警：原老师({session.teacher.name})为 {session.teacher.tier}，"
                        f"代课老师({sub_t.name})为 {sub_t.tier}，换老师会导致学生课时费变动！"
                    )
                _add_option(
                    {
                        "tier": "A_TEACHER_SWAP",
                        "title": f"方案 A（原时段不变，由同科目 {sub_t.name} 老师代课）",
                        "action": "swap_teacher",
                        "new_classroom_id": session.classroom_id,
                        "new_classroom_code": session.classroom.code,
                        "new_teacher_id": sub_t.id,
                        "new_teacher_name": sub_t.name,
                        "new_start_time": session.start_time.isoformat(),
                        "new_end_time": session.end_time.isoformat(),
                        "conflicting_student_ids": [],
                        "price_alert": price_alert,
                        "score": 120 if not price_alert else 95,
                        "notes": ["学生无需调整时间", price_alert or "老师档次一致，费用无变化"],
                    }
                )

    # ==================== 3. 方案 B & C：改期全员无冲突 / 最小代价拆分 ====================
    if not (is_room_change_intent and not is_teacher_leave_intent and len(options) >= 2):
        for d in candidate_dates:
            daily = get_person_daily_sessions(
                db,
                target_date=d,
                teacher_id=session.teacher_id,
                student_ids=student_ids,
                exclude_session_id=session.id,
            )
            suite_map = _get_daily_suite_reservations(db, d, exclude_session_id=session.id)

            for sh, eh, period in STANDARD_SLOTS:
                if preferred_period != "any" and period != preferred_period:
                    continue
                cand_start = datetime.combine(d, time(sh, 0), tzinfo=tz)
                cand_end = datetime.combine(d, time(eh, 0), tzinfo=tz)
                if cand_start <= now:
                    continue

                if any(_overlaps(cand_start, cand_end, s.start_time, s.end_time) for s in daily["teacher"]):
                    continue

                avail_rooms = find_available_classrooms(
                    db,
                    cand_start,
                    cand_end,
                    min_capacity=headcount,
                    requires_multimedia=session.requires_multimedia,
                    exclude_session_id=session.id,
                )
                if not avail_rooms:
                    continue

                conflicting_sids = []
                student_intervals = []
                for sid in student_ids:
                    stu_sessions = daily["students"].get(sid, [])
                    if any(_overlaps(cand_start, cand_end, s.start_time, s.end_time) for s in stu_sessions):
                        conflicting_sids.append(sid)
                    else:
                        for s in stu_sessions:
                            student_intervals.append(
                                (s.start_time.astimezone(tz).hour, s.end_time.astimezone(tz).hour)
                            )

                teacher_intervals = [
                    (s.start_time.astimezone(tz).hour, s.end_time.astimezone(tz).hour)
                    for s in daily["teacher"]
                ]

                best_room = avail_rooms[0]
                best_score = -10**9
                best_score_notes: list[str] = []
                for r_idx, cand_room in enumerate(avail_rooms):
                    if (
                        cand_room.has_multimedia
                        and not session.requires_multimedia
                        and any(not r.has_multimedia for r in avail_rooms)
                    ):
                        continue
                    neighbor_ivs = _neighbor_intervals_for_room(suite_map, cand_room)
                    c_score, c_notes = score_candidate_slot(
                        sh,
                        eh,
                        teacher_intervals + student_intervals,
                        same_suite_neighbor_intervals=neighbor_ivs,
                    )
                    # 若指定了期望教室且该槽位该教室恰好空闲，同样优先命中期望教室
                    if preferred_classroom_code and cand_room.code == preferred_classroom_code:
                        c_score += 25
                        c_notes = ["命中申请人指定教室"] + c_notes
                    if c_score > best_score or (c_score == best_score and r_idx == 0):
                        best_room = cand_room
                        best_score = c_score
                        best_score_notes = c_notes

                if best_score == -10**9:
                    neighbor_ivs = _neighbor_intervals_for_room(suite_map, best_room)
                    best_score, best_score_notes = score_candidate_slot(
                        sh,
                        eh,
                        teacher_intervals + student_intervals,
                        same_suite_neighbor_intervals=neighbor_ivs,
                    )

                if not conflicting_sids:
                    _add_option(
                        {
                            "tier": "B_RESCHEDULE_ALL",
                            "title": f"方案 B（全员无冲突改期至 {d} {sh:02d}:00-{eh:02d}:00，教室 {best_room.code}）",
                            "action": "reschedule",
                            "new_classroom_id": best_room.id,
                            "new_classroom_code": best_room.code,
                            "new_teacher_id": session.teacher_id,
                            "new_start_time": cand_start.isoformat(),
                            "new_end_time": cand_end.isoformat(),
                            "conflicting_student_ids": [],
                            "price_alert": None,
                            "score": best_score + 20,
                            "notes": best_score_notes or ["全员时间无冲突"],
                        }
                    )
                elif len(conflicting_sids) < len(student_ids):
                    names = [student_name_map[sid] for sid in conflicting_sids]
                    _add_option(
                        {
                            "tier": "C_PARTIAL_SPLIT",
                            "title": (
                                f"方案 C（最小代价拆分：{d} {sh:02d}:00-{eh:02d}:00 教室 {best_room.code}，"
                                f"{'、'.join(names)} 自动标记请假免计费并挂起补进度）"
                            ),
                            "action": "reschedule_with_leave",
                            "new_classroom_id": best_room.id,
                            "new_classroom_code": best_room.code,
                            "new_teacher_id": session.teacher_id,
                            "new_start_time": cand_start.isoformat(),
                            "new_end_time": cand_end.isoformat(),
                            "conflicting_student_ids": conflicting_sids,
                            "conflicting_student_names": names,
                            "price_alert": (
                                "专业老师小班提示：请假人数变动将导致其余出勤学生均摊单价小幅上调"
                                if session.teacher.tier == "pro" and session.class_mode == "small_class"
                                else None
                            ),
                            "score": best_score - 15 * len(conflicting_sids),
                            "notes": [f"冲突学生: {'、'.join(names)}（免收费+下节补进度）"] + best_score_notes,
                        }
                    )

    options.sort(key=lambda o: o["score"], reverse=True)
    return {
        "session_id": session.id,
        "subject": session.subject,
        "teacher_name": session.teacher.name,
        "original_time": f"{session.start_time.astimezone(tz).strftime('%Y-%m-%d %H:%M')}-{session.end_time.astimezone(tz).strftime('%H:%M')}",
        "original_classroom": session.classroom.code,
        "preferred_classroom_code": preferred_classroom_code,
        "affected_students": [
            {"id": r.student_id, "name": r.student.name, "enrollment_type": r.enrollment_type}
            for r in session.records
        ],
        "warnings": warnings,
        "options": options[:6],
    }


def _ensure_teacher_from_spec(db: Session, teacher_id: int | None, new_teacher_spec: dict | None) -> int:
    """若草案携带待自动建档的新老师规格，在当前事务内幂等建档并返回 teacher_id"""
    if teacher_id is not None:
        return int(teacher_id)
    if not new_teacher_spec:
        raise ValidationError("排课草案缺少有效的 teacher_id 或新老师建档信息")

    existing = db.scalar(select(Teacher).where(Teacher.name == new_teacher_spec["name"]))
    if existing:
        return existing.id

    t = Teacher(
        name=new_teacher_spec["name"],
        subject=new_teacher_spec.get("subject", "全科"),
        tier=new_teacher_spec.get("tier", "part_time"),
        payout_strategy=new_teacher_spec.get("payout_strategy", "headcount_tiered"),
        payout_config=new_teacher_spec.get(
            "payout_config",
            {"one_on_one": 200, "small_class_base": 250},
        ),
    )
    db.add(t)
    db.flush()
    return t.id


def _ensure_students_from_spec(
    db: Session,
    existing_ids: list[int],
    new_students_spec: list[dict] | None,
) -> list[int]:
    """若草案携带待自动建档的新学生规格列表，在当前事务内幂等建档并返回完整 student_ids"""
    final_ids = [int(sid) for sid in existing_ids]
    for spec in new_students_spec or []:
        existing = db.scalar(select(Student).where(Student.name == spec["name"]))
        if existing:
            if existing.id not in final_ids:
                final_ids.append(existing.id)
        else:
            s = Student(
                name=spec["name"],
                grade_level=spec.get("grade_level") or "初二",
                parent_contact=spec.get("parent_contact") or f"{spec['name']}家长",
            )
            db.add(s)
            db.flush()
            final_ids.append(s.id)
    return final_ids


def create_action_draft(
    db: Session,
    action_type: str,
    summary: str,
    payload: dict,
    validation_report: dict,
    thread_id: str | None = None,
    supersede_draft_id: str | None = None,
) -> AgentActionDraft:
    """
    将 Agent 拟执行的写操作冻结为待审批草案，强制 Human-in-the-Loop：
    若多轮对话中用户修订了上一轮尚未审批的方案（传入 supersede_draft_id），在同一事务内自动将旧 pending 草案置为 rejected（已替换）。
    """
    if supersede_draft_id:
        old_draft = db.get(AgentActionDraft, supersede_draft_id)
        if old_draft and old_draft.status == "pending":
            if thread_id is None or old_draft.thread_id in (None, thread_id):
                old_draft.status = "rejected"
                old_report = dict(old_draft.validation_report_json or {})
                old_report["superseded_by_new_request"] = True
                old_draft.validation_report_json = old_report

    draft = AgentActionDraft(
        thread_id=thread_id,
        action_type=action_type,
        summary=summary,
        payload_json=payload,
        validation_report_json=validation_report,
        status="pending",
    )
    db.add(draft)
    db.commit()
    db.refresh(draft)
    return draft


def commit_action_draft(db: Session, draft_id: str, selected_option_index: int = 0) -> dict:
    """管理员确认草案后，在单一数据库事务内原子落库（含自动建档、室+师+生 GiST 占用锁）并生成微信通知文案"""
    draft = db.scalar(
        select(AgentActionDraft).where(AgentActionDraft.id == draft_id).with_for_update()
    )
    if not draft:
        raise ResourceNotFoundError(f"草案 ID={draft_id} 不存在")
    if draft.status != "pending":
        raise ValidationError(f"草案当前状态为 {draft.status}，无法重复执行")

    tz = settings.tz

    if draft.action_type == "onboard_entities":
        p = draft.payload_json
        created_classrooms = []
        created_teachers = []
        created_students = []

        for c_spec in p.get("new_classrooms", []):
            dup = db.scalar(select(Classroom).where(Classroom.code == c_spec["code"]))
            if dup:
                raise ClassroomConflictError(f"教室编号 {c_spec['code']} 已存在")
            room = Classroom(
                code=c_spec["code"],
                suite_name=c_spec.get("suite_name", "新增套房"),
                room_position=c_spec.get("room_position", "outer"),
                capacity=int(c_spec.get("capacity", 8)),
                has_multimedia=bool(c_spec.get("has_multimedia", False)),
                ac_status="normal",
            )
            db.add(room)
            db.flush()
            created_classrooms.append({"id": room.id, "code": room.code})

        for t_spec in p.get("new_teachers", []):
            tid = _ensure_teacher_from_spec(db, None, t_spec)
            created_teachers.append({"id": tid, "name": t_spec["name"]})

        for s_spec in p.get("new_students", []):
            sids = _ensure_students_from_spec(db, [], [s_spec])
            created_students.append({"id": sids[0], "name": s_spec["name"]})

        draft.status = "confirmed"
        db.commit()
        return {
            "draft_id": draft.id,
            "status": "confirmed",
            "created_classrooms": created_classrooms,
            "created_teachers": created_teachers,
            "created_students": created_students,
        }

    if draft.action_type == "reschedule":
        options = draft.validation_report_json.get("options", [])
        if not options or selected_option_index < 0 or selected_option_index >= len(options):
            raise ValidationError("所选重排方案索引无效")
        chosen = options[selected_option_index]
        session_id = draft.payload_json["session_id"]
        session = db.scalar(
            select(ClassSession).where(ClassSession.id == session_id).with_for_update()
        )
        if not session:
            raise ResourceNotFoundError(f"课次 ID={session_id} 不存在")
        if session.status != "scheduled":
            raise ValidationError(
                f"课次 ID={session.id} 当前状态为 '{session.status}'，禁止对已完课或已取消课次执行调课/换老师，以免破坏财务计费一致性"
            )
        if session.payout_id is not None or any(r.bill_id is not None for r in session.records):
            raise BillingError(f"课次 ID={session.id} 已关联结算单据，请先红冲作废后再调课")

        new_start = datetime.fromisoformat(chosen["new_start_time"])
        new_end = datetime.fromisoformat(chosen["new_end_time"])
        new_teacher = db.get(Teacher, chosen["new_teacher_id"])
        if not new_teacher:
            raise ResourceNotFoundError(f"老师 ID={chosen['new_teacher_id']} 不存在")

        release_session_reservation(db, session.id)
        release_session_person_reservations(db, session.id)

        note_text = f"{session.subject} ({new_teacher.name})"
        create_reservation(
            db,
            classroom_id=chosen["new_classroom_id"],
            reserve_type="session",
            start_time=new_start,
            end_time=new_end,
            session_id=session.id,
            note=note_text,
            auto_commit=False,
        )
        create_person_reservation(
            db,
            person_type="teacher",
            person_id=new_teacher.id,
            start_time=new_start,
            end_time=new_end,
            session_id=session.id,
            note=note_text,
            person_label=new_teacher.name,
            auto_commit=False,
        )

        session.classroom_id = chosen["new_classroom_id"]
        session.teacher_id = new_teacher.id
        session.start_time = new_start
        session.end_time = new_end

        conflict_ids = set(chosen.get("conflicting_student_ids", []))
        for rec in session.records:
            if rec.student_id in conflict_ids:
                rec.attendance_status = "leave"
                rec.billable_amount = Decimal("0.00")
                rec.catchup_status = "pending"
                rec.missed_topic = f"调课冲突待补({session.subject})"
            elif rec.attendance_status != "leave":
                create_person_reservation(
                    db,
                    person_type="student",
                    person_id=rec.student_id,
                    start_time=new_start,
                    end_time=new_end,
                    session_id=session.id,
                    note=note_text,
                    person_label=rec.student.name,
                    auto_commit=False,
                )

        draft.status = "confirmed"
        db.commit()

        notice = (
            f"【调课通知】各位家长好，原定 {draft.validation_report_json.get('original_time')} "
            f"的 {session.subject} 课调整至 "
            f"{new_start.astimezone(tz).strftime('%Y-%m-%d %H:%M')}-{new_end.astimezone(tz).strftime('%H:%M')}，"
            f"任课老师：{new_teacher.name}，上课教室：{chosen['new_classroom_code']}。"
        )
        if chosen.get("conflicting_student_names"):
            notice += (
                f" {'、'.join(chosen['conflicting_student_names'])} 同学因时间冲突本次免计费，"
                "下节课将由老师抽空补齐进度，请知悉！"
            )
        return {
            "draft_id": draft.id,
            "status": "confirmed",
            "chosen_option": chosen,
            "wechat_notice": notice,
        }

    elif draft.action_type == "external_rental":
        p = draft.payload_json
        res = create_reservation(
            db,
            classroom_id=p["classroom_id"],
            reserve_type="external_rental",
            start_time=datetime.fromisoformat(p["start_time"]),
            end_time=datetime.fromisoformat(p["end_time"]),
            note=p.get("note", "外部出租"),
            auto_commit=False,
        )
        draft.status = "confirmed"
        db.commit()
        return {"draft_id": draft.id, "status": "confirmed", "reservation_id": res.id}

    elif draft.action_type == "attendance":
        from app.services.attendance_service import submit_session_attendance

        p = draft.payload_json
        result = submit_session_attendance(
            db,
            session_id=p["session_id"],
            topic_taught=p["topic_taught"],
            entries=p["entries"],
            caught_up_record_ids=p.get("caught_up_record_ids", []),
            idempotency_key=f"draft-{draft.id}",
        )
        draft.status = "confirmed"
        db.commit()
        return {"draft_id": draft.id, "status": "confirmed", "attendance_result": result}

    elif draft.action_type == "create_session":
        p = draft.payload_json
        st = datetime.fromisoformat(p["start_time"])
        et = datetime.fromisoformat(p["end_time"])

        teacher_id = _ensure_teacher_from_spec(
            db, p.get("teacher_id"), p.get("auto_onboard_teacher")
        )
        student_ids = _ensure_students_from_spec(
            db, p.get("student_ids", []), p.get("auto_onboard_students")
        )
        class_mode = p.get("class_mode") or ("one_on_one" if len(student_ids) == 1 else "small_class")

        sess = create_scheduled_session(
            db,
            subject=p["subject"],
            class_mode=class_mode,
            teacher_id=teacher_id,
            classroom_id=p["classroom_id"],
            start_time=st,
            end_time=et,
            student_ids=student_ids,
            requires_multimedia=bool(p.get("requires_multimedia", False)),
            auto_commit=False,
        )
        draft.status = "confirmed"
        db.commit()
        stu_names = [rec.student.name for rec in sess.records]
        notice = (
            f"【排课通知】{sess.subject} 课已排定："
            f"{st.astimezone(tz).strftime('%Y-%m-%d %H:%M')}-{et.astimezone(tz).strftime('%H:%M')}，"
            f"任课老师：{sess.teacher.name}，教室：{sess.classroom.code}，"
            f"学生：{'、'.join(stu_names)}。"
        )
        return {
            "draft_id": draft.id,
            "status": "confirmed",
            "session_id": sess.id,
            "wechat_notice": notice,
        }

    elif draft.action_type == "batch_schedule":
        p = draft.payload_json
        assignments = p.get("assignments", [])
        if not assignments:
            raise ValidationError("批量排课草案中没有可执行的排课项")
        created_ids: list[int] = []
        lines: list[str] = []
        for item in assignments:
            st = datetime.fromisoformat(item["start_time"])
            et = datetime.fromisoformat(item["end_time"])
            t_id = _ensure_teacher_from_spec(
                db, item.get("teacher_id"), item.get("auto_onboard_teacher")
            )
            s_ids = _ensure_students_from_spec(
                db, item.get("student_ids", []), item.get("auto_onboard_students")
            )
            sess = create_scheduled_session(
                db,
                subject=item["subject"],
                class_mode=item["class_mode"],
                teacher_id=t_id,
                classroom_id=item["classroom_id"],
                start_time=st,
                end_time=et,
                student_ids=s_ids,
                requires_multimedia=bool(item.get("requires_multimedia", False)),
                auto_commit=False,
            )
            created_ids.append(sess.id)
            lines.append(
                f"- {item['time_window']} {sess.subject}（{sess.teacher.name} / {sess.classroom.code}）"
            )
        draft.status = "confirmed"
        db.commit()
        notice = f"【批量排课通知】{p.get('target_date', '')} 共排定 {len(created_ids)} 节课：\n" + "\n".join(lines)
        return {
            "draft_id": draft.id,
            "status": "confirmed",
            "committed_session_ids": created_ids,
            "wechat_notice": notice,
        }

    elif draft.action_type == "drop_in":
        from app.services.attendance_service import enroll_drop_in_student

        p = draft.payload_json
        s_ids = _ensure_students_from_spec(
            db,
            [p["student_id"]] if p.get("student_id") else [],
            [p["auto_onboard_student"]] if p.get("auto_onboard_student") else None,
        )
        rec = enroll_drop_in_student(db, session_id=p["session_id"], student_id=s_ids[0])
        draft.status = "confirmed"
        db.commit()
        sess = rec.session
        notice = (
            f"【插班确认】{rec.student.name} 同学已临时加入 "
            f"{sess.start_time.astimezone(tz).strftime('%Y-%m-%d %H:%M')} {sess.subject} 课（教室 {sess.classroom.code}）。"
        )
        return {
            "draft_id": draft.id,
            "status": "confirmed",
            "record_id": rec.id,
            "wechat_notice": notice,
        }

    elif draft.action_type == "cancel_session":
        p = draft.payload_json
        sess = cancel_scheduled_session(
            db,
            session_id=p["session_id"],
            reason=p.get("reason", "教务取消排课"),
            auto_commit=False,
        )
        draft.status = "confirmed"
        db.commit()
        notice = (
            f"【停课取消通知】原定 {sess.start_time.astimezone(tz).strftime('%Y-%m-%d %H:%M')} "
            f"的 {sess.subject} 课（{sess.teacher.name} 老师）已取消，原因：{p.get('reason', '教务调整')}。"
        )
        return {
            "draft_id": draft.id,
            "status": "confirmed",
            "session_id": sess.id,
            "wechat_notice": notice,
        }

    elif draft.action_type == "ac_maintenance":
        p = draft.payload_json
        classroom = db.get(Classroom, p["classroom_id"])
        if not classroom:
            raise ResourceNotFoundError(f"教室 ID={p['classroom_id']} 不存在")
        classroom.ac_status = p["ac_status"]
        draft.status = "confirmed"
        db.commit()
        return {
            "draft_id": draft.id,
            "status": "confirmed",
            "classroom_code": classroom.code,
            "ac_status": classroom.ac_status,
        }

    raise ValidationError(f"暂不支持自动提交草案类型: {draft.action_type}")
