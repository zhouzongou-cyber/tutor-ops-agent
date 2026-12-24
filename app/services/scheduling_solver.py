from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from sqlalchemy import and_, select
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.exceptions import ResourceNotFoundError, ValidationError
from app.models.domain import (
    ClassSession,
    Classroom,
    ClassroomReservation,
    PersonReservation,
    SessionRecord,
    Student,
    Teacher,
)

# 真实教培硬约束：08:00-20:00，每节2小时，避开 12:00-13:00 午饭 & 17:00-18:00 晚饭
STANDARD_SLOTS: list[tuple[int, int, str]] = [
    (8, 10, "morning"),
    (10, 12, "morning"),
    (13, 15, "afternoon"),
    (15, 17, "afternoon"),
    (18, 20, "evening"),
]

MEAL_WINDOWS: list[tuple[time, time]] = [
    (time(12, 0), time(13, 0)),
    (time(17, 0), time(18, 0)),
]


def ensure_aware_datetime(dt: datetime) -> datetime:
    """防御无时区(naive) datetime 在 UTC 容器中发生静默偏移：统一按机构标准时区解释并转换"""
    if dt.tzinfo is None:
        return dt.replace(tzinfo=settings.tz)
    return dt.astimezone(settings.tz)


def validate_meal_and_operating_hours(start_time: datetime, end_time: datetime) -> None:
    """校验是否落入 08:00-20:00、单节固定 2 小时、且未侵占午饭/晚饭禁排窗口"""
    local_start = ensure_aware_datetime(start_time)
    local_end = ensure_aware_datetime(end_time)

    if local_start >= local_end:
        raise ValidationError("排课开始时间必须早于结束时间")
    if local_start.date() != local_end.date():
        raise ValidationError("单节课程不允许跨天排课")
    if local_start.time() < time(8, 0) or local_end.time() > time(20, 0):
        raise ValidationError("上课时间必须在 08:00 至 20:00 之间")
    if (local_end - local_start) != timedelta(hours=2):
        raise ValidationError(
            "单节课程时长固定为 2 小时（标准槽位：08:00-10:00, 10:00-12:00, 13:00-15:00, 15:00-17:00, 18:00-20:00）"
        )

    for meal_start, meal_end in MEAL_WINDOWS:
        if local_start.time() < meal_end and local_end.time() > meal_start:
            raise ValidationError(
                f"排课时间 {local_start.strftime('%H:%M')}-{local_end.strftime('%H:%M')} "
                f"侵占了用餐禁排窗口 ({meal_start.strftime('%H:%M')}-{meal_end.strftime('%H:%M')})"
            )


def classify_half_day(hour: int) -> str:
    if hour < 12:
        return "morning"
    if hour < 17:
        return "afternoon"
    return "evening"


def score_candidate_slot(
    candidate_start_hour: int,
    candidate_end_hour: int,
    existing_person_intervals: list[tuple[int, int]],
    same_suite_neighbor_intervals: list[tuple[int, int]] | None = None,
) -> tuple[int, list[str]]:
    """
    软约束紧凑度打分函数（基准 100）：
    1. 同半天无缝紧邻加分 (+30)：满足两节课无课间休息、集中在同半天
    2. 跨半天大空窗惩罚 (-25)：避免早 8 点 + 下午 3 点碎片化排课
    3. 套房里外间起止对齐加分 (+10)：减少穿行外间干扰
    """
    score = 100
    reasons: list[str] = []
    cand_period = classify_half_day(candidate_start_hour)

    for s_h, e_h in existing_person_intervals:
        if e_h == candidate_start_hour or candidate_end_hour == s_h:
            score += 30
            reasons.append("与当日已有课程无缝连排(+30)")
        elif classify_half_day(s_h) == cand_period:
            score += 10
            reasons.append("同半天集中排课(+10)")
        else:
            gap = min(abs(candidate_start_hour - e_h), abs(s_h - candidate_end_hour))
            if gap >= 3:
                score -= 25
                reasons.append(f"跨半天大空窗({gap}h)(-25)")
            else:
                score -= 10
                reasons.append("跨时段排课(-10)")

    if same_suite_neighbor_intervals:
        for ns, ne in same_suite_neighbor_intervals:
            if ns == candidate_start_hour and ne == candidate_end_hour:
                score += 10
                reasons.append("套房里外间起止对齐减少穿行干扰(+10)")
                break

    return score, reasons


