import json
from typing import Annotated, TypedDict

from langgraph.graph import END, StateGraph
from openai import OpenAI
from sqlalchemy.orm import Session

from app.agent.prompts import build_system_prompt
from app.agent.tools import OPENAI_TOOLS_SCHEMA, execute_tool
from app.core.config import settings


class AgentState(TypedDict):
    messages: list[dict]
    tool_calls_log: list[dict]
    draft_ids: list[str]
    step_count: int


def run_tutor_agent(db: Session, user_message: str, thread_id: str = "default") -> dict:
    """
    基于 LangGraph 的多步 Tool Calling 教务 Agent：
    llm_node -> (若有 tool_calls 且未达步数上限) -> tool_node -> llm_node -> END
    所有写操作工具仅生成 AgentActionDraft 草案并附带 draft_ids 返回前端审批，实现 Human-in-the-Loop。
    """
    if not settings.deepseek_api_key:
        return {
            "reply": "尚未配置 DEEPSEEK_API_KEY，请在项目根目录 .env 文件中填入你的 DeepSeek API Key 后重试。",
            "tool_calls": [],
            "draft_ids": [],
        }

    client = OpenAI(api_key=settings.deepseek_api_key, base_url=settings.deepseek_base_url)

    def llm_node(state: AgentState) -> AgentState:
        response = client.chat.completions.create(
            model=settings.deepseek_model,
            messages=state["messages"],
            tools=OPENAI_TOOLS_SCHEMA,
            tool_choice="auto",
            temperature=0.1,
        )
        msg = response.choices[0].message
        msg_dict: dict = {"role": "assistant", "content": msg.content or ""}
        if msg.tool_calls:
            msg_dict["tool_calls"] = [
                {
                    "id": tc.id,
                    "type": "function",
                    "function": {"name": tc.function.name, "arguments": tc.function.arguments},
                }
                for tc in msg.tool_calls
            ]
        return {
            **state,
            "messages": state["messages"] + [msg_dict],
            "step_count": state["step_count"] + 1,
        }

    def tool_node(state: AgentState) -> AgentState:
        last_msg = state["messages"][-1]
        tool_messages = []
        new_logs = list(state["tool_calls_log"])
        new_drafts = list(state["draft_ids"])

        for tc in last_msg.get("tool_calls", []):
            fn_name = tc["function"]["name"]
            fn_args = json.loads(tc["function"]["arguments"] or "{}")
            result_str = execute_tool(db, fn_name, fn_args)
            new_logs.append({"tool": fn_name, "args": fn_args, "result": json.loads(result_str)})
            parsed = json.loads(result_str)
            if parsed.get("draft_id"):
                new_drafts.append(parsed["draft_id"])
            tool_messages.append(
                {
                    "role": "tool",
                    "tool_call_id": tc["id"],
                    "content": result_str,
                }
            )
        return {
            **state,
            "messages": state["messages"] + tool_messages,
            "tool_calls_log": new_logs,
            "draft_ids": new_drafts,
        }

    def should_continue(state: AgentState) -> str:
        last_msg = state["messages"][-1]
        if last_msg.get("tool_calls") and state["step_count"] < 6:
            return "tools"
        return END

    graph = StateGraph(AgentState)
    graph.add_node("llm", llm_node)
    graph.add_node("tools", tool_node)
    graph.set_entry_point("llm")
    graph.add_conditional_edges("llm", should_continue, {"tools": "tools", END: END})
    graph.add_edge("tools", "llm")
    app_graph = graph.compile()

    init_state: AgentState = {
        "messages": [
            {"role": "system", "content": build_system_prompt()},
            {"role": "user", "content": user_message},
        ],
        "tool_calls_log": [],
        "draft_ids": [],
        "step_count": 0,
    }
    final_state = app_graph.invoke(init_state)
    final_reply = final_state["messages"][-1].get("content", "")
    return {
        "thread_id": thread_id,
        "reply": final_reply,
        "tool_calls": final_state["tool_calls_log"],
        "draft_ids": final_state["draft_ids"],
    }
