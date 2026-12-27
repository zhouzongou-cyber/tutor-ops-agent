"""
V3 标准 MCP (Model Context Protocol) Server（基于官方 mcp 2.x MCPServer）：
将 TutorOps Agent 的核心只读查询、RAG 制度检索、OR-Tools 批量排课与 HITL 提案工具封装为标准 MCP Tools 与 MCP Resources。
- 可通过 `python -m app.mcp.server` 以 stdio 传输直接接入 Claude Desktop / Cursor / Antigravity 等任意 MCP Client
- 同时支持进程内直接调用与客户端桥接（app/mcp/client_bridge.py），便于自动化测试与多 Agent 复用
"""
from datetime import date
import json
from typing import Any

from mcp.server.mcpserver import MCPServer

from app.agent.tools import execute_tool
from app.core.database import SessionLocal
from app.services.rag_service import list_knowledge_documents

mcp_server = MCPServer(
    name="tutor-ops-agent",
    instructions=(
        "TutorOps Agent MCP Server：提供教培排课空教室查询、制度知识库混合检索 RAG、"
        "师生课表查询、账单预览及受控 Human-in-the-Loop 排课/调课提案能力。"
    ),
)


def _run_tool_json(tool_name: str, args: dict[str, Any], thread_id: str = "mcp") -> str:
    with SessionLocal() as db:
        return execute_tool(db, tool_name, args, thread_id=thread_id)


@mcp_server.tool(
    name="search_policy_docs",
    description="【只读 RAG】基于混合检索（Dense 向量 + BM25 + RRF + 重排）检索教培机构请假、退费、课酬、外租押金、空调应急与排课 SOP 制度条款，返回带精确出处引用的证据块。",
)
def mcp_search_policy_docs(query: str, top_k: int = 4) -> str:
    return _run_tool_json("search_policy_docs", {"query": query, "top_k": top_k})


@mcp_server.tool(
    name="query_daily_classroom_availability",
    description="【只读】按一天 5 个标准 2 小时槽位查询可用教室列表，支持 match_mode='or' 或 'and' 多条件组合。",
)
def mcp_query_daily_classroom_availability(
    target_date: str,
    min_capacity: int | None = None,
    requires_multimedia: bool | None = None,
    match_mode: str = "and",
    period: str = "all",
) -> str:
    args: dict[str, Any] = {
        "target_date": target_date,
        "match_mode": match_mode,
        "period": period,
    }
    if min_capacity is not None:
        args["min_capacity"] = min_capacity
    if requires_multimedia is not None:
        args["requires_multimedia"] = requires_multimedia
    return _run_tool_json("query_daily_classroom_availability", args)


@mcp_server.tool(
    name="query_available_classrooms",
    description="【只读】查询指定日期与起止小时段内空闲可用教室（自动排除已排课、外租与空调故障教室）。",
)
def mcp_query_available_classrooms(
    target_date: str,
    start_hour: int,
    end_hour: int,
    min_capacity: int = 1,
    requires_multimedia: bool = False,
) -> str:
    return _run_tool_json(
        "query_available_classrooms",
        {
            "target_date": target_date,
            "start_hour": start_hour,
            "end_hour": end_hour,
            "min_capacity": min_capacity,
            "requires_multimedia": requires_multimedia,
        },
    )


@mcp_server.tool(
    name="find_teacher_sessions",
    description="【只读】按老师姓名和日期查询课次列表与 session_id。",
)
def mcp_find_teacher_sessions(teacher_name: str, target_date: str) -> str:
    return _run_tool_json("find_teacher_sessions", {"teacher_name": teacher_name, "target_date": target_date})


@mcp_server.tool(
    name="get_daily_classroom_overview",
    description="【只读】获取指定日期全机构 8 间教室的排课、外租与维修占用时间轴总览。",
)
def mcp_get_daily_classroom_overview(target_date: str) -> str:
    return _run_tool_json("get_daily_classroom_overview", {"target_date": target_date})


@mcp_server.tool(
    name="get_student_billing_report",
    description="【只读】查询学生在指定日期区间内的出勤、请假待补进度与应付学费明细。",
)
def mcp_get_student_billing_report(student_name: str, period_start: str, period_end: str) -> str:
    return _run_tool_json(
        "get_student_billing_report",
        {"student_name": student_name, "period_start": period_start, "period_end": period_end},
    )


@mcp_server.tool(
    name="propose_emergency_reschedule",
    description="【HITL 写草案】生成应急调课/定向换教室待审批草案，不直接写正式课表，须管理员审批后原子落库。",
)
def mcp_propose_emergency_reschedule(
    session_id: int,
    reason: str,
    preferred_classroom_code: str | None = None,
    preferred_start_hour: int | None = None,
    preferred_end_hour: int | None = None,
    preferred_teacher_name: str | None = None,
) -> str:
    args: dict[str, Any] = {"session_id": session_id, "reason": reason}
    if preferred_classroom_code:
        args["preferred_classroom_code"] = preferred_classroom_code
    if preferred_start_hour is not None:
        args["preferred_start_hour"] = preferred_start_hour
    if preferred_end_hour is not None:
        args["preferred_end_hour"] = preferred_end_hour
    if preferred_teacher_name:
        args["preferred_teacher_name"] = preferred_teacher_name
    return _run_tool_json("propose_emergency_reschedule", args)


@mcp_server.tool(
    name="propose_external_rental",
    description="【HITL 写草案】校验指定教室某时段是否可外租，无冲突则生成待审批外租草案。",
)
def mcp_propose_external_rental(
    classroom_code: str,
    target_date: str,
    start_hour: int,
    end_hour: int,
    note: str = "外部出租",
) -> str:
    return _run_tool_json(
        "propose_external_rental",
        {
            "classroom_code": classroom_code,
            "target_date": target_date,
            "start_hour": start_hour,
            "end_hour": end_hour,
            "note": note,
        },
    )


@mcp_server.resource(
    "tutorops://policies/index",
    name="policy_index",
    description="教培机构规章制度知识库目录清单",
    mime_type="application/json",
)
def mcp_resource_policy_index() -> str:
    with SessionLocal() as db:
        docs = list_knowledge_documents(db)
        brief = [
            {"doc_key": d["doc_key"], "title": d["title"], "chunk_count": d["chunk_count"]}
            for d in docs
        ]
        return json.dumps({"documents": brief}, ensure_ascii=False, indent=2)


@mcp_server.resource(
    "tutorops://classrooms/today",
    name="today_classroom_overview",
    description="今日全机构教室实时占用时间轴快照",
    mime_type="application/json",
)
def mcp_resource_today_overview() -> str:
    return _run_tool_json("get_daily_classroom_overview", {"target_date": str(date.today())})


if __name__ == "__main__":
    mcp_server.run(transport="stdio")
