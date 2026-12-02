"""Guards against MCP SDK API breaks (e.g. FastMCP -> MCPServer in mcp 2.x)."""

from __future__ import annotations

import asyncio
import inspect

import mcp_server


def test_mcp_server_imports_and_registers_tools() -> None:
    res = mcp_server.mcp.list_tools()
    resolved = asyncio.run(res) if inspect.isawaitable(res) else res
    tools = resolved.tools if hasattr(resolved, "tools") else resolved
    assert {t.name for t in tools} == set("review_sql,quick_check".split(","))
