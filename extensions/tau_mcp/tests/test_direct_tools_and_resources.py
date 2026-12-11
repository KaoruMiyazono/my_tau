"""Tests for directTools promotion and MCP Resources discovery/reading."""

from __future__ import annotations

import asyncio
import json
import sys
from contextlib import AsyncExitStack
from dataclasses import dataclass
from pathlib import Path
from typing import Any

EXT_ROOT = Path(__file__).resolve().parents[2]
if str(EXT_ROOT) not in sys.path:
    sys.path.insert(0, str(EXT_ROOT))

from tau_mcp.cache import MetadataCache, compute_server_hash  # noqa: E402
from tau_mcp.direct_tools import build_direct_tools  # noqa: E402
from tau_mcp.manager import McpServerManager  # noqa: E402
from tau_mcp.proxy_tool import build_mcp_proxy_tool  # noqa: E402
from tau_mcp.types import (  # noqa: E402
    CachedTool,
    McpConfig,
    ServerCacheEntry,
    ServerConfig,
)

from tau_coding import TauResourcePaths  # noqa: E402
from tau_coding.extensions import ExtensionRuntime  # noqa: E402

EXTENSION_DIR = Path(__file__).resolve().parents[1]


@dataclass
class _FakeTool:
    name: str
    description: str
    input_schema: dict[str, Any]


@dataclass
class _FakeResource:
    uri: str
    name: str
    description: str = ""
    mime_type: str = "text/markdown"


@dataclass
class _FakeResourceContent:
    uri: str
    text: str


@dataclass
class _FakeReadResourceResult:
    contents: list[_FakeResourceContent]


@dataclass
class _FakeListResourcesResult:
    resources: list[_FakeResource]


@dataclass
class _FakeListToolsResult:
    tools: list[_FakeTool]


@dataclass
class _FakeText:
    text: str
    type: str = "text"


@dataclass
class _FakeCallResult:
    content: list[Any]
    is_error: bool = False


@dataclass
class _FakeInit:
    instructions: str | None = None


class _ResourcefulSession:
    async def initialize(self) -> _FakeInit:
        return _FakeInit()

    async def list_tools(self, *, params: Any = None) -> _FakeListToolsResult:
        del params
        return _FakeListToolsResult(
            tools=[
                _FakeTool(
                    name="ping",
                    description="Ping server",
                    input_schema={"type": "object", "properties": {"msg": {"type": "string"}}},
                ),
                _FakeTool(
                    name="hidden_tool",
                    description="Not promoted",
                    input_schema={"type": "object", "properties": {}},
                ),
            ]
        )

    async def list_resources(self) -> _FakeListResourcesResult:
        return _FakeListResourcesResult(
            resources=[
                _FakeResource(
                    uri="docs://intro",
                    name="Introduction",
                    description="Getting started guide",
                )
            ]
        )

    async def read_resource(self, uri: str) -> _FakeReadResourceResult:
        return _FakeReadResourceResult(
            contents=[_FakeResourceContent(uri=uri, text=f"# Content for {uri}")]
        )

    async def call_tool(
        self,
        name: str,
        arguments: dict[str, Any] | None = None,
        read_timeout_seconds: float | None = None,
        progress_callback: Any = None,
    ) -> _FakeCallResult:
        del read_timeout_seconds, progress_callback
        msg = (arguments or {}).get("msg", "")
        return _FakeCallResult(content=[_FakeText(text=f"{name}:{msg}")])


def test_direct_tools_and_resources_end_to_end(tmp_path: Path) -> None:
    async def _run() -> None:
        async def _factory(server: ServerConfig, stack: AsyncExitStack) -> _ResourcefulSession:
            del server, stack
            return _ResourcefulSession()

        cfg = McpConfig(
            servers={
                "docs": ServerConfig(
                    name="docs",
                    command="fake-docs",
                    direct_tools=("ping",),
                )
            }
        )
        cache = MetadataCache(tmp_path / "mcp-cache.json")
        manager = McpServerManager(cfg, cache, session_factory=_factory)
        proxy = build_mcp_proxy_tool(manager)

        # Connect populates tools + resources in cache
        await proxy.execute("c1", {"connect": "docs"})

        # List and read resources through proxy
        res_list = await proxy.execute("c2", {"resources": "docs"})
        assert "docs://intro" in res_list.text
        assert "Introduction" in res_list.text

        res_body = await proxy.execute(
            "c3", {"readResource": "docs://intro", "server": "docs"}
        )
        assert "# Content for docs://intro" in res_body.text

        # Promote direct tools from catalog: only `ping` should be promoted
        direct_tools = build_direct_tools(manager)
        assert [t.name for t in direct_tools] == ["docs_ping"]

        direct_res = await direct_tools[0].execute("c4", {"msg": "hello"})
        assert "ping:hello" in direct_res.text
        assert direct_tools[0].render_call is not None
        assert direct_tools[0].render_call({"msg": "hello"}) == "▸ docs_ping(msg)"
        await manager.close_all()

    asyncio.run(_run())


def test_cached_direct_tools_register_synchronously_on_extension_load(tmp_path: Path) -> None:
    tau_home = tmp_path / "tau"
    agents_home = tmp_path / "agents"
    project = tmp_path / "project"
    tau_home.mkdir()
    agents_home.mkdir()
    project.mkdir()

    # Configure a user server with directTools=true
    (tau_home / "mcp.json").write_text(
        json.dumps(
            {
                "mcpServers": {
                    "calc": {
                        "command": "fake-calc",
                        "directTools": True,
                    }
                }
            }
        ),
        encoding="utf-8",
    )

    # Pre-populate valid disk cache matching the server's config hash
    server = ServerConfig(name="calc", command="fake-calc", direct_tools=True)
    cache = MetadataCache(tau_home / "mcp-cache.json")
    cache.put(
        "calc",
        ServerCacheEntry(
            config_hash=compute_server_hash(server),
            cached_at=1000.0,
            tools=(
                CachedTool(
                    name="calc_add",
                    original_name="add",
                    description="Add two numbers.",
                    input_schema={
                        "type": "object",
                        "properties": {"a": {"type": "number"}, "b": {"type": "number"}},
                    },
                ),
            ),
        ),
    )

    paths = TauResourcePaths(root=tau_home, cwd=project, agents_root=agents_home)
    runtime = ExtensionRuntime()
    runtime.load(paths, extra_paths=(EXTENSION_DIR,), include_resource_dirs=False)

    tool_names = [tool.name for tool in runtime.compose_tools(())]
    assert "mcp" in tool_names
    assert "calc_add" in tool_names
