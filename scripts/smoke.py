"""Smoke-test a running mock-mcp over HTTP or stdio.

    uv run scripts/smoke.py http://localhost:8000/mcp
    uv run scripts/smoke.py http://localhost:8000/mcp --token secret
    uv run scripts/smoke.py stdio
"""

from __future__ import annotations

import argparse
import sys

import anyio
import httpx2 as httpx
from mcp import Client, StdioServerParameters
from mcp.client.streamable_http import streamable_http_client


async def run(target: str, token: str) -> int:
    if target == "stdio":
        server = StdioServerParameters(command=sys.executable, args=["-m", "mock_mcp", "--transport", "stdio"])
        client = Client(server)
    else:
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        http = httpx.AsyncClient(headers=headers, timeout=30)
        client = Client(streamable_http_client(target, http_client=http))

    async with client as c:
        tools = (await c.list_tools()).tools
        print(f"tools ({len(tools)}): {', '.join(t.name for t in tools)}")
        r = await c.call_tool("add", {"a": 2, "b": 40})
        print(f"add(2, 40) -> {r.structured_content}")
        r = await c.call_tool("get_weather", {"city": "Bozeman"})
        print(f"get_weather -> {r.structured_content}")
        r = await c.call_tool("fail", {"message": "expected"})
        print(f"fail -> is_error={r.is_error}")
        res = await c.read_resource("mock://info")
        print(f"mock://info -> {res.contents[0].text.splitlines()[1].strip()} ...")  # type: ignore[union-attr]
    print("OK")
    return 0


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("target", help="MCP URL, or 'stdio'")
    p.add_argument("--token", default="")
    a = p.parse_args()
    sys.exit(anyio.run(run, a.target, a.token))


if __name__ == "__main__":
    main()
