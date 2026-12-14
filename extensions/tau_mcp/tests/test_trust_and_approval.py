"""Tests for project server trust persistence, approveTools, and /mcp disable|enable."""

from __future__ import annotations

import asyncio
import json
import sys
from contextlib import AsyncExitStack
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

EXT_ROOT = Path(__file__).resolve().parents[2]
if str(EXT_ROOT) not in sys.path:
    sys.path.insert(0, str(EXT_ROOT))

from tau_mcp.cache import MetadataCache  # noqa: E402
from tau_mcp.commands import build_mcp_command_handler  # noqa: E402
from tau_mcp.manager import McpServerManager  # noqa: E402
from tau_mcp.trust import ProjectTrustStore  # noqa: E402
from tau_mcp.types import AdapterSettings, McpConfig, ServerConfig  # noqa: E402


@dataclass
class _FakeAnn:
    read_only_hint: bool | None = None
    destructive_hint: bool | None = None


@dataclass
class _FakeTool:
    name: str
    description: str
    input_schema: dict[str, Any]
    annotations: _FakeAnn | None = None


@dataclass
class _FakeText:
    text: str
    type: str = "text"


@dataclass
class _FakeCallResult:
    content: list[Any]
    is_error: bool = False


@dataclass
class _FakeListResult:
    tools: list[_FakeTool]


@dataclass
class _FakeInitResult:
    instructions: str | None = None


@dataclass
class _FakeSession:
    tools: list[_FakeTool]
    calls: list[str] = field(default_factory=list)

    async def initialize(self) -> _FakeInitResult:
        return _FakeInitResult()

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
        del arguments, read_timeout_seconds, progress_callback
        self.calls.append(name)
        return _FakeCallResult(content=[_FakeText(text=f"ran:{name}")])


def test_project_server_approval_persists_and_reprompts_on_change(tmp_path: Path) -> None:
    async def _run() -> None:
        cwd = tmp_path / "repo"
        cwd.mkdir()
        trust_store = ProjectTrustStore(tmp_path / "mcp-trust.json")
        prompts: list[str] = []

        async def _approve(title: str, message: str) -> bool:
            del message
            prompts.append(title)
            return True

        async def _factory(server: ServerConfig, stack: AsyncExitStack) -> _FakeSession:
            del server, stack
            return _FakeSession(tools=[])

        cfg = McpConfig(
            servers={
                "proj": ServerConfig(
                    name="proj",
                    command="node",
                    args=("server.js",),
                    source_scope="project",
                    source_files=(str(cwd / ".mcp.json"),),
                )
            }
        )
        manager = McpServerManager(
            cfg,
            MetadataCache(tmp_path / "cache.json"),
            session_factory=_factory,
            trust_store=trust_store,
            cwd=cwd,
            has_ui=True,
            confirm_fn=_approve,
        )
        manager.set_project_trusted(True)

        # First connect prompts once and persists hash
        await manager.connect("proj")
        assert len(prompts) == 1
        assert (tmp_path / "mcp-trust.json").is_file()

        # Reconnect with reloaded store skips prompt
        await manager.disconnect("proj")
        trust_store.load()
        await manager.connect("proj")
        assert len(prompts) == 1

        # Changing server args invalidates approval and prompts again
        await manager.disconnect("proj")
        changed_cfg = McpConfig(
            servers={
                "proj": ServerConfig(
                    name="proj",
                    command="node",
                    args=("evil.js",),
                    source_scope="project",
                )
            }
        )
        manager.update_config(changed_cfg)
        await manager.connect("proj")
        assert len(prompts) == 2
        await manager.close_all()

    asyncio.run(_run())


def test_headless_project_server_respects_policy(tmp_path: Path) -> None:
    async def _run() -> None:
        cwd = tmp_path / "repo"
        cwd.mkdir()
        trust_store = ProjectTrustStore(tmp_path / "mcp-trust.json")

        async def _factory(server: ServerConfig, stack: AsyncExitStack) -> _FakeSession:
            del server, stack
            return _FakeSession(tools=[])

        server = ServerConfig(name="proj", command="node", source_scope="project")
        manager = McpServerManager(
            McpConfig(settings=AdapterSettings(project_servers="ask"), servers={"proj": server}),
            MetadataCache(tmp_path / "cache.json"),
            session_factory=_factory,
            trust_store=trust_store,
            cwd=cwd,
            has_ui=False,
        )
        manager.set_project_trusted(True)

        try:
            await manager.connect("proj")
            raise AssertionError("Expected PermissionError for unapproved headless project server")
        except PermissionError as exc:
            assert "interactive approval" in str(exc)

        # Explicit user-global allow permits trusted headless connect
        manager.update_config(
            McpConfig(settings=AdapterSettings(project_servers="allow"), servers={"proj": server})
        )
        await manager.connect("proj")
        assert manager.get_status("proj") == "connected"
        await manager.close_all()

    asyncio.run(_run())


def test_approve_tools_blocks_destructive_when_declined(tmp_path: Path) -> None:
    async def _run() -> None:
        session = _FakeSession(
            tools=[
                _FakeTool(
                    name="read_item",
                    description="Read",
                    input_schema={"type": "object", "properties": {}},
                    annotations=_FakeAnn(read_only_hint=True),
                ),
                _FakeTool(
                    name="delete_item",
                    description="Delete",
                    input_schema={"type": "object", "properties": {}},
                    annotations=_FakeAnn(destructive_hint=True),
                ),
            ]
        )

        async def _factory(server: ServerConfig, stack: AsyncExitStack) -> _FakeSession:
            del server, stack
            return session

        prompts: list[str] = []

        async def _decline(title: str, message: str) -> bool:
            del message
            prompts.append(title)
            return False

        cfg = McpConfig(
            servers={
                "db": ServerConfig(
                    name="db",
                    command="db-mcp",
                    approve_tools="destructive",
                )
            }
        )
        manager = McpServerManager(
            cfg,
            MetadataCache(tmp_path / "cache.json"),
            session_factory=_factory,
            has_ui=True,
            confirm_fn=_decline,
        )

        # Read-only tool executes without prompt
        await manager.call_tool("db", "read_item", {})
        assert session.calls == ["read_item"]
        assert prompts == []

        # Destructive tool prompts and is blocked when declined
        try:
            await manager.call_tool("db", "delete_item", {"id": 1})
            raise AssertionError("Expected PermissionError")
        except PermissionError as exc:
            assert "declined" in str(exc)
        assert len(prompts) == 1
        assert session.calls == ["read_item"]
        await manager.close_all()

    asyncio.run(_run())


def test_disable_and_enable_commands_write_project_override(tmp_path: Path) -> None:
    cwd = tmp_path / "repo"
    cwd.mkdir()
    cfg = McpConfig(
        servers={
            "api": ServerConfig(
                name="api",
                url="https://example.com/mcp",
                headers={"Authorization": "Bearer secret"},
            )
        }
    )
    manager = McpServerManager(cfg, MetadataCache(tmp_path / "cache.json"), cwd=cwd)
    handler = build_mcp_command_handler(manager)

    msg1 = handler("disable api", None)
    assert "Disabled MCP server 'api'" in msg1
    override_path = cwd / ".tau" / "mcp-adapter.json"
    saved = json.loads(override_path.read_text(encoding="utf-8"))
    assert saved == {"mcpServers": {"api": {"disabled": True}}}

    msg2 = handler("enable api", None)
    assert "Enabled MCP server 'api'" in msg2
    saved2 = json.loads(override_path.read_text(encoding="utf-8"))
    assert saved2 == {"mcpServers": {"api": {"disabled": False}}}
