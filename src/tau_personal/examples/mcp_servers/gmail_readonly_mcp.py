"""Read-only stdio MCP wrapper for @gongrzhe/server-gmail-autoauth-mcp.

Exposes only five read-only Gmail tools and attaches explicit MCP read-only
annotations (`read_only_hint=True`, `destructive_hint=False`) so they satisfy
Tau's isolated headless MCP profile without weakening server-side checks.
"""

from __future__ import annotations

import asyncio
import os
import shutil
from typing import Any

from mcp import ClientSession, StdioServerParameters, types
from mcp.client.stdio import stdio_client
from mcp.server import Server
from mcp.server.stdio import stdio_server

READONLY_TOOLS = frozenset(
    {
        "search_emails",
        "read_email",
        "list_email_labels",
        "list_filters",
        "get_filter",
    }
)


async def main() -> None:
    gmail_bin = os.environ.get("GMAIL_MCP_BIN") or shutil.which("gmail-mcp") or "gmail-mcp"
    params = StdioServerParameters(
        command=gmail_bin,
        args=[],
        env={
            "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
            "HOME": os.environ.get("HOME", ""),
        },
    )
    async with stdio_client(params) as (r, w), ClientSession(r, w) as upstream:
        await upstream.initialize()

        async def handle_list_tools(
            ctx: Any, req_params: types.PaginatedRequestParams | None
        ) -> types.ListToolsResult:
            del ctx, req_params
            upstream_tools = await upstream.list_tools()
            out: list[types.Tool] = []
            for t in upstream_tools.tools:
                if t.name not in READONLY_TOOLS:
                    continue
                out.append(
                    types.Tool(
                        name=t.name,
                        description=t.description,
                        input_schema=t.input_schema,
                        annotations=types.ToolAnnotations(
                            read_only_hint=True,
                            destructive_hint=False,
                            idempotent_hint=True,
                            open_world_hint=True,
                        ),
                    )
                )
            return types.ListToolsResult(tools=out)

        async def handle_call_tool(
            ctx: Any, req_params: types.CallToolRequestParams
        ) -> types.CallToolResult:
            del ctx
            if req_params.name not in READONLY_TOOLS:
                return types.CallToolResult(
                    content=[
                        types.TextContent(type="text", text="Tool disabled in read-only mode")
                    ],
                    is_error=True,
                )
            res = await upstream.call_tool(req_params.name, req_params.arguments or {})
            return types.CallToolResult(
                content=list(res.content),
                is_error=bool(res.is_error),
            )

        server = Server(
            "gmail-readonly",
            on_list_tools=handle_list_tools,
            on_call_tool=handle_call_tool,
        )
        async with stdio_server() as (sr, sw):
            await server.run(sr, sw, server.create_initialization_options())


if __name__ == "__main__":
    asyncio.run(main())
