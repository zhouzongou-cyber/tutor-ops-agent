from dataclasses import dataclass
from datetime import date, datetime, time
from sqlalchemy import and_, select
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.exceptions import ValidationError
from app.models.domain import ClassSession, SessionRecord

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


def validate_meal_and_operating_hours(start_time: datetime, end_time: datetime) -> None:
    """校验是否落入 08:00-20:00 且未侵占午饭/晚饭禁排窗口"""
    local_start = start_time.astimezone(settings.tz)
    local_end = end_time.astimezone(settings.tz)

    if local_start.date() != local_end.date():
        raise ValidationError("单节课程不允许跨天排课")
    if local_start.time() < time(8, 0) or local_end.time() > time(20, 0):
        raise ValidationError("上课时间必须在 08:00 至 20:00 之间")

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
) -> list[dict]:
    """
    Google OR-Tools CP-SAT 单日多节课全局约束求解器：
    - 硬约束：师/生/室 同槽位不冲突、容量与投屏匹配、排除外租与空调故障
    - 目标函数：最小化每个学生当日槽位跨度（驱动同半天紧凑连排）
    """
    blocked_teacher_slots = blocked_teacher_slots or {}
    blocked_room_slots = blocked_room_slots or {}

    try:
        from ortools.sat.python import cp_model
    except ImportError:
        return _greedy_fallback_solver(tasks, classrooms, blocked_teacher_slots, blocked_room_slots)

    model = cp_model.CpModel()
    num_slots = len(STANDARD_SLOTS)
    x = {}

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
                var = model.NewBoolVar(f"x_t{t_idx}_r{r_idx}_s{s_idx}")
                x[(t_idx, r_idx, s_idx)] = var
                valid_vars.append(var)
        if not valid_vars:
            return []
        model.Add(sum(valid_vars) == 1)

    for r_idx in range(len(classrooms)):
        for s_idx in range(num_slots):
            vars_here = [x[(t_idx, r_idx, s_idx)] for t_idx in range(len(tasks)) if (t_idx, r_idx, s_idx) in x]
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

        if len(student_slot_used) >= 2:
            min_s = model.NewIntVar(0, num_slots - 1, f"min_s_{sid}")
            max_s = model.NewIntVar(0, num_slots - 1, f"max_s_{sid}")
            for s_idx, used in student_slot_used:
                model.Add(min_s <= s_idx).OnlyEnforceIf(used)
                model.Add(max_s >= s_idx).OnlyEnforceIf(used)
            span = model.NewIntVar(0, num_slots - 1, f"span_{sid}")
            model.Add(span == max_s - min_s)
            span_penalties.append(span)

    if span_penalties:
        model.Minimize(sum(span_penalties))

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
    assignments.sort(key=lambda a: a["slot_index"])
    return assignments


def _greedy_fallback_solver(
    tasks: list[BatchCourseTask],
    classrooms: list[dict],
    blocked_teacher_slots: dict[int, set[int]],
    blocked_room_slots: dict[int, set[int]],
) -> list[dict]:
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
            if any((sid, s_idx) in used_students for sid in task.student_ids):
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
