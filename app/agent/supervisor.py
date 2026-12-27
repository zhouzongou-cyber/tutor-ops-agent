"""
V3 LangGraph Multi-Agent Supervisor 分域路由器：
针对全量 18 个工具 Schema 带来的 Token 开销与跨领域路由干扰，通过 Supervisor 节点将请求精准分发至专职子专家：
1. knowledge_agent（制度与查询专员 · 6 工具）：专注 RAG 规章检索与空教室/人员只读查询，Schema 体积降低 66.7%
2. scheduling_agent（排课与应急调度专家 · 14 工具）：专注排课、OR-Tools 批量求解、调课、外租、报修、建档与草案修订
3. finance_agent（财务与考勤专员 · 6 工具）：专注口语点名考勤、补进度提醒、账单预览与退费/课酬规章查询
4. general_coordinator（跨域协同专家 · 全量 18 工具）：处理跨域复合指令或模糊跟进，确保 Tool Recall 零损失
"""
from typing import Any

from app.agent.tools import OPENAI_TOOLS_SCHEMA

AGENT_PROFILES: dict[str, dict[str, Any]] = {
    "knowledge_agent": {
        "label": "制度与查询专员",
        "description": "负责制度知识库 RAG 检索（请假/退费/课酬/押金/应急 SOP）与空教室/课表只读查询",
        "tool_names": [
            "search_policy_docs",
            "query_available_classrooms",
            "query_daily_classroom_availability",
            "get_daily_classroom_overview",
            "find_teacher_sessions",
            "list_institution_entities",
        ],
        "role_instruction": "你当前处于「制度与查询专员」专家视角：优先使用只读工具与 RAG 制度知识库精准作答；引用机构规章时务必保留 `[文档标题 § 章节]` 来源标注，严禁编造规章条款。",
    },
    "scheduling_agent": {
        "label": "排课与应急调度专家",
        "description": "负责排课、OR-Tools 批量求解、应急调课/换房、外租检查、空调报修、新师生建档与草案替换",
        "tool_names": [
            "find_teacher_sessions",
            "query_available_classrooms",
            "query_daily_classroom_availability",
            "get_daily_classroom_overview",
            "list_institution_entities",
            "propose_entity_onboarding",
            "propose_new_session",
            "propose_batch_schedule",
            "propose_emergency_reschedule",
            "propose_drop_in_student",
            "propose_cancel_session",
            "propose_classroom_ac_maintenance",
            "propose_external_rental",
            "cancel_pending_draft",
        ],
        "role_instruction": "你当前处于「排课与应急调度专家」专家视角：严格遵循营业时段与午/晚饭禁排红线，所有写库操作通过 propose_* 生成待批草案，支持定向换房与旧草案替换；注意：若用户未明确说明是新老师/新学生而库中查无此人，必须先反问确认是否为笔误或新建档，切勿擅自传 auto_create_missing_entities=true。",
    },
    "finance_agent": {
        "label": "财务与考勤专员",
        "description": "负责口语考勤点名、课前待补进度提醒、学生结算对账预览及财务/退费规章查询",
        "tool_names": [
            "find_teacher_sessions",
            "list_institution_entities",
            "get_session_preclass_reminders",
            "get_student_billing_report",
            "propose_attendance_submission",
            "search_policy_docs",
        ],
        "role_instruction": "你当前处于「财务与考勤专员」专家视角：精确处理出勤/迟到/请假/补进度核销与学生对账预览；涉及退费、红冲或课酬核算规则时先查制度知识库并给出处。",
    },
    "general_coordinator": {
        "label": "跨域协同专家",
        "description": "统筹跨领域复合教务指令，挂载全量确定性工具确保零遗漏",
        "tool_names": [t["function"]["name"] for t in OPENAI_TOOLS_SCHEMA],
        "role_instruction": "你当前处于「跨域协同专家」全量模式，可灵活联合调用制度检索、排课调度与财务考勤工具协同完成复合任务。",
    },
}