def get_person_daily_sessions(
    db: Session,
    target_date: date,
    teacher_id: int | None = None,
    student_ids: list[int] | None = None,
    exclude_session_id: int | None = None,
) -> dict:
    """获取老师和指定学生在某日的已有未取消课次"""
    tz = settings.tz
    day_start = datetime.combine(target_date, time(0, 0), tzinfo=tz)
    day_end = datetime.combine(target_date, time(23, 59, 59), tzinfo=tz)

    result: dict = {"teacher": [], "students": {}}

    if teacher_id is not None:
        conds = [
            ClassSession.teacher_id == teacher_id,
            ClassSession.status != "cancelled",
            ClassSession.start_time >= day_start,
            ClassSession.start_time <= day_end,
        ]
        if exclude_session_id is not None:
            conds.append(ClassSession.id != exclude_session_id)
        result["teacher"] = list(db.scalars(select(ClassSession).where(and_(*conds))).all())

    if student_ids:
        for sid in student_ids:
            conds = [
                SessionRecord.student_id == sid,
                SessionRecord.attendance_status != "leave",
                ClassSession.status != "cancelled",
                ClassSession.start_time >= day_start,
                ClassSession.start_time <= day_end,
            ]
            if exclude_session_id is not None:
                conds.append(ClassSession.id != exclude_session_id)
            stmt = (
                select(ClassSession)
                .join(SessionRecord, SessionRecord.session_id == ClassSession.id)
                .where(and_(*conds))
            )
            result["students"][sid] = list(db.scalars(stmt).all())

    return result


@dataclass
class BatchCourseTask:
    task_id: str
    teacher_id: int
    student_ids: list[int]
    min_capacity: int
    requires_multimedia: bool = False


