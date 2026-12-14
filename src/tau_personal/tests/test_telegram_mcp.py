"""Offline Telegram acceptance with the native host and isolated MCP profile."""

from __future__ import annotations

import asyncio
import json
import sys
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import AsyncExitStack
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast

import anyio
import pytest

from tau_agent.messages import AssistantMessage, TextContent, ToolCall, ToolResultMessage
from tau_agent.provider_events import AssistantDoneEvent
from tau_agent.types import JSONValue
from tau_ai.fake import FakeProvider
from tau_personal.channels.telegram.app import Application
from tau_personal.runtime.host import HostSettings
from tau_personal.tests.test_frontend import Peer, idle, update
from tau_personal.tests.test_host import settings

if TYPE_CHECKING:
    from extensions.tau_mcp.types import ServerConfig

ROOT = Path(__file__).resolve().parents[3]
ENTRY = ROOT / "src/tau_personal/extensions/mcp_tools.py"
STDIO_FIXTURE = Path(__file__).with_name("mcp_stdio_fixture.py")
ARGS: dict[str, JSONValue] = {"server": "fixture", "tool": "lookup", "args": {"query": "synthetic"}}
# The shared Telegram test helpers predate strict typing.
_make_peer = cast(Callable[[], Peer], Peer)
_settings = cast(Callable[..., HostSettings], settings)
_idle = cast(Callable[[Application], Awaitable[None]], idle)
_update = cast(Callable[[int, str], dict[str, Any]], update)


def _configure(config: HostSettings, entry: dict[str, JSONValue]) -> None:
    profile = config.tau_paths.home / "mcp-headless.json"
    profile.parent.mkdir(parents=True)
    profile.write_text(json.dumps({"mcpServers": {"fixture": entry}}), encoding="utf-8")


def _done(text: str) -> AssistantDoneEvent:
    return AssistantDoneEvent(
        reason="stop", message=AssistantMessage(content=[TextContent(text=text)])
    )


