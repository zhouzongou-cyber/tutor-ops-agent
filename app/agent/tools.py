from datetime import date, datetime, time, timedelta
import json
from sqlalchemy import and_, select
from sqlalchemy.orm import Session

from app.core.config import settings
from app.models.domain import ClassSession, Classroom, Student, Teacher
from app.services.attendance_service import get_pending_catchups_for_session
from app.services.billing_service import get_student_billing_preview
from app.services.disruption_service import create_action_draft, generate_reschedule_options
from app.services.reservation_service import (
    find_available_classrooms,
    get_daily_classroom_timeline,
)


OPENAI_TOOLS_SCHEMA = [
    {
        "type": "function",
        "function": {
            "name": "find_teacher_sessions",
            "description": "【只读】按老师姓名和日期查询该老师的课次列表，用于定位需要调课、代课或报考勤的具体 session_id。",
            "parameters": {
                "type": "object",
                "properties": {
                    "teacher_name": {"type": "string", "description": "老师姓名，支持模糊匹配，如 李湘"},
                    "target_date": {"type": "string", "description": "日期 YYYY-MM-DD"},
                },
                "required": ["teacher_name", "target_date"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "query_available_classrooms",
            "description": "【只读】查询指定日期和时间段内可用的空闲教室（自动排除已排课、外部出租、空调故障教室）。",
            "parameters": {
                "type": "object",
                "properties": {
                    "target_date": {"type": "string", "description": "YYYY-MM-DD"},
                    "start_hour": {"type": "integer", "description": "开始小时(8-18)"},
                    "end_hour": {"type": "integer", "description": "结束小时(10-20)"},
                    "min_capacity": {"type": "integer", "default": 1},
                    "requires_multimedia": {"type": "boolean", "default": False},
                },
                "required": ["target_date", "start_hour", "end_hour"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_daily_classroom_overview",
            "description": "【只读】获取某日 4套房8教室 的完整占用情况（含上课、外部出租、空调状态）。",
            "parameters": {
                "type": "object",
                "properties": {
                    "target_date": {"type": "string", "description": "YYYY-MM-DD"},
                },
                "required": ["target_date"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "propose_emergency_reschedule",
            "description": "【写操作草案】针对老师临时请假/看病或教室空调故障，调用后端三级应急重排引擎生成候选方案并写入待审批草案表。",
            "parameters": {
                "type": "object",
                "properties": {
                    "session_id": {"type": "integer"},
                    "reason": {"type": "string", "description": "突发原因，如 老师下午看病 / 教室空调坏了"},
                    "preferred_period": {
                        "type": "string",
                        "enum": ["morning", "afternoon", "evening", "any"],
                        "default": "morning",
                    },
                    "target_date": {"type": "string", "description": "期望改期日期 YYYY-MM-DD（可选）"},
                },
                "required": ["session_id", "reason"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "propose_external_rental",
            "description": "【写操作草案】拟将某间空闲教室对外出租（按小时/半天/全天），先校验是否与上课冲突再生成待审批草案。",
            "parameters": {
                "type": "object",
                "properties": {
                    "classroom_code": {"type": "string", "description": "教室编号，如 201-里"},
                    "target_date": {"type": "string", "description": "YYYY-MM-DD"},
                    "start_hour": {"type": "integer"},
                    "end_hour": {"type": "integer"},
                    "note": {"type": "string", "default": "外部出租"},
                },
                "required": ["classroom_code", "target_date", "start_hour", "end_hour"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_session_preclass_reminders",
            "description": "【只读】课前提醒：查询该课次班里有哪些学生有待顺带补进度的历史缺课知识点。",
            "parameters": {
                "type": "object",
                "properties": {"session_id": {"type": "integer"}},
                "required": ["session_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_student_billing_report",
            "description": "【只读】查询某学生在指定时间段内的出勤明细、请假记录、待补进度与应付课时费，供生成家长对账单。",
            "parameters": {
                "type": "object",
                "properties": {
                    "student_name": {"type": "string"},
                    "period_start": {"type": "string", "description": "YYYY-MM-DD"},
                    "period_end": {"type": "string", "description": "YYYY-MM-DD"},
                },
                "required": ["student_name", "period_start", "period_end"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "propose_attendance_submission",
            "description": "【写操作草案】解析老师口语化点名与补进度反馈，生成考勤与计费确认草案等待人工审批。",
            "parameters": {
                "type": "object",
                "properties": {
                    "session_id": {"type": "integer"},
                    "topic_taught": {"type": "string", "description": "本节课讲授的知识点"},
                    "leave_student_names": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "请假学生姓名列表（其余默认出勤）",
                    },
                    "late_student_names": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "迟到/早退学生姓名列表（照常全额计费）",
                    },
                    "caught_up_record_ids": {
                        "type": "array",
                        "items": {"type": "integer"},
                        "description": "顺带补完的历史待补进度 record_id 列表",
                    },
                },
                "required": ["session_id", "topic_taught"],
            },
        },
    },
]


def execute_tool(db: Session, tool_name: str, arguments: dict) -> str:
    """统一工具调度器，所有返回值序列化为 JSON 交给大模型解读"""
    tz = settings.tz
    try:
        if tool_name == "find_teacher_sessions":
            teachers = list(
                db.scalars(select(Teacher).where(Teacher.name.contains(arguments["teacher_name"]))).all()
            )
            if not teachers:
                return json.dumps({"ok": False, "error": f"未找到姓名包含 '{arguments['teacher_name']}' 的老师"}, ensure_ascii=False)
            if len(teachers) > 1:
                return json.dumps(
                    {
                        "ok": False,
                        "need_clarification": True,
                        "message": "匹配到多位老师，请确认具体是哪位",
                        "candidates": [{"id": t.id, "name": t.name, "subject": t.subject} for t in teachers],
                    },
                    ensure_ascii=False,
                )
            teacher = teachers[0]
            d = date.fromisoformat(arguments["target_date"])
            day_start = datetime.combine(d, time(0, 0), tzinfo=tz)
            day_end = day_start + timedelta(days=1)
            sessions = db.scalars(
                select(ClassSession).where(
                    and_(
                        ClassSession.teacher_id == teacher.id,
                        ClassSession.status != "cancelled",
                        ClassSession.start_time >= day_start,
                        ClassSession.start_time < day_end,
                    )
                ).order_by(ClassSession.start_time)
            ).all()
            return json.dumps(
                {
                    "ok": True,
                    "teacher": {"id": teacher.id, "name": teacher.name, "tier": teacher.tier, "subject": teacher.subject},
                    "sessions": [
                        {
                            "session_id": s.id,
                            "subject": s.subject,
                            "class_mode": s.class_mode,
                            "classroom": s.classroom.code,
                            "time": f"{s.start_time.astimezone(tz).strftime('%H:%M')}-{s.end_time.astimezone(tz).strftime('%H:%M')}",
                            "students": [r.student.name for r in s.records],
                        }
                        for s in sessions
                    ],
                },
                ensure_ascii=False,
            )

        if tool_name == "query_available_classrooms":
            d = date.fromisoformat(arguments["target_date"])
            st = datetime.combine(d, time(arguments["start_hour"], 0), tzinfo=tz)
            et = datetime.combine(d, time(arguments["end_hour"], 0), tzinfo=tz)
            rooms = find_available_classrooms(
                db,
                st,
                et,
                min_capacity=arguments.get("min_capacity", 1),
                requires_multimedia=arguments.get("requires_multimedia", False),
            )
            return json.dumps(
                {
                    "ok": True,
                    "available_classrooms": [
                        {
                            "id": r.id,
                            "code": r.code,
                            "suite": r.suite_name,
                            "capacity": r.capacity,
                            "has_multimedia": r.has_multimedia,
                        }
                        for r in rooms
                    ],
                },
                ensure_ascii=False,
            )

        if tool_name == "get_daily_classroom_overview":
            d = date.fromisoformat(arguments["target_date"])
            return json.dumps({"ok": True, "timeline": get_daily_classroom_timeline(db, d)}, ensure_ascii=False)

        if tool_name == "propose_emergency_reschedule":
            t_date = date.fromisoformat(arguments["target_date"]) if arguments.get("target_date") else None
            report = generate_reschedule_options(
                db,
                session_id=arguments["session_id"],
                reason=arguments["reason"],
                preferred_period=arguments.get("preferred_period", "morning"),
                target_date=t_date,
            )
            draft = create_action_draft(
                db,
                action_type="reschedule",
                summary=f"课次#{arguments['session_id']} 应急调课草案（{arguments['reason']}）",
                payload=arguments,
                validation_report=report,
            )
            return json.dumps(
                {"ok": True, "draft_id": draft.id, "awaiting_human_approval": True, "report": report},
                ensure_ascii=False,
            )

        if tool_name == "propose_external_rental":
            room = db.scalar(select(Classroom).where(Classroom.code == arguments["classroom_code"]))
            if not room:
                return json.dumps({"ok": False, "error": f"未找到教室 {arguments['classroom_code']}"}, ensure_ascii=False)
            d = date.fromisoformat(arguments["target_date"])
            st = datetime.combine(d, time(arguments["start_hour"], 0), tzinfo=tz)
            et = datetime.combine(d, time(arguments["end_hour"], 0), tzinfo=tz)
            avail = find_available_classrooms(db, st, et, min_capacity=1)
            if room.id not in {r.id for r in avail}:
                return json.dumps(
                    {
                        "ok": False,
                        "conflict": True,
                        "message": f"教室 {room.code} 在该时段已被占用或空调故障，无法外租",
                        "alternative_rooms": [r.code for r in avail],
                    },
                    ensure_ascii=False,
                )
            draft = create_action_draft(
                db,
                action_type="external_rental",
                summary=f"教室 {room.code} 外部出租草案（{d} {arguments['start_hour']:02d}:00-{arguments['end_hour']:02d}:00）",
                payload={
                    "classroom_id": room.id,
                    "classroom_code": room.code,
                    "start_time": st.isoformat(),
                    "end_time": et.isoformat(),
                    "note": arguments.get("note", "外部出租"),
                },
                validation_report={"conflict": False, "classroom_code": room.code},
            )
            return json.dumps(
                {"ok": True, "draft_id": draft.id, "awaiting_human_approval": True, "classroom": room.code},
                ensure_ascii=False,
            )

        if tool_name == "get_session_preclass_reminders":
            items = get_pending_catchups_for_session(db, arguments["session_id"])
            return json.dumps({"ok": True, "pending_catchups": items}, ensure_ascii=False)

        if tool_name == "get_student_billing_report":
            students = list(
                db.scalars(select(Student).where(Student.name.contains(arguments["student_name"]))).all()
            )
            if not students:
                return json.dumps({"ok": False, "error": f"未找到学生 '{arguments['student_name']}'"}, ensure_ascii=False)
            if len(students) > 1:
                return json.dumps(
                    {
                        "ok": False,
                        "need_clarification": True,
                        "candidates": [{"id": s.id, "name": s.name, "grade": s.grade_level} for s in students],
                    },
                    ensure_ascii=False,
                )
            report = get_student_billing_preview(
                db,
                students[0].id,
                date.fromisoformat(arguments["period_start"]),
                date.fromisoformat(arguments["period_end"]),
            )
            return json.dumps({"ok": True, "report": report}, ensure_ascii=False)

        if tool_name == "propose_attendance_submission":
            session = db.get(ClassSession, arguments["session_id"])
            if not session:
                return json.dumps({"ok": False, "error": f"课次 {arguments['session_id']} 不存在"}, ensure_ascii=False)
            leave_set = set(arguments.get("leave_student_names", []))
            late_set = set(arguments.get("late_student_names", []))
            entries = []
            for rec in session.records:
                if rec.student.name in leave_set:
                    st = "leave"
                elif rec.student.name in late_set:
                    st = "late"
                else:
                    st = "present"
                entries.append({"student_id": rec.student_id, "student_name": rec.student.name, "status": st})

            draft = create_action_draft(
                db,
                action_type="attendance",
                summary=f"课次#{session.id}({session.subject}) 考勤与计费确认草案",
                payload={
                    "session_id": session.id,
                    "topic_taught": arguments["topic_taught"],
                    "entries": entries,
                    "caught_up_record_ids": arguments.get("caught_up_record_ids", []),
                },
                validation_report={"entries": entries, "topic_taught": arguments["topic_taught"]},
            )
            return json.dumps(
                {"ok": True, "draft_id": draft.id, "awaiting_human_approval": True, "entries": entries},
                ensure_ascii=False,
            )

        return json.dumps({"ok": False, "error": f"未知工具: {tool_name}"}, ensure_ascii=False)
    except Exception as exc:
        return json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False)
