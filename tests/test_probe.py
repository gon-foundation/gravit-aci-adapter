import asyncio
import socket

import mcp.types as t
from mcp.server.lowlevel import Server

from gravit_aci import probe
from gravit_aci.mcp_guard import ARGUMENTS, GATED, READ


def tool(name, props, required=()):
    return {"name": name, "inputSchema": {"type": "object", "properties": {p: {"type": "string"} for p in props}, "required": list(required)}}


AS_ASSUMED = [tool(n, ["query"]) for n in READ] + [tool(n, ARGUMENTS, ["referenceId"]) for n in GATED]


def test_no_differences():
    assert probe.compare(AS_ASSUMED) == []


def test_every_kind_of_difference():
    changed = [x for x in AS_ASSUMED if x["name"] not in ("perform_refund", "get_transactions")]
    changed += [tool("perform_refund", ["referenceId", "value", "currency"], ["value"]), tool("perform_payout", [])]
    assert probe.compare(changed) == [
        "tool 'get_transactions' is missing", "tool 'perform_payout' is unknown to the adapter and would be hidden",
        "perform_refund does not know the argument 'amount'",
        "perform_refund requires an argument the adapter does not send: 'value'"]


def test_probe_sends_the_headers_and_calls_no_tool():
    import uvicorn
    methods, headers = [], []

    async def on_list(ctx, params):
        methods.append("list")
        return t.ListToolsResult(tools=[t.Tool.model_validate(x) for x in AS_ASSUMED])

    async def on_call(ctx, params):
        methods.append("call")
        raise AssertionError

    app = Server("stand-in", on_list_tools=on_list, on_call_tool=on_call).streamable_http_app()

    async def recorded(scope, receive, send):
        if scope["type"] == "http":
            headers.append(dict(scope["headers"]))
        await app(scope, receive, send)

    async def main():
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        u = uvicorn.Server(uvicorn.Config(recorded, log_level="error"))
        task = asyncio.create_task(u.serve(sockets=[s]))
        while not u.started:
            await asyncio.sleep(0.01)
        tools = await probe.list_tools(f"http://127.0.0.1:{s.getsockname()[1]}/mcp", "e" * 32, "TEST")
        u.should_exit = True
        await task
        return tools
    assert probe.compare(asyncio.run(main())) == []
    assert "call" not in methods and all(h[b"x-token"] == b"TEST" and h[b"x-entity-id"] == b"e" * 32 for h in headers)