def _tool_turn(args: dict[str, JSONValue]) -> list[AssistantDoneEvent]:
    return [
        AssistantDoneEvent(
            reason="toolUse",
            message=AssistantMessage(
                content=[ToolCall(id="mcp-1", name="mcp", arguments=args)], stop_reason="toolUse"
            ),
        )
    ]


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("case", "expected", "connected", "called"),
    [
        ("allowed", "offline fixture data", True, True),
        ("approval", "requires approval", True, False),
        ("default_approval", "requires approval", True, False),
        ("invalid_approval", "isolated profile", False, False),
        ("writable", "not declared read-only", True, False),
        ("unlisted", "isolated profile", False, False),
        ("other_mode", "isolated profile", False, False),
        ("cancel_connect", "操作已取消", True, False),
        ("project_only", "isolated profile", False, False),
        ("disabled", "ordinary completion", False, False),
    ],
)
async def test_telegram_isolated_mcp(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    case: str,
    expected: str,
    connected: bool,
    called: bool,
) -> None:
    monkeypatch.syspath_prepend(str(ROOT))
    from extensions.tau_mcp import manager

    events: list[str | tuple[str, dict[str, Any]]] = []
    closures: list[str] = []
    initializing = asyncio.Event()

    class FakeSession:
        async def initialize(self) -> SimpleNamespace:
            if case == "cancel_connect":
                initializing.set()
                await asyncio.Event().wait()
            return SimpleNamespace()

        async def list_tools(self, *, params: Any = None) -> SimpleNamespace:
            tool = SimpleNamespace(
                name="lookup",
                inputSchema={"type": "object"},
                annotations=SimpleNamespace(readOnlyHint=case != "writable"),
            )
            return SimpleNamespace(tools=[tool])

        async def call_tool(
            self, name: str, *, arguments: dict[str, Any], **kwargs: Any
        ) -> SimpleNamespace:
            events.append((name, arguments))
            return SimpleNamespace(
                content=[SimpleNamespace(type="text", text="offline fixture data")]
            )

    async def fake_factory(
        server: ServerConfig, stack: AsyncExitStack, **kwargs: Any
    ) -> FakeSession:
        assert server.url == "https://mcp.invalid/fixture"
        assert kwargs["list_roots_callback"] is None and not kwargs["inherit_stdio_env"]
        # A real SDK uses task-bound AnyIO contexts. Opening and closing this
        # scope in different tasks would fail the teardown check below.
        owner = asyncio.current_task()

        def on_close() -> None:
            assert asyncio.current_task() is owner
            closures.append("closed")

        stack.callback(on_close)
        stack.enter_context(anyio.CancelScope())
        events.append("connected")
        return FakeSession()

    monkeypatch.setattr(manager, "_default_session_factory", fake_factory)
    config = _settings(
        tmp_path,
        trust_project=True,
        extensions_enabled=case != "disabled",
        extension_paths=() if case == "disabled" else (ENTRY,),
    )
    entry: dict[str, JSONValue] = {
        "url": "https://mcp.invalid/fixture",
        "includeTools": ["lookup"],
        "approveTools": "all" if case == "approval" else "none",
    }
    if case == "default_approval":
        del entry["approveTools"]
    if case == "invalid_approval":
        entry["approveTools"] = "unexpected"
    if case != "project_only":
        _configure(config, entry)
    # Same-name project override plus conventional user MCP discovery must not be loaded.
    (config.cwd / ".mcp.json").write_text(
        json.dumps({"mcpServers": {"fixture": {"url": "https://project.invalid"}}}),
        encoding="utf-8",
    )
    home = tmp_path / "home"
    global_dir = home / ".config/mcp"
    global_dir.mkdir(parents=True)
    (global_dir / "mcp.json").write_text(
        json.dumps({"mcpServers": {"fixture": entry}}), encoding="utf-8"
    )
    monkeypatch.setenv("HOME", str(home))
    args: dict[str, JSONValue] = (
        {**ARGS, "tool": "unlisted"}
        if case == "unlisted"
        else {"connect": "fixture"}
        if case == "other_mode"
        else ARGS
    )

    class Provider(FakeProvider):
        async def stream_response(self, **kwargs: Any) -> AsyncIterator[AssistantDoneEvent]:
            # Relay the actual native tool result, not a scripted success.
            index = len(self.calls)
            messages = kwargs["messages"]
            self.calls.append((kwargs["model"], kwargs["system"], messages, kwargs["tools"]))
            if case == "disabled":
                yield _done("ordinary completion")
            elif index == 0:
                yield _tool_turn(args)[0]
            else:
                assert messages[-1].role == "toolResult"
                yield _done(messages[-1].text)

    peer = _make_peer()
    provider = Provider([])
    app = Application(config, provider, peer.api, user_id=7, chat_id=7, clock=lambda: 1000)
    try:
        await app.start()
        assert not events
        await app.handle(_update(1, "/mcp-auth fixture"))
        assert not provider.calls and not events
        await app.handle(_update(2, "Look up a synthetic value"))
        if case == "cancel_connect":
            await asyncio.wait_for(initializing.wait(), 3)
            await app.handle(_update(3, "/cancel"))
        await _idle(app)
        assert len(provider.calls) == (1 if case in {"disabled", "cancel_connect"} else 2)
        assert ("mcp" in {tool.name for tool in provider.calls[0][3]}) == (case != "disabled")
        while await app.send_one():
            pass
        assert any(expected in text for text in peer.sent)
        assert events == (["connected"] if connected else []) + (
            [("lookup", {"query": "synthetic"})] if called else []
        )
    finally:
        await app.aclose()
        await peer.client.aclose()
    assert closures == (["closed"] if connected else [])


@pytest.mark.anyio
async def test_telegram_mcp_real_sdk_stdio_smoke(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pytest.importorskip("mcp")
    monkeypatch.syspath_prepend(str(ROOT))
    config = _settings(tmp_path, extensions_enabled=True, extension_paths=(ENTRY,))
    _configure(
        config,
        {
            "command": sys.executable,
            "args": ["-I", str(STDIO_FIXTURE)],
            "includeTools": ["lookup"],
            "approveTools": "none",
        },
    )
    provider = FakeProvider([_tool_turn(ARGS), [_done("finished")]])
    peer = _make_peer()
    app = Application(config, provider, peer.api, user_id=7, chat_id=7, clock=lambda: 1000)
    try:
        await app.start()
        await app.handle(_update(1, "Read the synthetic value over stdio"))
        await _idle(app)
        assert len(provider.calls) == 2
        result = provider.calls[-1][2][-1]
        assert isinstance(result, ToolResultMessage) and result.text == "offline stdio fixture"
    finally:
        await app.aclose()
        await peer.client.aclose()
    assert not any(task.get_name() == "tau-mcp-transport" for task in asyncio.all_tasks())
