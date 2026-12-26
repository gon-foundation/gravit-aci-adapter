"""The guard as a real MCP server (Streamable HTTP), with the MCP Python SDK.

    agent --MCP--> this server --MCP + X-Entity-Id, X-Token--> ACI's MCP server
"""

import json
from datetime import datetime, timezone
from typing import Any, Callable, Dict

import mcp.types as t
from mcp.server.lowlevel import Server

from .mcp_guard import Guard


def utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def upstream_call(client) -> Callable[[str, Dict[str, Any]], Any]:
    """`client`: an open mcp.client.Client connected to ACI's server."""
    async def call(name: str, arguments: Dict[str, Any]) -> Dict[str, Any]:
        r = await client.call_tool(name, arguments)
        if r.is_error:
            return {"error": "the tool reported an error"}  # effect unknown
        if r.structured_content is not None:
            return r.structured_content
        return json.loads(r.content[0].text)
    return call


def guard_server(guard: Guard, client, clock: Callable[[], str] = utc_now) -> Server:
    async def list_tools(ctx, params) -> t.ListToolsResult:
        up = [x.model_dump(by_alias=True, exclude_none=True) for x in (await client.list_tools()).tools]
        return t.ListToolsResult(tools=[t.Tool.model_validate(x) for x in guard.tools(up)])

    async def call_tool(ctx, params) -> t.CallToolResult:
        out = await guard.call(params.name, params.arguments or {}, clock())
        ok = out["status"] in ("passed", "success", "pending", "review")
        return t.CallToolResult(content=[t.TextContent(type="text", text=json.dumps(out, sort_keys=True))], is_error=not ok)

    return Server("gravit-guard-for-aci", version="0.1.0", on_list_tools=list_tools, on_call_tool=call_tool)
