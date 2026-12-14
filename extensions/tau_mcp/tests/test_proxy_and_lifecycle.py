"""End-to-end offline tests for McpServerManager, proxy tool, lifecycle, and trust."""

from __future__ import annotations

import asyncio
import sys
from contextlib import AsyncExitStack
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

EXT_ROOT = Path(__file__).resolve().parents[2]
if str(EXT_ROOT) not in sys.path:
    sys.path.insert(0, str(EXT_ROOT))

from tau_mcp.cache import MetadataCache  # noqa: E402
from tau_mcp.manager import McpServerManager  # noqa: E402
from tau_mcp.proxy_tool import build_mcp_proxy_tool  # noqa: E402
from tau_mcp.types import AdapterSettings, McpConfig, ServerConfig  # noqa: E402


@dataclass
class _FakeAnnotation:
    read_only_hint: bool | None = None
    destructive_hint: bool | None = None


@dataclass
class _FakeTool:
    name: str
    description: str
    input_schema: dict[str, Any]
    annotations: _FakeAnnotation | None = None


@dataclass
class _FakeText:
    text: str
    type: str = "text"


@dataclass
class _FakeCallResult:
    content: list[Any]
    is_error: bool = False
    structured_content: Any = None


@dataclass
class _FakeListResult:
    tools: list[_FakeTool]
    next_cursor: str | None = None


@dataclass
class _FakeInitResult:
    instructions: str | None = None


@dataclass
class FakeMcpSession:
    tools: list[_FakeTool]
    instructions: str | None = "Fake MCP instructions."
    calls: list[tuple[str, dict[str, Any]]] = field(default_factory=list)
    closed: bool = False
    response_text: str = "pong"

    async def initialize(self) -> _FakeInitResult:
        return _FakeInitResult(instructions=self.instructions)

    async def list_tools(self, *, params: Any = None) -> _FakeListResult:
        del params
        return _FakeListResult(tools=self.tools)

    async def call_tool(
        self,
        name: str,
        arguments: dict[str, Any] | None = None,
        read_timeout_seconds: float | None = None,
        progress_callback: Any = None,
    ) -> _FakeCallResult:
        del read_timeout_seconds
        args = dict(arguments or {})
        self.calls.append((name, args))
        if progress_callback is not None:
            await progress_callback(1.0, 1.0, "done")
        text = f"{self.response_text}:{args.get('q', '')}"
        return _FakeCallResult(content=[_FakeText(text=text)])