def optimize_daily_schedule_ortools(
    tasks: list[BatchCourseTask],
    classrooms: list[dict],
    blocked_teacher_slots: dict[int, set[int]] | None = None,
    blocked_room_slots: dict[int, set[int]] | None = None,
    blocked_student_slots: dict[int, set[int]] | None = None,
) -> list[dict]:
    """
    Google OR-Tools CP-SAT 单日多节课全局约束求解器：
    - 硬约束：师/生/室 同槽位不冲突（含既有已排课占用）、容量与投屏匹配、排除外租与空调故障
    - 目标函数：优先最小化每个学生当日槽位跨度（驱动同半天紧凑连排），次级减少大教室/投屏教室资源浪费
    """
    blocked_teacher_slots = blocked_teacher_slots or {}
    blocked_room_slots = blocked_room_slots or {}
    blocked_student_slots = blocked_student_slots or {}

    if not tasks:
        return []

    try:
        from ortools.sat.python import cp_model
    except ImportError:
        return _greedy_fallback_solver(
            tasks, classrooms, blocked_teacher_slots, blocked_room_slots, blocked_student_slots
        )

    model = cp_model.CpModel()
    num_slots = len(STANDARD_SLOTS)
    x = {}
    room_waste_terms = []

    for t_idx, task in enumerate(tasks):
        valid_vars = []
        for r_idx, room in enumerate(classrooms):
            if room["ac_status"] != "normal" or room["capacity"] < task.min_capacity:
                continue
            if task.requires_multimedia and not room["has_multimedia"]:
                continue
            for s_idx in range(num_slots):
                if s_idx in blocked_teacher_slots.get(task.teacher_id, set()):
                    continue
                if s_idx in blocked_room_slots.get(room["id"], set()):
                    continue
                if any(s_idx in blocked_student_slots.get(sid, set()) for sid in task.student_ids):
                    continue
                var = model.NewBoolVar(f"x_t{t_idx}_r{r_idx}_s{s_idx}")
                x[(t_idx, r_idx, s_idx)] = var
                valid_vars.append(var)

                mm_waste = 5 if (room["has_multimedia"] and not task.requires_multimedia) else 0
                cap_slack = max(0, min(10, int(room["capacity"]) - int(task.min_capacity)))
                if mm_waste + cap_slack > 0:
                    room_waste_terms.append((mm_waste + cap_slack) * var)

        if not valid_vars:
            return []
        model.Add(sum(valid_vars) == 1)

    for r_idx in range(len(classrooms)):
        for s_idx in range(num_slots):
            vars_here = [
                x[(t_idx, r_idx, s_idx)]
                for t_idx in range(len(tasks))
                if (t_idx, r_idx, s_idx) in x
            ]
            if len(vars_here) > 1:
                model.Add(sum(vars_here) <= 1)

    for tid in {t.teacher_id for t in tasks}:
        for s_idx in range(num_slots):
            vars_here = [
                x[(t_idx, r_idx, s_idx)]
                for t_idx, t in enumerate(tasks)
                if t.teacher_id == tid
                for r_idx in range(len(classrooms))
                if (t_idx, r_idx, s_idx) in x
            ]
            if len(vars_here) > 1:
                model.Add(sum(vars_here) <= 1)

    span_penalties = []
    for sid in {sid for t in tasks for sid in t.student_ids}:
        student_slot_used = []
        for s_idx in range(num_slots):
            vars_here = [
                x[(t_idx, r_idx, s_idx)]
                for t_idx, t in enumerate(tasks)
                if sid in t.student_ids
                for r_idx in range(len(classrooms))
                if (t_idx, r_idx, s_idx) in x
            ]
            if len(vars_here) > 1:
                model.Add(sum(vars_here) <= 1)
            if vars_here:
                used = model.NewBoolVar(f"stu_{sid}_s{s_idx}")
                model.Add(sum(vars_here) == used)
                student_slot_used.append((s_idx, used))

        fixed_slots = sorted(s for s in blocked_student_slots.get(sid, set()) if 0 <= s < num_slots)
        if len(student_slot_used) + len(fixed_slots) >= 2 and student_slot_used:
            min_s = model.NewIntVar(0, num_slots - 1, f"min_s_{sid}")
            max_s = model.NewIntVar(0, num_slots - 1, f"max_s_{sid}")
            for s_idx, used in student_slot_used:
                model.Add(min_s <= s_idx).OnlyEnforceIf(used)
                model.Add(max_s >= s_idx).OnlyEnforceIf(used)
            for fixed_idx in fixed_slots:
                model.Add(min_s <= fixed_idx)
                model.Add(max_s >= fixed_idx)
            span = model.NewIntVar(0, num_slots - 1, f"span_{sid}")
            model.Add(span == max_s - min_s)
            span_penalties.append(span)

    objective_terms = [100 * sp for sp in span_penalties] + room_waste_terms
    if objective_terms:
        model.Minimize(sum(objective_terms))

    solver = cp_model.CpSolver()
    solver.parameters.max_time_in_seconds = 3.0
    status = solver.Solve(model)
    if status not in (cp_model.OPTIMAL, cp_model.FEASIBLE):
        return []

    assignments = []
    for (t_idx, r_idx, s_idx), var in x.items():
        if solver.Value(var) == 1:
            sh, eh, period = STANDARD_SLOTS[s_idx]
            assignments.append(
                {
                    "task_id": tasks[t_idx].task_id,
                    "classroom_code": classrooms[r_idx]["code"],
                    "classroom_id": classrooms[r_idx]["id"],
                    "slot_index": s_idx,
                    "time_window": f"{sh:02d}:00-{eh:02d}:00",
                    "period": period,
                }
            )
    assignments.sort(key=lambda a: (a["slot_index"], a["classroom_code"]))
    return assignments


def _greedy_fallback_solver(
    tasks: list[BatchCourseTask],
    classrooms: list[dict],
    blocked_teacher_slots: dict[int, set[int]],
    blocked_room_slots: dict[int, set[int]],
    blocked_student_slots: dict[int, set[int]] | None = None,
) -> list[dict]:
    blocked_student_slots = blocked_student_slots or {}
    used_rooms: set[tuple[int, int]] = set()
    used_teachers: set[tuple[int, int]] = set()
    used_students: set[tuple[int, int]] = set()
    assignments = []
    for task in tasks:
        placed = False
        for s_idx, (sh, eh, period) in enumerate(STANDARD_SLOTS):
            if s_idx in blocked_teacher_slots.get(task.teacher_id, set()):
                continue
            if (task.teacher_id, s_idx) in used_teachers:
                continue
            if any(
                s_idx in blocked_student_slots.get(sid, set()) or (sid, s_idx) in used_students
                for sid in task.student_ids
            ):
                continue
            for room in classrooms:
                if room["ac_status"] != "normal" or room["capacity"] < task.min_capacity:
                    continue
                if task.requires_multimedia and not room["has_multimedia"]:
                    continue
                if s_idx in blocked_room_slots.get(room["id"], set()) or (room["id"], s_idx) in used_rooms:
                    continue
                used_rooms.add((room["id"], s_idx))
                used_teachers.add((task.teacher_id, s_idx))
                for sid in task.student_ids:
                    used_students.add((sid, s_idx))
                assignments.append(
                    {
                        "task_id": task.task_id,
                        "classroom_code": room["code"],
                        "classroom_id": room["id"],
                        "slot_index": s_idx,
                        "time_window": f"{sh:02d}:00-{eh:02d}:00",
                        "period": period,
                    }
                )
                placed = True
                break
            if placed:
                break
        if not placed:
            return []
    return assignments


