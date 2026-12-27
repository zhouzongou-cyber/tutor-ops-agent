"""
V3 MCP Client Bridge：
支持动态发现 MCPServer 暴露的工具清单与资源列表，并将 MCP Tool Schema 无缝转换为 OpenAI Function Calling Schema，
同时提供统一异步工具调用接口，供内部 Agent 与外部客户端标准复用。
"""
import json
from typing import Any

from app.mcp.server import mcp_server


async def list_mcp_tools_metadata() -> list[dict[str, Any]]:
    """动态枚举 MCP Server 注册的全部标准工具"""
    tools = await mcp_server.list_tools()
    return [
        {
            "name": t.name,
            "description": t.description or "",
            "input_schema": getattr(t, "input_schema", None) or getattr(t, "inputSchema", {}),
        }
        for t in tools
    ]


async def list_mcp_resources_metadata() -> list[dict[str, Any]]:
    """动态枚举 MCP Server 注册的全部只读资源 URI"""
    resources = await mcp_server.list_resources()
    return [
        {
            "uri": str(r.uri),
            "name": r.name,
            "description": r.description or "",
            "mime_type": getattr(r, "mime_type", None) or getattr(r, "mimeType", None) or "application/json",
        }
        for r in resources
    ]


async def convert_mcp_tools_to_openai_schema() -> list[dict[str, Any]]:
    """将标准 MCP Tool 定义转换为 OpenAI Function Calling tools schema"""
    items = await list_mcp_tools_metadata()
    return [
        {
            "type": "function",
            "function": {
                "name": item["name"],
                "description": item["description"],
                "parameters": item["input_schema"],
            },
        }
        for item in items
    ]


async def call_mcp_tool(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    """通过标准 MCPServer.call_tool 协议执行工具并解析结构化 JSON 结果"""
    result = await mcp_server.call_tool(name, arguments)
    if getattr(result, "isError", False):
        return {"ok": False, "error": str(result)}

    content_blocks = getattr(result, "content", None) or []
    texts = [getattr(b, "text", "") for b in content_blocks if hasattr(b, "text")]
    raw = "\n".join(t for t in texts if t).strip()
    if not raw:
        return {"ok": True, "raw": ""}
    try:
        return json.loads(raw)
    except Exception:
        return {"ok": True, "raw": raw}


async def read_mcp_resource(uri: str) -> str:
    """读取 MCP Server 暴露的只读资源内容"""
    blocks = await mcp_server.read_resource(uri)
    if isinstance(blocks, str):
        return blocks
    parts = []
    for b in blocks:
        if hasattr(b, "content"):
            parts.append(str(b.content))
        elif hasattr(b, "text"):
            parts.append(str(b.text))
        else:
            parts.append(str(b))
    return "\n".join(parts)
