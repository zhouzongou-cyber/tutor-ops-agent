from datetime import datetime
import pytest

from app.core.config import settings
from app.core.exceptions import ValidationError
from app.services.scheduling_solver import (
    BatchCourseTask,
    optimize_daily_schedule_ortools,
    score_candidate_slot,
    validate_meal_and_operating_hours,
)


def test_meal_window_rejection():
    tz = settings.tz
    # 11:00-13:00 侵占 12:00-13:00 午饭禁排窗
    with pytest.raises(ValidationError):
        validate_meal_and_operating_hours(
            datetime(2027, 1, 10, 11, 0, tzinfo=tz),
            datetime(2027, 1, 10, 13, 0, tzinfo=tz),
        )
    # 16:00-18:00 侵占 17:00-18:00 晚饭禁排窗
    with pytest.raises(ValidationError):
        validate_meal_and_operating_hours(
            datetime(2027, 1, 10, 16, 0, tzinfo=tz),
            datetime(2027, 1, 10, 18, 0, tzinfo=tz),
        )
    # 08:00-10:00 和 10:00-12:00 合法
    validate_meal_and_operating_hours(
        datetime(2027, 1, 10, 8, 0, tzinfo=tz),
        datetime(2027, 1, 10, 10, 0, tzinfo=tz),
    )
    validate_meal_and_operating_hours(
        datetime(2027, 1, 10, 10, 0, tzinfo=tz),
        datetime(2027, 1, 10, 12, 0, tzinfo=tz),
    )


def test_half_day_compactness_scoring():
    """验证同半天无缝连排得分显著高于早 8 点 + 下午 3 点碎片排课"""
    adjacent_score, _ = score_candidate_slot(10, 12, existing_person_intervals=[(8, 10)])
    split_score, _ = score_candidate_slot(15, 17, existing_person_intervals=[(8, 10)])
    assert adjacent_score > split_score
    assert adjacent_score - split_score >= 50


def test_suite_neighbor_alignment_bonus():
    aligned, _ = score_candidate_slot(13, 15, [], same_suite_neighbor_intervals=[(13, 15)])
    unaligned, _ = score_candidate_slot(13, 15, [], same_suite_neighbor_intervals=[(15, 17)])
    assert aligned > unaligned


def test_daily_schedule_solver_respects_multimedia_and_ac():
    rooms = [
        {"id": 1, "code": "101-外", "capacity": 12, "has_multimedia": False, "ac_status": "broken"},
        {"id": 2, "code": "102-外", "capacity": 12, "has_multimedia": True, "ac_status": "normal"},
        {"id": 3, "code": "102-里", "capacity": 6, "has_multimedia": False, "ac_status": "normal"},
    ]
    tasks = [
        BatchCourseTask(task_id="物理投屏班", teacher_id=1, student_ids=[1, 2, 3], min_capacity=3, requires_multimedia=True),
        BatchCourseTask(task_id="数学连排班", teacher_id=2, student_ids=[1, 2], min_capacity=2, requires_multimedia=False),
    ]
    plan = optimize_daily_schedule_ortools(tasks, rooms)
    assert len(plan) == 2
    # 101-外 空调损坏绝不可被分配
    assert all(p["classroom_code"] != "101-外" for p in plan)
    # 物理投屏班必须落在唯一的投屏教室 102-外
    physics = next(p for p in plan if p["task_id"] == "物理投屏班")
    assert physics["classroom_code"] == "102-外"
    # 学生 [1,2] 两节课槽位绝不冲突，且尽量紧邻（span <= 1）
    slots = sorted(p["slot_index"] for p in plan)
    assert slots[0] != slots[1]
    assert slots[1] - slots[0] == 1
