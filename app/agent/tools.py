from datetime import date, datetime, time, timedelta
import json
from sqlalchemy import and_, select
from sqlalchemy.orm import Session

from app.core.config import settings
from app.models.domain import (
    AgentActionDraft,
    ClassSession,
    Classroom,
    PersonReservation,
    Student,
    Teacher,
)
from app.services.attendance_service import get_pending_catchups_for_session
from app.services.billing_service import get_student_billing_preview
from app.services.disruption_service import create_action_draft, generate_reschedule_options
from app.services.rag_service import search_knowledge_base
from app.services.reservation_service import (
    find_available_classrooms,
    get_daily_classroom_timeline,
    make_time_range,
    query_daily_classroom_availability_slots,
)
from app.services.scheduling_solver import (
    solve_daily_schedule_with_db,
    validate_meal_and_operating_hours,
)


OPENAI_TOOLS_SCHEMA = [
    {
        "type": "function",
        "function": {
            "name": "find_teacher_sessions",
            "description": "【只读】按老师姓名和日期查询该老师的课次列表，用于定位需要调课、换教室、代课、插班、取消或报考勤的具体 session_id。",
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
            "description": "【只读】查询指定日期和明确起止小时段内可用的空闲教室（自动排除已排课、外部出租、空调故障教室）。适用于用户已明确指出具体时间段（如 15点-17点、明天上午 8-12点）的查询。",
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
            "name": "query_daily_classroom_availability",
            "description": "【只读】按一天 5 个标准 2 小时排课槽位（08-10, 10-12, 13-15, 15-17, 18-20）查询可用教室列表及每间教室的空闲槽位。当用户未指定具体几点到几点、或条件中包含“或者/或”（如“今天有哪些带投屏或者能坐10人的空教室”）时必须使用本工具，并严格设置 match_mode 为 'or' 或 'and'。",
            "parameters": {
                "type": "object",
                "properties": {
                    "target_date": {"type": "string", "description": "日期 YYYY-MM-DD"},
                    "min_capacity": {
                        "type": "integer",
                        "description": "最低容纳人数要求（如用户提到能坐10人则传 10）",
                    },
                    "requires_multimedia": {
                        "type": "boolean",
                        "description": "是否涉及多媒体投屏条件（如提到带投屏则传 true）",
                    },
                    "match_mode": {
                        "type": "string",
                        "enum": ["and", "or"],
                        "default": "and",
                        "description": "多条件组合方式：'or' 表示满足投屏 或 容量>=min_capacity 任一即可；'and' 表示必须同时满足。",
                    },
                    "period": {
                        "type": "string",
                        "enum": ["all", "morning", "afternoon", "evening"],
                        "default": "all",
                        "description": "查询范围：全天5个槽位(all) / 仅上午(morning) / 仅下午(afternoon) / 仅晚上(evening)",
                    },
                },
                "required": ["target_date"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_daily_classroom_overview",
            "description": "【只读】获取某日全部套房教室的完整占用时间轴（含上课、外部出租、空调状态）。",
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
            "name": "list_institution_entities",
            "description": "【只读】查询机构基础资料清单（教室列表、老师名单与课酬档次、学生名单与年级、或某日全部排课课次）。",
            "parameters": {
                "type": "object",
                "properties": {
                    "entity_type": {
                        "type": "string",
                        "enum": ["classrooms", "teachers", "students", "sessions", "all"],
                        "description": "要查询的实体类型",
                    },
                    "keyword": {"type": "string", "description": "可选过滤关键词（姓名/编号/科目）"},
                    "target_date": {"type": "string", "description": "当查询 sessions 时的目标日期 YYYY-MM-DD"},
                },
                "required": ["entity_type"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "propose_entity_onboarding",
            "description": "【写操作草案】在对话中直接为新老师、新学生（支持批量多个学生）或新教室生成建档审批草案，无需手动去管理台预先录入。",
            "parameters": {
                "type": "object",
                "properties": {
                    "new_teachers": {
                        "type": "array",
                        "description": "待新增建档的老师列表",
                        "items": {
                            "type": "object",
                            "properties": {
                                "name": {"type": "string"},
                                "subject": {"type": "string"},
                                "tier": {
                                    "type": "string",
                                    "enum": ["part_time", "pro"],
                                    "default": "part_time",
                                },
                                "fixed_payout": {"type": "number", "description": "专业老师单节固定课酬（默认1200）"},
                                "one_on_one_payout": {"type": "number", "description": "兼职一对一课酬（默认200）"},
                                "small_class_payout": {"type": "number", "description": "兼职小班基础课酬（默认250）"},
                            },
                            "required": ["name", "subject"],
                        },
                    },
                    "new_students": {
                        "type": "array",
                        "description": "待新增建档的学生列表",
                        "items": {
                            "type": "object",
                            "properties": {
                                "name": {"type": "string"},
                                "grade_level": {"type": "string", "default": "初二"},
                                "parent_contact": {"type": "string"},
                            },
                            "required": ["name"],
                        },
                    },
                    "new_classrooms": {
                        "type": "array",
                        "description": "待新增的教室列表",
                        "items": {
                            "type": "object",
                            "properties": {
                                "code": {"type": "string"},
                                "suite_name": {"type": "string"},
                                "room_position": {"type": "string", "enum": ["outer", "inner"], "default": "outer"},
                                "capacity": {"type": "integer", "default": 8},
                                "has_multimedia": {"type": "boolean", "default": False},
                            },
                            "required": ["code", "suite_name"],
                        },
                    },
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "propose_new_session",
            "description": "【写操作草案】新建单节排课草案。注意：若老师或学生在系统里不存在且用户尚未明确说是“新老师/新学生/新建档”，严禁传 auto_create_missing_entities=true，应先不建档或反问确认；仅当用户明确确认新建档时，再传 auto_create_missing_entities=true 在同一张审批草案中原子完成建档与排课加锁。",
            "parameters": {
                "type": "object",
                "properties": {
                    "subject": {"type": "string", "description": "科目，如 数学 / 英语 / 物理"},
                    "teacher_name": {"type": "string", "description": "任课老师姓名"},
                    "student_names": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "上课学生姓名列表",
                    },
                    "target_date": {"type": "string", "description": "YYYY-MM-DD"},
                    "start_hour": {"type": "integer", "description": "开始整点小时（如 8, 10, 13, 15, 18）"},
                    "end_hour": {"type": "integer", "description": "结束整点小时（如 10, 12, 15, 17, 20）"},
                    "classroom_code": {"type": "string", "description": "可选指定教室编号，如 102-外；不传则自动优选空教室"},
                    "class_mode": {
                        "type": "string",
                        "enum": ["one_on_one", "small_class"],
                        "description": "可选班型；不传则按学生人数自动推断",
                    },
                    "requires_multimedia": {"type": "boolean", "default": False},
                    "auto_create_missing_entities": {
                        "type": "boolean",
                        "default": False,
                        "description": "严格门控：仅当用户在本轮或前轮明确说明是“新老师/新学生/新建档”时才可设为 true；若用户未说明是新人员而库里查不到，严禁设为 true，必须保持 false 并先反问用户确认是笔误还是新建档！",
                    },
                    "new_teacher_tier": {
                        "type": "string",
                        "enum": ["part_time", "pro"],
                        "default": "part_time",
                        "description": "当自动建档新老师时的档次（默认兼职大学生 part_time；若提及专业老师传 pro）",
                    },
                    "new_teacher_fixed_payout": {
                        "type": "number",
                        "description": "当自动建档专业老师时的单节固定课酬（默认 1200）",
                    },
                    "default_student_grade": {
                        "type": "string",
                        "default": "初二",
                        "description": "当自动建档新学生时的默认年级（如 初一 / 初二 / 初三）",
                    },
                    "supersede_draft_id": {
                        "type": "string",
                        "description": "可选：若本轮是对本会话上一张未审批(pending)草案的修改/纠正，填入旧草案 ID 以自动将其作废替换",
                    },
                },
                "required": ["subject", "teacher_name", "student_names", "target_date", "start_hour", "end_hour"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "propose_batch_schedule",
            "description": "【写操作草案】调用 Google OR-Tools CP-SAT 约束求解器，为某日多节待排课程一键求取全局无冲突且同半天紧凑连排的最优课表草案。",
            "parameters": {
                "type": "object",
                "properties": {
                    "target_date": {"type": "string", "description": "排课日期 YYYY-MM-DD"},
                    "courses": {
                        "type": "array",
                        "description": "待批量排课的任务列表",
                        "items": {
                            "type": "object",
                            "properties": {
                                "subject": {"type": "string"},
                                "teacher_name": {"type": "string"},
                                "student_names": {"type": "array", "items": {"type": "string"}},
                                "requires_multimedia": {"type": "boolean", "default": False},
                            },
                            "required": ["subject", "teacher_name", "student_names"],
                        },
                    },
                },
                "required": ["target_date", "courses"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "propose_emergency_reschedule",
            "description": "【写操作草案】针对老师申请换教室（支持指定目标教室如 201-里）、老师临时请假/代课或教室空调故障，生成候选方案并写入待审批草案表。若申请人指定了具体目标教室、具体时间或代课老师，务必传入对应 preferred_* 参数，合规时将作为 [方案 0] 置顶供管理员审批！",
            "parameters": {
                "type": "object",
                "properties": {
                    "session_id": {"type": "integer"},
                    "reason": {"type": "string", "description": "调课或换教室原因"},
                    "preferred_classroom_code": {
                        "type": "string",
                        "description": "可选：申请人明确期望换去的目标教室编号，如 '201-里'、'102-外'",
                    },
                    "preferred_teacher_name": {
                        "type": "string",
                        "description": "可选：申请人明确指定的代课老师姓名",
                    },
                    "preferred_start_hour": {
                        "type": "integer",
                        "description": "可选：申请人明确指定的改期开始小时（8-18）",
                    },
                    "preferred_end_hour": {
                        "type": "integer",
                        "description": "可选：申请人明确指定的改期结束小时（10-20）",
                    },
                    "preferred_period": {
                        "type": "string",
                        "enum": ["morning", "afternoon", "evening", "any"],
                        "default": "morning",
                    },
                    "target_date": {"type": "string", "description": "期望改期日期 YYYY-MM-DD（可选）"},
                    "supersede_draft_id": {
                        "type": "string",
                        "description": "可选：若用户修改了本会话上一张未审批调课草案，填入旧草案 ID 自动作废替换",
                    },
                },
                "required": ["session_id", "reason"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "propose_drop_in_student",
            "description": "【写操作草案】为某节已排课次登记临时插班生（若为首次试听/插班的新学生且用户确认建档，可传 auto_create_missing_entities=true 同步建档）。",
            "parameters": {
                "type": "object",
                "properties": {
                    "session_id": {"type": "integer"},
                    "student_name": {"type": "string", "description": "临时插班学生姓名"},
                    "auto_create_missing_entities": {
                        "type": "boolean",
                        "default": False,
                        "description": "若该学生尚未建档且用户说明为新学生/确认建档，设为 true 自动随草案建档",
                    },
                    "default_student_grade": {"type": "string", "default": "初二"},
                },
                "required": ["session_id", "student_name"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "propose_cancel_session",
            "description": "【写操作草案】申请取消某节排课课次并释放教室与师生时间占用（生成待审批草案）。",
            "parameters": {
                "type": "object",
                "properties": {
                    "session_id": {"type": "integer"},
                    "reason": {"type": "string", "default": "教务取消排课"},
                },
                "required": ["session_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "propose_classroom_ac_maintenance",
            "description": "【写操作草案】将某间教室空调标记为故障报修(broken)或维修恢复(normal)，并扫描受影响课次生成待审批草案。",
            "parameters": {
                "type": "object",
                "properties": {
                    "classroom_code": {"type": "string", "description": "教室编号，如 102-外"},
                    "ac_status": {
                        "type": "string",
                        "enum": ["broken", "normal"],
                        "default": "broken",
                    },
                    "target_date": {"type": "string", "description": "可选检查受影响课次的日期 YYYY-MM-DD"},
                    "reason": {"type": "string", "default": "空调故障报修"},
                },
                "required": ["classroom_code"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "propose_external_rental",
            "description": "【外租防撞校验与草案】检查某间指定教室在某时段能否对外出租，或登记外部出租（内部自动执行防撞冲突检测并返回替代空教室列表：若时段冲突则仅返回冲突报告不生成草案；若空闲可租则生成待审批草案）。",
            "parameters": {
                "type": "object",
                "properties": {
                    "classroom_code": {"type": "string", "description": "教室编号，如 201-里"},
                    "target_date": {"type": "string", "description": "YYYY-MM-DD"},
                    "start_hour": {"type": "integer"},
                    "end_hour": {"type": "integer"},
                    "note": {"type": "string", "default": "外部出租"},
                    "supersede_draft_id": {
                        "type": "string",
                        "description": "可选：若用户在多轮对话中修改了刚才尚未审批的外租草案（如改时间/改教室），填入旧草案 ID 自动作废替换",
                    },
                },
                "required": ["classroom_code", "target_date", "start_hour", "end_hour"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "cancel_pending_draft",
            "description": "【会话内撤回未批草案】当用户在多轮对话中明确表示放弃、撤回或作废本会话中某张尚未审批(pending)的草案时调用。",
            "parameters": {
                "type": "object",
                "properties": {
                    "draft_id": {"type": "string", "description": "待撤回的 pending 草案 ID"},
                    "reason": {"type": "string", "default": "用户在多轮对话中主动撤回"},
                },
                "required": ["draft_id"],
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
    {
        "type": "function",
        "function": {
            "name": "search_policy_docs",
            "description": "【只读 RAG 制度检索】基于混合检索（向量语义 + BM25 关键词 + RRF 融合 + 重排）检索机构规章文档，回答关于请假提前时限、旷课/免计费、缺课补进度、退费与账单红冲、兼职/专业老师课酬与0.01尾差、跨档次代课涨价预警、教室外租收费与押金/取消扣费、空调故障降级预案、营业与午晚饭禁排红线、HITL审批与RBAC权限等规则问题。",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "要检索的机构规章或操作问题，如 '教室外租押金多少、提前取消怎么扣费'"},
                    "top_k": {"type": "integer", "default": 4, "description": "返回最相关的证据块数量(1-6)"},
                },
                "required": ["query"],
            },
        },
    },
]


def _resolve_single_teacher(db: Session, teacher_name: str) -> tuple[Teacher | None, dict | None]:
    exact = list(db.scalars(select(Teacher).where(Teacher.name == teacher_name)).all())
    teachers = exact or list(
        db.scalars(select(Teacher).where(Teacher.name.contains(teacher_name))).all()
    )
    if not teachers:
        return None, {"ok": False, "not_found": True, "error": f"未找到姓名包含 '{teacher_name}' 的老师"}
    if len(teachers) > 1:
        return None, {
            "ok": False,
            "need_clarification": True,
            "message": f"匹配到多位包含 '{teacher_name}' 的老师，请向用户反问确认具体是哪位",
            "candidates": [{"id": t.id, "name": t.name, "subject": t.subject, "tier": t.tier} for t in teachers],
        }
    return teachers[0], None


def _resolve_single_student(db: Session, student_name: str) -> tuple[Student | None, dict | None]:
    exact = list(db.scalars(select(Student).where(Student.name == student_name)).all())
    students = exact or list(
        db.scalars(select(Student).where(Student.name.contains(student_name))).all()
    )
    if not students:
        return None, {"ok": False, "not_found": True, "error": f"未找到姓名包含 '{student_name}' 的学生"}
    if len(students) > 1:
        return None, {
            "ok": False,
            "need_clarification": True,
            "message": f"匹配到多位包含 '{student_name}' 的学生，请向用户反问确认具体是哪位",
            "candidates": [{"id": s.id, "name": s.name, "grade": s.grade_level} for s in students],
        }
    return students[0], None


def _build_new_teacher_spec(
    name: str,
    subject: str,
    tier: str = "part_time",
    fixed_payout: float | int | None = None,
    one_on_one_payout: float | int | None = None,
    small_class_payout: float | int | None = None,
) -> dict:
    if tier == "pro":
        return {
            "name": name.strip(),
            "subject": subject.strip(),
            "tier": "pro",
            "payout_strategy": "fixed_per_session",
            "payout_config": {"fixed": int(fixed_payout or 1200)},
        }
    base_1v1 = int(one_on_one_payout or 200)
    base_sc = int(small_class_payout or 250)
    return {
        "name": name.strip(),
        "subject": subject.strip(),
        "tier": "part_time",
        "payout_strategy": "headcount_tiered",
        "payout_config": {
            "one_on_one": base_1v1,
            "small_class_base": base_sc,
            "tiers": [
                {"min": 1, "max": 4, "amount": base_sc},
                {"min": 5, "max": 10, "amount": base_sc + 50},
            ],
        },
    }


def execute_tool(
    db: Session,
    tool_name: str,
    arguments: dict,
    thread_id: str | None = None,
) -> str:
    """统一工具调度器，所有返回值序列化为 JSON 交给大模型解读"""
    tz = settings.tz
    try:
        if tool_name == "find_teacher_sessions":
            teacher, err = _resolve_single_teacher(db, arguments["teacher_name"])
            if err:
                return json.dumps(err, ensure_ascii=False)
            assert teacher is not None
            d = date.fromisoformat(arguments["target_date"])
            day_start = datetime.combine(d, time(0, 0), tzinfo=tz)
            day_end = day_start + timedelta(days=1)
            sessions = db.scalars(
                select(ClassSession)
                .where(
                    and_(
                        ClassSession.teacher_id == teacher.id,
                        ClassSession.status != "cancelled",
                        ClassSession.start_time >= day_start,
                        ClassSession.start_time < day_end,
                    )
                )
                .order_by(ClassSession.start_time)
            ).all()
            return json.dumps(
                {
                    "ok": True,
                    "teacher": {
                        "id": teacher.id,
                        "name": teacher.name,
                        "tier": teacher.tier,
                        "subject": teacher.subject,
                    },
                    "sessions": [
                        {
                            "session_id": s.id,
                            "subject": s.subject,
                            "class_mode": s.class_mode,
                            "status": s.status,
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
            st = datetime.combine(d, time(int(arguments["start_hour"]), 0), tzinfo=tz)
            et = datetime.combine(d, time(int(arguments["end_hour"]), 0), tzinfo=tz)
            rooms = find_available_classrooms(
                db,
                st,
                et,
                min_capacity=int(arguments.get("min_capacity", 1)),
                requires_multimedia=bool(arguments.get("requires_multimedia", False)),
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

        if tool_name == "query_daily_classroom_availability":
            d = date.fromisoformat(arguments["target_date"])
            availability = query_daily_classroom_availability_slots(
                db,
                target_date=d,
                min_capacity=arguments.get("min_capacity"),
                requires_multimedia=arguments.get("requires_multimedia"),
                match_mode=arguments.get("match_mode", "and"),
                period=arguments.get("period", "all"),
            )
            return json.dumps({"ok": True, **availability}, ensure_ascii=False)

        if tool_name == "get_daily_classroom_overview":
            d = date.fromisoformat(arguments["target_date"])
            return json.dumps(
                {"ok": True, "timeline": get_daily_classroom_timeline(db, d)},
                ensure_ascii=False,
            )

        if tool_name == "list_institution_entities":
            etype = arguments["entity_type"]
            kw = (arguments.get("keyword") or "").strip()
            result: dict = {"ok": True}

            if etype in ("classrooms", "all"):
                stmt = select(Classroom).order_by(Classroom.suite_name, Classroom.code)
                if kw:
                    stmt = stmt.where(Classroom.code.contains(kw) | Classroom.suite_name.contains(kw))
                result["classrooms"] = [
                    {
                        "id": c.id,
                        "code": c.code,
                        "suite_name": c.suite_name,
                        "room_position": c.room_position,
                        "capacity": c.capacity,
                        "has_multimedia": c.has_multimedia,
                        "ac_status": c.ac_status,
                    }
                    for c in db.scalars(stmt).all()
                ]

            if etype in ("teachers", "all"):
                stmt = select(Teacher).order_by(Teacher.id)
                if kw:
                    stmt = stmt.where(Teacher.name.contains(kw) | Teacher.subject.contains(kw))
                result["teachers"] = [
                    {
                        "id": t.id,
                        "name": t.name,
                        "subject": t.subject,
                        "tier": t.tier,
                        "payout_strategy": t.payout_strategy,
                        "payout_config": t.payout_config,
                    }
                    for t in db.scalars(stmt).all()
                ]

            if etype in ("students", "all"):
                stmt = select(Student).order_by(Student.id)
                if kw:
                    stmt = stmt.where(Student.name.contains(kw) | Student.grade_level.contains(kw))
                result["students"] = [
                    {
                        "id": s.id,
                        "name": s.name,
                        "grade_level": s.grade_level,
                        "parent_contact": s.parent_contact,
                    }
                    for s in db.scalars(stmt).all()
                ]

            if etype in ("sessions", "all"):
                d = (
                    date.fromisoformat(arguments["target_date"])
                    if arguments.get("target_date")
                    else datetime.now(tz).date()
                )
                day_start = datetime.combine(d, time(0, 0), tzinfo=tz)
                day_end = day_start + timedelta(days=1)
                sessions = db.scalars(
                    select(ClassSession)
                    .where(
                        and_(
                            ClassSession.start_time >= day_start,
                            ClassSession.start_time < day_end,
                        )
                    )
                    .order_by(ClassSession.start_time)
                ).all()
                result["sessions"] = [
                    {
                        "session_id": s.id,
                        "subject": s.subject,
                        "class_mode": s.class_mode,
                        "status": s.status,
                        "teacher": s.teacher.name,
                        "classroom": s.classroom.code,
                        "time": f"{s.start_time.astimezone(tz).strftime('%H:%M')}-{s.end_time.astimezone(tz).strftime('%H:%M')}",
                        "students": [r.student.name for r in s.records],
                    }
                    for s in sessions
                ]

            return json.dumps(result, ensure_ascii=False)

        if tool_name == "propose_entity_onboarding":
            raw_teachers = arguments.get("new_teachers") or []
            raw_students = arguments.get("new_students") or []
            raw_classrooms = arguments.get("new_classrooms") or []
            if not raw_teachers and not raw_students and not raw_classrooms:
                return json.dumps({"ok": False, "error": "至少需要提供一项待建档的老师、学生或教室信息"}, ensure_ascii=False)

            new_teachers = [
                _build_new_teacher_spec(
                    name=t["name"],
                    subject=t["subject"],
                    tier=t.get("tier", "part_time"),
                    fixed_payout=t.get("fixed_payout"),
                    one_on_one_payout=t.get("one_on_one_payout"),
                    small_class_payout=t.get("small_class_payout"),
                )
                for t in raw_teachers
            ]
            new_students = [
                {
                    "name": s["name"].strip(),
                    "grade_level": s.get("grade_level", "初二"),
                    "parent_contact": s.get("parent_contact") or f"{s['name'].strip()}家长",
                }
                for s in raw_students
            ]
            new_classrooms = []
            for c in raw_classrooms:
                dup = db.scalar(select(Classroom).where(Classroom.code == c["code"]))
                if dup:
                    return json.dumps({"ok": False, "error": f"教室编号 {c['code']} 已存在"}, ensure_ascii=False)
                new_classrooms.append(
                    {
                        "code": c["code"].strip(),
                        "suite_name": c["suite_name"].strip(),
                        "room_position": c.get("room_position", "outer"),
                        "capacity": int(c.get("capacity", 8)),
                        "has_multimedia": bool(c.get("has_multimedia", False)),
                    }
                )

            parts = []
            if new_teachers:
                parts.append(f"新老师 {'、'.join(t['name'] for t in new_teachers)}")
            if new_students:
                parts.append(f"新学生 {'、'.join(s['name'] for s in new_students)}")
            if new_classrooms:
                parts.append(f"新教室 {'、'.join(c['code'] for c in new_classrooms)}")

            payload = {
                "new_teachers": new_teachers,
                "new_students": new_students,
                "new_classrooms": new_classrooms,
            }
            draft = create_action_draft(
                db,
                action_type="onboard_entities",
                summary=f"批量建档草案：{' ｜ '.join(parts)}",
                payload=payload,
                validation_report=payload,
                thread_id=thread_id,
            )
            return json.dumps(
                {"ok": True, "draft_id": draft.id, "awaiting_human_approval": True, "proposal": payload},
                ensure_ascii=False,
            )

        if tool_name == "propose_new_session":
            auto_create = bool(arguments.get("auto_create_missing_entities", False))
            default_grade = arguments.get("default_student_grade", "初二")

            teacher, t_err = _resolve_single_teacher(db, arguments["teacher_name"])
            if t_err and t_err.get("need_clarification"):
                return json.dumps(t_err, ensure_ascii=False)

            auto_onboard_teacher: dict | None = None
            missing_teacher_name: str | None = None
            if teacher is None:
                if auto_create:
                    auto_onboard_teacher = _build_new_teacher_spec(
                        name=arguments["teacher_name"],
                        subject=arguments["subject"],
                        tier=arguments.get("new_teacher_tier", "part_time"),
                        fixed_payout=arguments.get("new_teacher_fixed_payout"),
                    )
                else:
                    missing_teacher_name = arguments["teacher_name"]

            existing_students: list[Student] = []
            auto_onboard_students: list[dict] = []
            missing_student_names: list[str] = []
            seen_stu_names: set[str] = set()

            for raw_sname in arguments["student_names"]:
                sname = raw_sname.strip()
                if not sname or sname in seen_stu_names:
                    continue
                seen_stu_names.add(sname)
                stu, s_err = _resolve_single_student(db, sname)
                if s_err and s_err.get("need_clarification"):
                    return json.dumps(s_err, ensure_ascii=False)
                if stu is not None:
                    existing_students.append(stu)
                elif auto_create:
                    auto_onboard_students.append(
                        {"name": sname, "grade_level": default_grade, "parent_contact": f"{sname}家长"}
                    )
                else:
                    missing_student_names.append(sname)

            if missing_teacher_name or missing_student_names:
                return json.dumps(
                    {
                        "ok": False,
                        "need_clarification": True,
                        "missing_teacher": missing_teacher_name,
                        "missing_students": missing_student_names,
                        "message": (
                            "系统中尚未找到上述人员的档案。请向用户确认是否为首次建档的新老师/新学生（或是否姓名有误）；"
                            "若用户确认新建档，请立即再次调用 propose_new_session 并设置 auto_create_missing_entities=true，无需用户手动去后台建档！"
                        ),
                    },
                    ensure_ascii=False,
                )

            total_headcount = len(existing_students) + len(auto_onboard_students)
            if total_headcount == 0:
                return json.dumps({"ok": False, "error": "上课学生名单不能为空"}, ensure_ascii=False)

            d = date.fromisoformat(arguments["target_date"])
            st = datetime.combine(d, time(int(arguments["start_hour"]), 0), tzinfo=tz)
            et = datetime.combine(d, time(int(arguments["end_hour"]), 0), tzinfo=tz)
            validate_meal_and_operating_hours(st, et)

            req_mm = bool(arguments.get("requires_multimedia", False))
            target_range = make_time_range(st, et)

            if teacher is not None:
                t_busy = db.scalar(
                    select(PersonReservation.id).where(
                        and_(
                            PersonReservation.person_type == "teacher",
                            PersonReservation.person_id == teacher.id,
                            PersonReservation.status == "active",
                            PersonReservation.time_range.op("&&")(target_range),
                        )
                    )
                )
                if t_busy:
                    return json.dumps(
                        {"ok": False, "conflict": True, "error": f"老师 {teacher.name} 在该时段已有排课冲突"},
                        ensure_ascii=False,
                    )

            for stu in existing_students:
                s_busy = db.scalar(
                    select(PersonReservation.id).where(
                        and_(
                            PersonReservation.person_type == "student",
                            PersonReservation.person_id == stu.id,
                            PersonReservation.status == "active",
                            PersonReservation.time_range.op("&&")(target_range),
                        )
                    )
                )
                if s_busy:
                    return json.dumps(
                        {"ok": False, "conflict": True, "error": f"学生 {stu.name} 在该时段已有排课冲突"},
                        ensure_ascii=False,
                    )

            avail_rooms = find_available_classrooms(
                db, st, et, min_capacity=total_headcount, requires_multimedia=req_mm
            )
            if arguments.get("classroom_code"):
                chosen_room = next(
                    (r for r in avail_rooms if r.code == arguments["classroom_code"]),
                    None,
                )
                if not chosen_room:
                    return json.dumps(
                        {
                            "ok": False,
                            "conflict": True,
                            "error": f"教室 {arguments['classroom_code']} 在该时段不可用（占用/容量不足 {total_headcount} 人/投屏/空调不满足）",
                            "alternative_rooms": [r.code for r in avail_rooms],
                        },
                        ensure_ascii=False,
                    )
            else:
                if not avail_rooms:
                    return json.dumps(
                        {"ok": False, "conflict": True, "error": "该时段没有满足容量与设备要求的空闲教室"},
                        ensure_ascii=False,
                    )
                chosen_room = avail_rooms[0]

            class_mode = arguments.get("class_mode") or (
                "one_on_one" if total_headcount == 1 else "small_class"
            )
            t_display_name = teacher.name if teacher else auto_onboard_teacher["name"]  # type: ignore[index]
            all_stu_names = [s.name for s in existing_students] + [s["name"] for s in auto_onboard_students]

            payload = {
                "subject": arguments["subject"],
                "class_mode": class_mode,
                "teacher_id": teacher.id if teacher else None,
                "teacher_name": t_display_name,
                "classroom_id": chosen_room.id,
                "classroom_code": chosen_room.code,
                "start_time": st.isoformat(),
                "end_time": et.isoformat(),
                "student_ids": [s.id for s in existing_students],
                "student_names": all_stu_names,
                "requires_multimedia": req_mm,
                "auto_onboard_teacher": auto_onboard_teacher,
                "auto_onboard_students": auto_onboard_students,
            }
            onboard_tag = ""
            if auto_onboard_teacher or auto_onboard_students:
                onboard_tag = " [含新人员同步建档]"

            sup_id = arguments.get("supersede_draft_id")
            draft = create_action_draft(
                db,
                action_type="create_session",
                summary=(
                    f"新建排课草案{onboard_tag}：{d} {int(arguments['start_hour']):02d}:00-{int(arguments['end_hour']):02d}:00 "
                    f"{arguments['subject']}（{t_display_name} / {chosen_room.code}）"
                ),
                payload=payload,
                validation_report={"conflict": False, **payload},
                thread_id=thread_id,
                supersede_draft_id=sup_id,
            )
            return json.dumps(
                {
                    "ok": True,
                    "draft_id": draft.id,
                    "superseded_draft_id": sup_id,
                    "awaiting_human_approval": True,
                    "proposal": payload,
                },
                ensure_ascii=False,
            )

        if tool_name == "propose_batch_schedule":
            d = date.fromisoformat(arguments["target_date"])
            task_inputs = []
            for idx, course in enumerate(arguments["courses"]):
                teacher, err = _resolve_single_teacher(db, course["teacher_name"])
                if err:
                    return json.dumps(err, ensure_ascii=False)
                assert teacher is not None
                s_ids = []
                for sname in course["student_names"]:
                    stu, s_err = _resolve_single_student(db, sname)
                    if s_err:
                        return json.dumps(s_err, ensure_ascii=False)
                    assert stu is not None
                    s_ids.append(stu.id)
                task_inputs.append(
                    {
                        "task_id": f"{course['subject']}-{idx + 1}",
                        "subject": course["subject"],
                        "teacher_id": teacher.id,
                        "student_ids": s_ids,
                        "requires_multimedia": bool(course.get("requires_multimedia", False)),
                    }
                )

            solved = solve_daily_schedule_with_db(db, target_date=d, task_inputs=task_inputs, commit=False)
            if not solved["feasible"]:
                return json.dumps({"ok": False, **solved}, ensure_ascii=False)

            draft = create_action_draft(
                db,
                action_type="batch_schedule",
                summary=f"OR-Tools 智能批量排课草案（{d} 共 {len(solved['assignments'])} 节课）",
                payload={"target_date": str(d), "assignments": solved["assignments"]},
                validation_report=solved,
                thread_id=thread_id,
            )
            return json.dumps(
                {
                    "ok": True,
                    "draft_id": draft.id,
                    "awaiting_human_approval": True,
                    **solved,
                },
                ensure_ascii=False,
            )

        if tool_name == "propose_emergency_reschedule":
            t_date = date.fromisoformat(arguments["target_date"]) if arguments.get("target_date") else None
            pref_sh = int(arguments["preferred_start_hour"]) if arguments.get("preferred_start_hour") is not None else None
            pref_eh = int(arguments["preferred_end_hour"]) if arguments.get("preferred_end_hour") is not None else None
            report = generate_reschedule_options(
                db,
                session_id=int(arguments["session_id"]),
                reason=arguments["reason"],
                preferred_period=arguments.get("preferred_period", "morning"),
                target_date=t_date,
                preferred_classroom_code=arguments.get("preferred_classroom_code"),
                preferred_teacher_name=arguments.get("preferred_teacher_name"),
                preferred_start_hour=pref_sh,
                preferred_end_hour=pref_eh,
            )
            sup_id = arguments.get("supersede_draft_id")
            draft = create_action_draft(
                db,
                action_type="reschedule",
                summary=f"课次#{arguments['session_id']} 调课/换教室草案（{arguments['reason']}）",
                payload=arguments,
                validation_report=report,
                thread_id=thread_id,
                supersede_draft_id=sup_id,
            )
            return json.dumps(
                {
                    "ok": True,
                    "draft_id": draft.id,
                    "superseded_draft_id": sup_id,
                    "awaiting_human_approval": True,
                    "report": report,
                },
                ensure_ascii=False,
            )

        if tool_name == "propose_drop_in_student":
            session = db.get(ClassSession, int(arguments["session_id"]))
            if not session or session.status != "scheduled":
                return json.dumps(
                    {"ok": False, "error": f"课次 ID={arguments['session_id']} 不存在或非待上课状态"},
                    ensure_ascii=False,
                )
            auto_create = bool(arguments.get("auto_create_missing_entities", False))
            stu, s_err = _resolve_single_student(db, arguments["student_name"])
            if s_err and s_err.get("need_clarification"):
                return json.dumps(s_err, ensure_ascii=False)

            auto_onboard_student = None
            if stu is None:
                if not auto_create:
                    return json.dumps(
                        {
                            "ok": False,
                            "need_clarification": True,
                            "missing_students": [arguments["student_name"]],
                            "message": f"未找到学生 '{arguments['student_name']}' 的档案；若为新试听/插班学生且确认新建档，请传 auto_create_missing_entities=true 再次调用即可同步建档。",
                        },
                        ensure_ascii=False,
                    )
                auto_onboard_student = {
                    "name": arguments["student_name"].strip(),
                    "grade_level": arguments.get("default_student_grade", "初二"),
                    "parent_contact": f"{arguments['student_name'].strip()}家长",
                }

            existing_ids = {r.student_id for r in session.records}
            if stu is not None and stu.id in existing_ids:
                return json.dumps(
                    {"ok": False, "error": f"学生 {stu.name} 已在该课次名单中"},
                    ensure_ascii=False,
                )
            if len(existing_ids) + 1 > session.classroom.capacity:
                return json.dumps(
                    {
                        "ok": False,
                        "conflict": True,
                        "error": f"教室 {session.classroom.code} 容量上限为 {session.classroom.capacity} 人，已满员无法插班",
                    },
                    ensure_ascii=False,
                )

            if stu is not None:
                target_range = make_time_range(session.start_time, session.end_time)
                s_busy = db.scalar(
                    select(PersonReservation.id).where(
                        and_(
                            PersonReservation.person_type == "student",
                            PersonReservation.person_id == stu.id,
                            PersonReservation.status == "active",
                            PersonReservation.time_range.op("&&")(target_range),
                        )
                    )
                )
                if s_busy:
                    return json.dumps(
                        {"ok": False, "conflict": True, "error": f"学生 {stu.name} 在该课次时段已有其他课程安排"},
                        ensure_ascii=False,
                    )

            stu_name_display = stu.name if stu else auto_onboard_student["name"]  # type: ignore[index]
            payload = {
                "session_id": session.id,
                "student_id": stu.id if stu else None,
                "student_name": stu_name_display,
                "auto_onboard_student": auto_onboard_student,
                "subject": session.subject,
                "classroom_code": session.classroom.code,
                "time": f"{session.start_time.astimezone(tz).strftime('%Y-%m-%d %H:%M')}-{session.end_time.astimezone(tz).strftime('%H:%M')}",
            }
            draft = create_action_draft(
                db,
                action_type="drop_in",
                summary=f"临时插班草案：{stu_name_display}{' [新学生建档]' if auto_onboard_student else ''} 插班加入课次#{session.id}（{session.subject}）",
                payload=payload,
                validation_report={"conflict": False, **payload},
                thread_id=thread_id,
            )
            return json.dumps(
                {"ok": True, "draft_id": draft.id, "awaiting_human_approval": True, "proposal": payload},
                ensure_ascii=False,
            )

        if tool_name == "propose_cancel_session":
            session = db.get(ClassSession, int(arguments["session_id"]))
            if not session:
                return json.dumps({"ok": False, "error": f"课次 ID={arguments['session_id']} 不存在"}, ensure_ascii=False)
            if session.status == "cancelled":
                return json.dumps({"ok": False, "error": f"课次 ID={session.id} 已处于取消状态"}, ensure_ascii=False)
            if session.payout_id is not None or any(r.bill_id is not None for r in session.records):
                return json.dumps(
                    {"ok": False, "error": f"课次 ID={session.id} 已关联结算单据，禁止直接取消，请先红冲作废账单"},
                    ensure_ascii=False,
                )

            reason = arguments.get("reason", "教务取消排课")
            payload = {
                "session_id": session.id,
                "subject": session.subject,
                "teacher_name": session.teacher.name,
                "classroom_code": session.classroom.code,
                "time": f"{session.start_time.astimezone(tz).strftime('%Y-%m-%d %H:%M')}-{session.end_time.astimezone(tz).strftime('%H:%M')}",
                "reason": reason,
            }
            draft = create_action_draft(
                db,
                action_type="cancel_session",
                summary=f"取消课次草案：课次#{session.id} {session.subject}（{session.teacher.name}）",
                payload=payload,
                validation_report=payload,
                thread_id=thread_id,
            )
            return json.dumps(
                {"ok": True, "draft_id": draft.id, "awaiting_human_approval": True, "proposal": payload},
                ensure_ascii=False,
            )

        if tool_name == "propose_classroom_ac_maintenance":
            room = db.scalar(select(Classroom).where(Classroom.code == arguments["classroom_code"]))
            if not room:
                return json.dumps({"ok": False, "error": f"未找到教室 {arguments['classroom_code']}"}, ensure_ascii=False)
            new_status = arguments.get("ac_status", "broken")
            check_date = (
                date.fromisoformat(arguments["target_date"])
                if arguments.get("target_date")
                else datetime.now(tz).date()
            )
            day_start = datetime.combine(check_date, time(0, 0), tzinfo=tz)
            day_end = day_start + timedelta(days=1)
            affected = [
                {
                    "session_id": s.id,
                    "subject": s.subject,
                    "teacher": s.teacher.name,
                    "time": f"{s.start_time.astimezone(tz).strftime('%H:%M')}-{s.end_time.astimezone(tz).strftime('%H:%M')}",
                }
                for s in db.scalars(
                    select(ClassSession).where(
                        and_(
                            ClassSession.classroom_id == room.id,
                            ClassSession.status == "scheduled",
                            ClassSession.start_time >= day_start,
                            ClassSession.start_time < day_end,
                        )
                    )
                ).all()
            ]
            payload = {
                "classroom_id": room.id,
                "classroom_code": room.code,
                "ac_status": new_status,
                "reason": arguments.get("reason", "空调状态变更"),
            }
            report = {**payload, "check_date": str(check_date), "affected_sessions": affected}
            draft = create_action_draft(
                db,
                action_type="ac_maintenance",
                summary=f"教室 {room.code} 空调状态变更草案（-> {new_status}）",
                payload=payload,
                validation_report=report,
                thread_id=thread_id,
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
            st = datetime.combine(d, time(int(arguments["start_hour"]), 0), tzinfo=tz)
            et = datetime.combine(d, time(int(arguments["end_hour"]), 0), tzinfo=tz)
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
            sup_id = arguments.get("supersede_draft_id")
            draft = create_action_draft(
                db,
                action_type="external_rental",
                summary=f"教室 {room.code} 外部出租草案（{d} {int(arguments['start_hour']):02d}:00-{int(arguments['end_hour']):02d}:00）",
                payload={
                    "classroom_id": room.id,
                    "classroom_code": room.code,
                    "start_time": st.isoformat(),
                    "end_time": et.isoformat(),
                    "note": arguments.get("note", "外部出租"),
                },
                validation_report={"conflict": False, "classroom_code": room.code},
                thread_id=thread_id,
                supersede_draft_id=sup_id,
            )
            return json.dumps(
                {
                    "ok": True,
                    "draft_id": draft.id,
                    "superseded_draft_id": sup_id,
                    "awaiting_human_approval": True,
                    "classroom": room.code,
                },
                ensure_ascii=False,
            )

        if tool_name == "cancel_pending_draft":
            target_draft = db.get(AgentActionDraft, arguments["draft_id"])
            if not target_draft:
                return json.dumps({"ok": False, "error": f"未找到草案 ID={arguments['draft_id']}"}, ensure_ascii=False)
            if target_draft.status != "pending":
                return json.dumps(
                    {"ok": False, "error": f"草案当前状态为 {target_draft.status}，仅未审批(pending)草案可撤回"},
                    ensure_ascii=False,
                )
            if thread_id and target_draft.thread_id not in (None, thread_id):
                return json.dumps({"ok": False, "error": "仅允许撤回当前会话内生成的待审批草案"}, ensure_ascii=False)

            target_draft.status = "rejected"
            rep = dict(target_draft.validation_report_json or {})
            rep["cancelled_reason"] = arguments.get("reason", "用户在多轮对话中主动撤回")
            target_draft.validation_report_json = rep
            db.commit()
            return json.dumps(
                {"ok": True, "cancelled_draft_id": target_draft.id, "status": "rejected"},
                ensure_ascii=False,
            )

        if tool_name == "get_session_preclass_reminders":
            items = get_pending_catchups_for_session(db, int(arguments["session_id"]))
            return json.dumps({"ok": True, "pending_catchups": items}, ensure_ascii=False)

        if tool_name == "get_student_billing_report":
            stu, err = _resolve_single_student(db, arguments["student_name"])
            if err:
                return json.dumps(err, ensure_ascii=False)
            assert stu is not None
            report = get_student_billing_preview(
                db,
                stu.id,
                date.fromisoformat(arguments["period_start"]),
                date.fromisoformat(arguments["period_end"]),
            )
            return json.dumps({"ok": True, "report": report}, ensure_ascii=False)

        if tool_name == "propose_attendance_submission":
            session = db.get(ClassSession, int(arguments["session_id"]))
            if not session:
                return json.dumps({"ok": False, "error": f"课次 {arguments['session_id']} 不存在"}, ensure_ascii=False)
            if session.payout_id is not None or any(r.bill_id is not None for r in session.records):
                return json.dumps(
                    {
                        "ok": False,
                        "error": f"课次 {session.id} 已关联结算账单/课酬单，禁止修改考勤；请先红冲作废对应结算单。",
                    },
                    ensure_ascii=False,
                )

            leave_set = set(arguments.get("leave_student_names", []))
            late_set = set(arguments.get("late_student_names", []))
            entries = []
            for rec in session.records:
                if rec.student.name in leave_set:
                    st_code = "leave"
                elif rec.student.name in late_set:
                    st_code = "late"
                else:
                    st_code = "present"
                entries.append(
                    {"student_id": rec.student_id, "student_name": rec.student.name, "status": st_code}
                )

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
                thread_id=thread_id,
            )
            return json.dumps(
                {"ok": True, "draft_id": draft.id, "awaiting_human_approval": True, "entries": entries},
                ensure_ascii=False,
            )

        if tool_name == "search_policy_docs":
            query = str(arguments.get("query") or "").strip()
            top_k = int(arguments.get("top_k", 4))
            res = search_knowledge_base(db, query, top_k=top_k, mode="hybrid_rerank")
            return json.dumps({"ok": True, **res}, ensure_ascii=False)

        return json.dumps({"ok": False, "error": f"未知工具: {tool_name}"}, ensure_ascii=False)
    except Exception as exc:
        return json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False)