def solve_daily_schedule_with_db(
    db: Session,
    target_date: date,
    task_inputs: list[dict],
    commit: bool = False,
) -> dict:
    """
    结合数据库实时占用状态（教室上课/外租/维修 + 老师既有课表 + 学生既有课表）执行 OR-Tools CP-SAT 单日全局排课：
    - commit=False：仅返回最优排课方案预览（供前端弹窗预览或生成 AgentActionDraft 草案）
    - commit=True：在单一数据库事务中原子落库全部课次及室/师/生 GiST 占用锁
    """
    from app.services.reservation_service import create_scheduled_session, make_time_range

    if not task_inputs:
        raise ValidationError("待排课任务列表不能为空")

    tz = settings.tz
    classrooms_orm = list(
        db.scalars(select(Classroom).order_by(Classroom.suite_name, Classroom.code)).all()
    )
    if not classrooms_orm:
        raise ValidationError("当前系统中没有可用教室资产")

    classrooms_data = [
        {
            "id": c.id,
            "code": c.code,
            "suite_name": c.suite_name,
            "capacity": c.capacity,
            "has_multimedia": c.has_multimedia,
            "ac_status": c.ac_status,
        }
        for c in classrooms_orm
    ]

    teacher_map: dict[int, Teacher] = {}
    student_map: dict[int, Student] = {}
    normalized_tasks: list[dict] = []
    batch_tasks: list[BatchCourseTask] = []

    for idx, raw in enumerate(task_inputs):
        t_id = int(raw["teacher_id"])
        if t_id not in teacher_map:
            t_obj = db.get(Teacher, t_id)
            if not t_obj:
                raise ResourceNotFoundError(f"老师 ID={t_id} 不存在")
            teacher_map[t_id] = t_obj

        s_ids = [int(x) for x in raw["student_ids"]]
        if not s_ids:
            raise ValidationError("单节排课任务至少需要 1 名学生")
        if len(set(s_ids)) != len(s_ids):
            raise ValidationError(f"排课任务 #{idx + 1} 中包含重复的学生 ID")

        for sid in s_ids:
            if sid not in student_map:
                s_obj = db.get(Student, sid)
                if not s_obj:
                    raise ResourceNotFoundError(f"学生 ID={sid} 不存在")
                student_map[sid] = s_obj

        task_id = raw.get("task_id") or f"task-{idx + 1}"
        class_mode = raw.get("class_mode") or ("one_on_one" if len(s_ids) == 1 else "small_class")
        min_cap = int(raw.get("min_capacity") or len(s_ids))
        req_mm = bool(raw.get("requires_multimedia", False))

        normalized_tasks.append(
            {
                "task_id": task_id,
                "subject": raw["subject"],
                "class_mode": class_mode,
                "teacher_id": t_id,
                "student_ids": s_ids,
                "min_capacity": min_cap,
                "requires_multimedia": req_mm,
            }
        )
        batch_tasks.append(
            BatchCourseTask(
                task_id=task_id,
                teacher_id=t_id,
                student_ids=s_ids,
                min_capacity=min_cap,
                requires_multimedia=req_mm,
            )
        )

    day_start = datetime.combine(target_date, time(0, 0), tzinfo=tz)
    day_end = day_start + timedelta(days=1)
    day_range = make_time_range(day_start, day_end)

    room_res = list(
        db.scalars(
            select(ClassroomReservation).where(
                ClassroomReservation.status == "active",
                ClassroomReservation.time_range.op("&&")(day_range),
            )
        ).all()
    )
    person_res = list(
        db.scalars(
            select(PersonReservation).where(
                PersonReservation.status == "active",
                PersonReservation.time_range.op("&&")(day_range),
            )
        ).all()
    )

    blocked_room_slots: dict[int, set[int]] = {}
    blocked_teacher_slots: dict[int, set[int]] = {}
    blocked_student_slots: dict[int, set[int]] = {}

    for s_idx, (sh, eh, _period) in enumerate(STANDARD_SLOTS):
        slot_start = datetime.combine(target_date, time(sh, 0), tzinfo=tz)
        slot_end = datetime.combine(target_date, time(eh, 0), tzinfo=tz)

        for rr in room_res:
            if rr.time_range.lower < slot_end and rr.time_range.upper > slot_start:
                blocked_room_slots.setdefault(rr.classroom_id, set()).add(s_idx)

        for pr in person_res:
            if pr.time_range.lower < slot_end and pr.time_range.upper > slot_start:
                if pr.person_type == "teacher":
                    blocked_teacher_slots.setdefault(pr.person_id, set()).add(s_idx)
                elif pr.person_type == "student":
                    blocked_student_slots.setdefault(pr.person_id, set()).add(s_idx)

    # 兼容尚未回填 person_reservations 的极端情况：补充扫描当日未取消课次
    existing_sessions = list(
        db.scalars(
            select(ClassSession).where(
                ClassSession.status != "cancelled",
                ClassSession.start_time < day_end,
                ClassSession.end_time > day_start,
            )
        ).all()
    )
    for sess in existing_sessions:
        for s_idx, (sh, eh, _period) in enumerate(STANDARD_SLOTS):
            slot_start = datetime.combine(target_date, time(sh, 0), tzinfo=tz)
            slot_end = datetime.combine(target_date, time(eh, 0), tzinfo=tz)
            if sess.start_time < slot_end and sess.end_time > slot_start:
                blocked_teacher_slots.setdefault(sess.teacher_id, set()).add(s_idx)
                for rec in sess.records:
                    if rec.attendance_status != "leave":
                        blocked_student_slots.setdefault(rec.student_id, set()).add(s_idx)

    solved = optimize_daily_schedule_ortools(
        tasks=batch_tasks,
        classrooms=classrooms_data,
        blocked_teacher_slots=blocked_teacher_slots,
        blocked_room_slots=blocked_room_slots,
        blocked_student_slots=blocked_student_slots,
    )
    if not solved:
        return {
            "feasible": False,
            "target_date": str(target_date),
            "assignments": [],
            "committed_session_ids": [],
            "message": "在当前教室容量/投屏/空调及师生既有日程约束下无可行排课解",
        }

    meta_by_task_id = {item["task_id"]: item for item in normalized_tasks}
    enriched_assignments: list[dict] = []
    committed_ids: list[int] = []

    for item in solved:
        meta = meta_by_task_id[item["task_id"]]
        sh, eh, _p = STANDARD_SLOTS[item["slot_index"]]
        st_dt = datetime.combine(target_date, time(sh, 0), tzinfo=tz)
        et_dt = datetime.combine(target_date, time(eh, 0), tzinfo=tz)
        enriched = {
            **item,
            "subject": meta["subject"],
            "class_mode": meta["class_mode"],
            "teacher_id": meta["teacher_id"],
            "teacher_name": teacher_map[meta["teacher_id"]].name,
            "student_ids": meta["student_ids"],
            "student_names": [student_map[sid].name for sid in meta["student_ids"]],
            "requires_multimedia": meta["requires_multimedia"],
            "start_time": st_dt.isoformat(),
            "end_time": et_dt.isoformat(),
        }
        if commit:
            sess = create_scheduled_session(
                db,
                subject=meta["subject"],
                class_mode=meta["class_mode"],
                teacher_id=meta["teacher_id"],
                classroom_id=item["classroom_id"],
                start_time=st_dt,
                end_time=et_dt,
                student_ids=meta["student_ids"],
                requires_multimedia=meta["requires_multimedia"],
                auto_commit=False,
            )
            enriched["session_id"] = sess.id
            committed_ids.append(sess.id)
        enriched_assignments.append(enriched)

    if commit:
        db.commit()

    return {
        "feasible": True,
        "target_date": str(target_date),
        "assignments": enriched_assignments,
        "committed_session_ids": committed_ids,
    }
