"""
V4 MCP Streamable HTTP 远程传输端点（JSON-RPC 2.0 over HTTP POST /mcp）：
让外部 MCP Client（Cursor / Trae / Claude / Coze / curl）可直接通过公网 HTTPS URL
发现并调用 TutorOps Agent 的标准 MCP Tools 与 MCP Resources，不再局限于本地 stdio。
"""
import json
import secrets
from typing import Any

from fastapi import APIRouter, Header, Request
from fastapi.responses import JSONResponse

from app.core.config import settings
from app.mcp.client_bridge import (
    call_mcp_tool,
    list_mcp_resources_metadata,
    list_mcp_tools_metadata,
    read_mcp_resource,
)

mcp_http_router = APIRouter(tags=["mcp-streamable-http"])

MCP_PROTOCOL_VERSION = "2025-03-26"


def _check_mcp_auth(authorization: str | None) -> JSONResponse | None:
    if not settings.mcp_auth_token:
        return None
    expected = f"Bearer {settings.mcp_auth_token}"
    if not authorization or not secrets.compare_digest(authorization.strip(), expected):
        return JSONResponse(
            status_code=401,
            content={
                "jsonrpc": "2.0",
                "id": None,
                "error": {"code": -32001, "message": "Unauthorized MCP request: invalid Bearer token"},
            },
        )
    return None


@mcp_http_router.get("/mcp")
async def mcp_endpoint_info():
    """MCP Streamable HTTP 端点能力发现元数据"""
    tools = await list_mcp_tools_metadata()
    resources = await list_mcp_resources_metadata()
    return {
        "server": "tutor-ops-agent",
        "protocol": "Model Context Protocol (Streamable HTTP / JSON-RPC 2.0)",
        "protocolVersion": MCP_PROTOCOL_VERSION,
        "endpoint": "/mcp",
        "auth_required": bool(settings.mcp_auth_token),
        "methods": [
            "initialize",
            "ping",
            "tools/list",
            "tools/call",
            "resources/list",
            "resources/read",
        ],
        "tool_count": len(tools),
        "resource_count": len(resources),
    }


@mcp_http_router.post("/mcp")
async def mcp_jsonrpc_handler(
    request: Request,
    authorization: str | None = Header(default=None, alias="Authorization"),
):
    """标准 MCP JSON-RPC 2.0 Streamable HTTP 处理器"""
    auth_err = _check_mcp_auth(authorization)
    if auth_err is not None:
        return auth_err

    try:
        body = await request.json()
    except Exception:
        return JSONResponse(
            status_code=400,
            content={
                "jsonrpc": "2.0",
                "id": None,
                "error": {"code": -32700, "message": "Parse error: invalid JSON payload"},
            },
        )

    if not isinstance(body, dict) or body.get("jsonrpc") != "2.0" or not body.get("method"):
        return JSONResponse(
            status_code=400,
            content={
                "jsonrpc": "2.0",
                "id": body.get("id") if isinstance(body, dict) else None,
                "error": {"code": -32600, "message": "Invalid Request: expected JSON-RPC 2.0 object"},
            },
        )

    req_id = body.get("id")
    method = str(body["method"])
    params = body.get("params") or {}

    def _ok(result: Any) -> JSONResponse:
        return JSONResponse(
            content={"jsonrpc": "2.0", "id": req_id, "result": result},
            headers={"MCP-Protocol-Version": MCP_PROTOCOL_VERSION},
        )

    def _err(code: int, msg: str) -> JSONResponse:
        return JSONResponse(
            status_code=200,
            content={"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": msg}},
            headers={"MCP-Protocol-Version": MCP_PROTOCOL_VERSION},
        )

    try:
        if method == "initialize":
            return _ok(
                {
                    "protocolVersion": MCP_PROTOCOL_VERSION,
                    "capabilities": {"tools": {"listChanged": False}, "resources": {"subscribe": False}},
                    "serverInfo": {"name": "tutor-ops-agent", "version": "0.4.0"},
                }
            )
        if method in ("notifications/initialized", "ping"):
            return _ok({})
        if method == "tools/list":
            tools = await list_mcp_tools_metadata()
            return _ok(
                {
                    "tools": [
                        {
                            "name": t["name"],
                            "description": t["description"],
                            "inputSchema": t["input_schema"],
                        }
                        for t in tools
                    ]
                }
            )
        if method == "tools/call":
            tool_name = str(params.get("name") or "")
            tool_args = params.get("arguments") or {}
            if not tool_name:
                return _err(-32602, "Invalid params: missing tool name")
            res = await call_mcp_tool(tool_name, tool_args)
            return _ok(
                {
                    "content": [{"type": "text", "text": json.dumps(res, ensure_ascii=False)}],
                    "isError": False,
                }
            )
        if method == "resources/list":
            resources = await list_mcp_resources_metadata()
            return _ok(
                {
                    "resources": [
                        {
                            "uri": r["uri"],
                            "name": r["name"],
                            "description": r["description"],
                            "mimeType": r["mime_type"],
                        }
                        for r in resources
                    ]
                }
            )
        if method == "resources/read":
            uri = str(params.get("uri") or "")
            if not uri:
                return _err(-32602, "Invalid params: missing resource uri")
            text = await read_mcp_resource(uri)
            return _ok(
                {
                    "contents": [
                        {"uri": uri, "mimeType": "application/json", "text": text}
                    ]
                }
            )
        return _err(-32601, f"Method not found: {method}")
    except Exception as exc:
        return _err(-32603, f"Internal MCP error: {exc}")