_POLICY_KEYWORDS = (
    "规定", "制度", "规章", "政策", "规则", "sop", "怎么算", "怎么收", "收费标准",
    "押金", "退费", "退款", "占坑费", "爽约", "提前多久", "提前几小时", "尾差",
    "涨价预警", "禁排", "营业时间", "应急预案", "白板降级", "红冲", "工作流程",
)
_QUERY_ONLY_KEYWORDS = (
    "空教室", "有哪些教室", "哪间教室", "时间轴", "总览", "概览", "有哪些老师", "有哪些学生", "名单",
)
_SCHEDULING_KEYWORDS = (
    "排课", "排一节", "排给", "批量排", "换教室", "换到", "调课", "调到", "请假了", "看病", "生病",
    "代课", "顶班", "插班", "取消", "外租", "租给", "出租", "空调", "报修", "修好",
    "建档", "新老师", "新学生", "作废", "撤回", "改一下", "改成", "重排", "or-tools",
)
_FINANCE_KEYWORDS = (
    "考勤", "点名", "全勤", "迟到", "早退", "讲了", "知识点", "补进度", "补课提醒",
    "课前提醒", "账单", "对账单", "花了多少钱", "课时费明细", "结算", "应收", "欠费",
)

_SCHEMA_BY_NAME: dict[str, dict[str, Any]] = {
    t["function"]["name"]: t for t in OPENAI_TOOLS_SCHEMA
}


def get_tools_for_agent(agent_role: str) -> list[dict[str, Any]]:
    profile = AGENT_PROFILES.get(agent_role) or AGENT_PROFILES["general_coordinator"]
    return [_SCHEMA_BY_NAME[n] for n in profile["tool_names"] if n in _SCHEMA_BY_NAME]


def route_to_specialist(
    user_message: str,
    recent_messages: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """
    Supervisor 确定性意图路由（零额外 LLM RTT 延迟）：
    结合当前用户输入与近期多轮上下文信号，分配最精简且不漏工具的专职专家节点。
    """
    cur = (user_message or "").lower()
    hist_text = ""
    if recent_messages:
        tail_texts = [
            str(m.get("content") or "")
            for m in recent_messages[-4:]
            if m.get("role") in ("user", "assistant")
        ]
        hist_text = " ".join(tail_texts).lower()

    combined = f"{cur} {hist_text}" if len(cur.strip()) <= 20 else cur

    has_policy = any(k in combined for k in _POLICY_KEYWORDS)
    has_sched = any(k in combined for k in _SCHEDULING_KEYWORDS)
    has_fin = any(k in combined for k in _FINANCE_KEYWORDS)
    has_query = any(k in combined for k in _QUERY_ONLY_KEYWORDS)

    # “请假”既可能出现在考勤点名（“小刚请假了，帮我录考勤”）也可能出现在老师请假调课（“李湘老师请假了”）
    if ("考勤" in combined or "点名" in combined or "全勤" in combined) and not (
        "外租" in combined or "换教室" in combined or "批量排" in combined
    ):
        has_sched = False

    # 纯问规章制度必须由「当前用户提问 cur」本身触发（绝不被上一轮助手回复里的“收费/规定”等词误导），
    # 且当前/前序指令不能包含具体的排课/外租登记/考勤写操作动词
    cur_has_policy = any(k in cur for k in _POLICY_KEYWORDS)
    is_write_command = any(
        verb in combined
        for verb in (
            "帮我排", "排一节", "排给", "帮我登记", "登记外租", "登记一下", "帮我录", "帮我取消",
            "取消掉", "取消这节", "取消今天", "取消明天", "换到", "调到", "报修", "新建档", "租给",
        )
    )
    is_pure_policy_q = cur_has_policy and not is_write_command

    if is_pure_policy_q:
        chosen = "knowledge_agent"
        reason = "命中制度规章/SOP 咨询意图，路由至「制度与查询专员」执行混合检索 RAG"
    elif has_fin and not has_sched:
        chosen = "finance_agent"
        reason = "命中考勤点名/补进度/对账意图，路由至「财务与考勤专员」"
    elif has_sched and not has_fin:
        chosen = "scheduling_agent"
        reason = "命中排课/调课/外租/维修/建档意图，路由至「排课与应急调度专家」"
    elif has_query and not has_sched and not has_fin:
        chosen = "knowledge_agent"
        reason = "命中只读空教室/资源查询意图，路由至「制度与查询专员」"
    else:
        chosen = "general_coordinator"
        reason = "跨域复合指令或多轮上下文衔接，启用「跨域协同专家」全量工具兜底"

    tools = get_tools_for_agent(chosen)
    total_tools = len(OPENAI_TOOLS_SCHEMA)
    saved_pct = round((1.0 - len(tools) / max(1, total_tools)) * 100, 1)
    profile = AGENT_PROFILES[chosen]
    return {
        "agent_role": chosen,
        "agent_label": profile["label"],
        "role_instruction": profile["role_instruction"],
        "reason": reason,
        "tool_count": len(tools),
        "total_tool_count": total_tools,
        "schema_reduction_pct": saved_pct,
        "tools": tools,
    }
