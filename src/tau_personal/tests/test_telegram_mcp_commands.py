"""Offline owner commands through Telegram, the local queue and real native lifecycle."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import pytest

from tau_agent.provider_events import AssistantMessageEvent
from tau_ai.fake import FakeProvider
from tau_personal.channels.telegram.app import Application
from tau_personal.runtime import mcp_commands
from tau_personal.runtime.direct_queries import MCP_USAGE
from tau_personal.runtime.host import HostSettings, Profile
from tau_personal.tests.approval_p5_fixture import until
from tau_personal.tests.test_telegram_mcp import (
    ENTRY,
    ROOT,
    _done,
    _entry,
    _make_peer,
    _settings,
    _update,
    _write_profile,
)

if TYPE_CHECKING:
    from extensions.tau_mcp.types import ServerConfig

pytestmark = pytest.mark.anyio


@asynccontextmanager
async def _app(config: HostSettings, provider: FakeProvider) -> AsyncIterator[Application]:
    peer = _make_peer()
    app = Application(config, provider, peer.api, user_id=7, chat_id=7, clock=lambda: 1000)
    try:
        await app.start()
        yield app
    finally:
        await app.aclose()
        await peer.client.aclose()


def _result(app: Application, mid: int) -> str:
    assert app.store is not None
    return "".join(
        str(row[0])
        for row in app.store.db.execute(
            "SELECT text FROM outbox WHERE group_key=? ORDER BY part", (f"{mid}:final",)
        )
    )


async def _idle(app: Application) -> None:
    assert app.query_worker is not None
    await asyncio.wait_for(app.query_worker.queue.join(), 3)


async def _local(app: Application, mid: int, text: str) -> str:
    await app.handle(_update(mid, text))
    await _idle(app)
    return _result(app, mid)


async def _main(app: Application, mid: int, text: str) -> None:
    assert app.worker is not None
    await app.handle(_update(mid, text))
    await asyncio.wait_for(app.worker.queue.join(), 3)


async def test_mcp_commands_allow_only_status_and_reconnect(tmp_path: Path) -> None:
    provider = FakeProvider([])
    async with _app(_settings(tmp_path), provider) as app:
        assert app.store is not None and app.worker is not None
        for mid, text in enumerate(
            ("/mcp status", "/mcp@TEST_BOT reconnect", "/mcp reconnect notes"), 1
        ):
            assert "未启用隔离只读 MCP" in await _local(app, mid, text)
            row = app.store.db.execute("SELECT kind FROM requests WHERE id=?", (mid,)).fetchone()
            assert row == ("mcp",)
        for mid, text in enumerate(
            (
                "/mcp",
                "/mcp add foo",
                "/mcp auth notes",
                "/mcp setup",
                "/mcp enable notes",
                "/mcp disable notes",
                "/mcp status extra",
                "/mcp reconnect notes extra",
                "/mcp\nstatus",
                "/mcp reconnect\nnotes",
                "/mcp status\n",
            ),
            4,
        ):
            assert await _local(app, mid, text) == MCP_USAGE
        assert "不支持" in await _local(app, 30, "/mcp-auth notes")
        assert not await _local(app, 31, "/mcp@other_bot status")
        assert app.worker.host is None and not provider.calls


def _enable_profile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, profile: Profile = "personal"
) -> HostSettings:
    monkeypatch.syspath_prepend(str(ROOT))
    monkeypatch.setenv("HOME", str(tmp_path / "synthetic-home"))
    config = _settings(tmp_path, profile=profile, extensions_enabled=True, extension_paths=(ENTRY,))
    _write_profile(
        config,
        {
            "mcpServers": {
                "notes": _entry("notes", ["list_notes"]),
                "calendar": _entry("calendar", ["list_events"]),
            }
        },
    )
    return config


async def test_cold_status_validates_offline_and_does_not_open_history(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = _enable_profile(tmp_path, monkeypatch)
    from extensions.tau_mcp import manager

    async def forbid(*args: Any, **kwargs: Any) -> None:
        pytest.fail("Cold operations must not connect")

    monkeypatch.setattr(manager, "_default_session_factory", forbid)
    provider = FakeProvider([])
    async with _app(config, provider) as app:
        assert app.worker is not None and app.store is not None
        app.store.remember_session("existing-offline-session")
        status = await _local(app, 1, "/mcp status")
        assert "隔离只读 MCP 已启用" in status and "当前未打开会话" in status
        assert "calendar [disconnected]：list_events" in status
        assert "notes [disconnected]：list_notes" in status
        assert "https://" not in status
        assert "无活跃 MCP 连接" in await _local(app, 2, "/mcp reconnect")
        assert app.worker.host is None and not provider.calls
        assert app.store.current_session == "existing-offline-session"
        config_path = config.tau_paths.home / "mcp-headless.json"
        config_path.write_text("{", encoding="utf-8")
        assert "MCP 配置不可用" in await _local(app, 3, "/mcp status")
        monkeypatch.setattr(mcp_commands, "_mcp_available", lambda: False)
        assert "未启用隔离只读 MCP" in await _local(app, 4, "/mcp status")
        assert "未启用隔离只读 MCP" in await _local(app, 5, "/mcp reconnect")
        assert not provider.calls


@pytest.mark.parametrize("profile", ["personal", "coding"])
async def test_active_refresh_is_scoped_and_sanitizes_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    profile: Profile,
) -> None:
    config = _enable_profile(tmp_path, monkeypatch, profile)
    from extensions.tau_mcp import manager

    connections: list[str] = []
    refreshes: list[str] = []
    closed: list[str] = []

    class Feed:
        async def initialize(self) -> SimpleNamespace:
            return SimpleNamespace()

        async def list_tools(self, *, params: Any = None) -> SimpleNamespace:
            refreshes.append("calendar")
            return SimpleNamespace(
                tools=[
                    SimpleNamespace(
                        name="list_events",
                        inputSchema={"type": "object"},
                        annotations=SimpleNamespace(readOnlyHint=True),
                    )
                ]
            )

    async def factory(server: ServerConfig, stack: AsyncExitStack, **kwargs: Any) -> Feed:
        connections.append(server.name)
        if server.name == "notes":
            raise RuntimeError("https://token:SYNTHETIC_SECRET@mcp.invalid/environment")
        stack.callback(closed.append, server.name)
        return Feed()

    monkeypatch.setattr(manager, "_default_session_factory", factory)
    provider = FakeProvider([[_done("native reply")]])
    async with _app(config, provider) as app:
        await _main(app, 1, "Open the synthetic conversation")
        assert app.worker is not None and app.worker.host is not None
        host = app.worker.host
        before = tuple(host.session.messages)
        generation = host.mcp_binding
        assert generation is not None and generation.manager is not None
        status = await _local(app, 2, "/mcp status")
        assert "calendar [disconnected]" in status and not connections
        assert "未知 MCP 服务" in await _local(app, 3, "/mcp reconnect other")
        assert not connections
        assert "calendar：成功（目录工具 1 个）" in await _local(app, 4, "/mcp reconnect calendar")
        assert "calendar [connected]：list_events" in await _local(app, 5, "/mcp status")
        result = await _local(app, 6, "/mcp reconnect")
        assert "calendar：成功" in result and "notes：失败" in result
        status = await _local(app, 7, "/mcp status")
        assert "notes [error]" in status
        assert "SYNTHETIC_SECRET" not in result + status and "https://" not in result + status
        assert connections == ["calendar", "notes"] and refreshes == ["calendar", "calendar"]
        assert len(provider.calls) == 1 and tuple(host.session.messages) == before
        await _main(app, 8, "/new")
        assert generation.manager is None and closed == ["calendar"]
        assert host.mcp_binding is not generation
        assert "calendar [disconnected]" in await _local(app, 9, "/mcp status")
        (config.tau_paths.home / "mcp-headless.json").write_text("{", encoding="utf-8")
        assert "MCP 配置不可用" in await _local(app, 10, "/mcp reconnect")
        assert len(provider.calls) == 1 and connections == ["calendar", "notes"]


async def test_status_runs_while_model_busy_and_cancel_does_not_cancel_refresh(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = _enable_profile(tmp_path, monkeypatch)
    from extensions.tau_mcp import manager

    model_active, refreshing, release = asyncio.Event(), asyncio.Event(), asyncio.Event()

    class Blocking(FakeProvider):
        def stream_response(self, **kwargs: Any) -> AsyncIterator[AssistantMessageEvent]:
            source = super().stream_response(**kwargs)

            async def stream() -> AsyncIterator[AssistantMessageEvent]:
                model_active.set()
                await asyncio.Event().wait()
                async for item in source:
                    yield item

            return stream()

    class Feed:
        async def initialize(self) -> SimpleNamespace:
            return SimpleNamespace()

        async def list_tools(self, *, params: Any = None) -> SimpleNamespace:
            refreshing.set()
            await release.wait()
            return SimpleNamespace(tools=[])

    async def factory(server: ServerConfig, stack: AsyncExitStack, **kwargs: Any) -> Feed:
        return Feed()

    monkeypatch.setattr(manager, "_default_session_factory", factory)
    provider = Blocking([])
    async with _app(config, provider) as app:
        assert app.worker is not None and app.query_worker is not None
        await app.handle(_update(1, "synthetic model stays busy"))
        await asyncio.wait_for(model_active.wait(), 3)
        assert "calendar [disconnected]" in await _local(app, 2, "/mcp status")
        assert app.worker.active is not None and not app.worker.active.done()
        await app.handle(_update(3, "/mcp reconnect calendar"))
        await asyncio.wait_for(refreshing.wait(), 3)
        await _main(app, 4, "/cancel")
        assert app.query_worker.active is not None and not app.query_worker.active.done()
        release.set()
        await _idle(app)
        assert "calendar：成功" in _result(app, 3) and len(provider.calls) == 1


async def test_session_switch_revokes_old_generation_and_drains_refresh(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = _enable_profile(tmp_path, monkeypatch)
    from extensions.tau_mcp import manager

    refreshing, release = asyncio.Event(), asyncio.Event()
    connections: list[str] = []
    closed: list[str] = []

    class Feed:
        async def initialize(self) -> SimpleNamespace:
            return SimpleNamespace()

        async def list_tools(self, *, params: Any = None) -> SimpleNamespace:
            refreshing.set()
            await release.wait()
            return SimpleNamespace(tools=[])

    async def factory(server: ServerConfig, stack: AsyncExitStack, **kwargs: Any) -> Feed:
        connections.append(server.name)
        stack.callback(closed.append, server.name)
        return Feed()

    monkeypatch.setattr(manager, "_default_session_factory", factory)
    provider = FakeProvider([[_done("native reply")]])
    async with _app(config, provider) as app:
        await _main(app, 1, "Open the synthetic conversation")
        assert app.worker is not None and app.worker.host is not None
        old = app.worker.host.mcp_binding
        assert old is not None and old.manager is not None
        await app.handle(_update(2, "/mcp reconnect"))
        switch: asyncio.Task[None] | None = None
        try:
            await asyncio.wait_for(refreshing.wait(), 3)
            switch = asyncio.create_task(_main(app, 3, "/new"))
            await until(lambda: old.manager is None)
            assert not switch.done() and not closed
        finally:
            release.set()
            if switch is not None:
                await switch
        await _idle(app)
        assert "未继续重连" in _result(app, 2)
        assert connections == closed == ["calendar"]
        assert "calendar [disconnected]" in await _local(app, 4, "/mcp status")
        assert len(provider.calls) == 1


async def test_mcp_recovery_never_replays_unfinished_local_request(tmp_path: Path) -> None:
    config = _settings(tmp_path)
    provider = FakeProvider([])
    async with _app(config, provider) as app:
        assert app.store is not None
        assert app.store.claim(1, "mcp", "reconnect notes") == "new"
        app.store.started(1)
        assert app.store.claim(2, "mcp", "status") == "new"
    async with _app(config, provider) as restored:
        interrupted = await _local(restored, 1, "/mcp reconnect notes")
        pending = await _local(restored, 2, "/mcp status")
        assert all("未自动重连，未调用模型" in value for value in (interrupted, pending))
        assert restored.worker is not None and restored.worker.host is None and not provider.calls