def test_proxy_connect_search_describe_call_and_shutdown(tmp_path: Path) -> None:
    async def _run() -> None:
        sessions: list[FakeMcpSession] = []

        async def _factory(server: ServerConfig, stack: AsyncExitStack) -> FakeMcpSession:
            del server
            sess = FakeMcpSession(
                tools=[
                    _FakeTool(
                        name="search-docs",
                        description="Search documentation pages.",
                        input_schema={
                            "type": "object",
                            "properties": {"q": {"type": "string"}},
                            "required": ["q"],
                        },
                        annotations=_FakeAnnotation(read_only_hint=True),
                    )
                ]
            )
            sessions.append(sess)

            def _mark_closed() -> None:
                sess.closed = True

            stack.callback(_mark_closed)
            return sess

        config = McpConfig(
            settings=AdapterSettings(output_guard_max_chars=400),
            servers={
                "docs": ServerConfig(name="docs", command="fake-docs", source_scope="user"),
            },
        )
        cache = MetadataCache(tmp_path / "mcp-cache.json")
        manager = McpServerManager(config, cache, session_factory=_factory)
        tool = build_mcp_proxy_tool(manager)

        # 1. Status before connect (lazy: no session spawned yet)
        status_res = await tool.execute("c1", {})
        assert "docs: idle" in status_res.text
        assert len(sessions) == 0

        # 2. Connect discovers tools and persists cache (also notes instructions availability)
        conn_res = await tool.execute("c2", {"connect": "docs"})
        assert "1 tools cached" in conn_res.text
        assert "Server instructions available" in conn_res.text
        assert (tmp_path / "mcp-cache.json").is_file()

        # 3. Search & describe work from catalog; first describe injects instructions once
        search_res = await tool.execute("c3", {"search": "documentation"})
        assert "docs_search-docs(q)" in search_res.text

        desc_res = await tool.execute("c4", {"describe": "docs_search_docs"})
        assert "Hints: read-only" in desc_res.text
        assert '"q"' in desc_res.text
        assert "Server Instructions:" in desc_res.text
        assert "Fake MCP instructions." in desc_res.text

        desc_res_repeat = await tool.execute("c4b", {"describe": "docs_search_docs"})
        assert "Server Instructions:" not in desc_res_repeat.text

        # 4. Call with JSON string args and progress callback
        progress_updates: list[str] = []
        call_res = await tool.execute(
            "c5",
            {"tool": "docs_search_docs", "args": '{"q": "tau"}'},
            on_update=lambda r: progress_updates.append(r.text),
        )
        assert "pong:tau" in call_res.text
        assert len(progress_updates) == 1
        assert sessions[0].calls == [("search-docs", {"q": "tau"})]

        # 5. Output guard truncates oversized result and writes file
        sessions[0].response_text = "x" * 500
        big_res = await tool.execute("c6", {"tool": "docs_search_docs", "args": {"q": "big"}})
        assert "MCP output truncated" in big_res.text
        assert isinstance(big_res.details, dict)
        saved_path = big_res.details.get("savedOutputPath")
        assert isinstance(saved_path, str) and Path(saved_path).is_file()

        # 6. Clean shutdown closes session
        await manager.close_all()
        assert sessions[0].closed is True

    asyncio.run(_run())


def test_untrusted_project_server_is_blocked(tmp_path: Path) -> None:
    async def _run() -> None:
        called = False

        async def _factory(server: ServerConfig, stack: AsyncExitStack) -> FakeMcpSession:
            nonlocal called
            del server, stack
            called = True
            return FakeMcpSession(tools=[])

        config = McpConfig(
            servers={
                "proj": ServerConfig(name="proj", command="fake-proj", source_scope="project"),
            }
        )
        cache = MetadataCache(tmp_path / "cache.json")
        manager = McpServerManager(config, cache, session_factory=_factory)
        tool = build_mcp_proxy_tool(manager)

        assert manager.get_status("proj") == "blocked"
        res = await tool.execute("c1", {"connect": "proj"})
        assert "blocked" in res.text.lower()
        assert called is False

        # Once host marks project trusted, connection succeeds
        manager.set_project_trusted(True)
        res2 = await tool.execute("c2", {"connect": "proj"})
        assert "Connected to MCP server 'proj'" in res2.text
        assert called is True
        await manager.close_all()

    asyncio.run(_run())


def test_idle_timeout_respects_lifecycle(tmp_path: Path) -> None:
    async def _run() -> None:
        async def _factory(server: ServerConfig, stack: AsyncExitStack) -> FakeMcpSession:
            del server, stack
            return FakeMcpSession(tools=[])

        config = McpConfig(
            settings=AdapterSettings(idle_timeout_minutes=0.0001),
            servers={
                "lazy_srv": ServerConfig(name="lazy_srv", command="a", lifecycle="lazy"),
                "sticky_srv": ServerConfig(
                    name="sticky_srv", command="b", lifecycle="lazy-keep-alive"
                ),
            },
        )
        cache = MetadataCache(tmp_path / "cache.json")
        manager = McpServerManager(config, cache, session_factory=_factory)
        await manager.connect("lazy_srv")
        await manager.connect("sticky_srv")
        await asyncio.sleep(0.02)

        closed = await manager.close_idle()
        assert closed == ["lazy_srv"]
        assert manager.get_status("lazy_srv") == "idle"
        assert manager.get_status("sticky_srv") == "connected"
        await manager.close_all()

    asyncio.run(_run())
