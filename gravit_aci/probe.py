"""Compares ACI's real MCP server with what this adapter assumes. READ ONLY: it asks for
the list of tools (tools/list) and calls none of them, so no transaction can change.

    ACI_ENTITY_ID=... ACI_TOKEN=... python -m gravit_aci.probe [URL]
"""

import asyncio
import os
import sys
from typing import Any, Dict, List

from mcp.client import Client
from mcp.client.streamable_http import streamable_http_client
from mcp.shared._httpx_utils import create_mcp_http_client

from .mcp_guard import ARGUMENTS, GATED, READ

URL = "https://eu-test.oppwa.com/agentic/v1/mcp"


def compare(tools: List[Dict[str, Any]]) -> List[str]:
    """Every difference that needs a change in the adapter. Empty: the assumptions hold."""
    seen = {t["name"]: t.get("inputSchema") or {} for t in tools}
    out = [f"tool {n!r} is missing" for n in sorted((READ | set(GATED)) - set(seen))]
    out += [f"tool {n!r} is unknown to the adapter and would be hidden" for n in sorted(set(seen) - READ - set(GATED))]
    for name in sorted(set(GATED) & set(seen)):
        names = set(seen[name].get("properties", {}))
        sent = {"referenceId"} if name == "perform_reversal" else ARGUMENTS
        for what, args in (("does not know the argument", sent - names),
                           ("requires an argument the adapter does not send:", set(seen[name].get("required", [])) - sent)):
            out += [f"{name} {what} {a!r}" for a in sorted(args)]
    return out


async def list_tools(url: str, entity_id: str, token: str) -> List[Dict[str, Any]]:
    async with create_mcp_http_client(headers={"X-Entity-Id": entity_id, "X-Token": token}) as http:
        async with Client(streamable_http_client(url, http_client=http)) as client:
            return [t.model_dump(by_alias=True, exclude_none=True) for t in (await client.list_tools()).tools]


def main() -> int:
    entity_id, token = os.environ.get("ACI_ENTITY_ID"), os.environ.get("ACI_TOKEN")
    if not entity_id or not token:
        print("set ACI_ENTITY_ID and ACI_TOKEN", file=sys.stderr)
        return 2
    tools = asyncio.run(list_tools(sys.argv[1] if len(sys.argv) > 1 else URL, entity_id, token))
    differences = compare(tools)
    print(f"{len(tools)} tools listed, none called")
    print("\n".join(f"- {d}" for d in differences) or "The adapter's assumptions hold.")
    return 1 if differences else 0


if __name__ == "__main__":
    raise SystemExit(main())
