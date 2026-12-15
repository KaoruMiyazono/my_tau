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
from tau_personal.runtime.host import CodingSessionHost, HostSettings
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


def _write_profile(config: HostSettings, data: dict[str, JSONValue]) -> Path:
    profile = config.tau_paths.home / "mcp-headless.json"
    profile.parent.mkdir(parents=True)
    profile.write_text(json.dumps(data), encoding="utf-8")
    return profile


def _configure(config: HostSettings, entry: dict[str, JSONValue]) -> None:
    _write_profile(config, {"mcpServers": {"fixture": entry}})


def _entry(name: str, tools: list[JSONValue]) -> dict[str, JSONValue]:
    return {
        "url": f"https://mcp.invalid/{name}",
        "lifecycle": "lazy",
        "includeTools": tools,
        "approveTools": "none",
    }


def _done(text: str) -> AssistantDoneEvent:
    return AssistantDoneEvent(
        reason="stop", message=AssistantMessage(content=[TextContent(text=text)])
    )


def _tool_turn(args: dict[str, JSONValue], ident: str = "mcp-1") -> list[AssistantDoneEvent]:
    return [
        AssistantDoneEvent(
            reason="toolUse",
            message=AssistantMessage(
                content=[ToolCall(id=ident, name="mcp", arguments=args)], stop_reason="toolUse"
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


@pytest.mark.anyio
@pytest.mark.parametrize("gate", ["writable", "destructive", "approval", "unannotated"])
async def test_karo_multi_server_allowlists_and_per_tool_gate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, gate: str
) -> None:
    monkeypatch.syspath_prepend(str(ROOT))
    monkeypatch.setenv("HOME", str(tmp_path / "synthetic-home"))
    from extensions.tau_mcp import manager

    config = _settings(
        tmp_path, profile="personal", extensions_enabled=True, extension_paths=(ENTRY,)
    )
    calendar = _entry("calendar", ["list_events", "get_event", "guarded"])
    if gate == "approval":
        calendar["approveTools"] = ["guarded"]
    # Deliberately reverse server order and use a nonalphabetic tool order.
    _write_profile(
        config,
        {
            "mcpServers": {
                "notes": _entry("notes", ["list_notes", "get_note"]),
                "calendar": calendar,
            }
        },
    )
    opened_servers: list[str] = []
    closed_servers: list[str] = []
    calls: list[tuple[str, str, dict[str, Any]]] = []

    class Feed:
        def __init__(self, name: str) -> None:
            self.name = name

        async def initialize(self) -> SimpleNamespace:
            return SimpleNamespace()

        async def list_tools(self, *, params: Any = None) -> SimpleNamespace:
            names = (
                ["list_events", "get_event", "guarded", "hidden"]
                if self.name == "calendar"
                else ["list_notes", "get_note", "get_event"]
            )
            return SimpleNamespace(
                tools=[
                    SimpleNamespace(
                        name=name,
                        inputSchema={"type": "object"},
                        annotations=None
                        if name == "guarded" and gate == "unannotated"
                        else SimpleNamespace(
                            readOnlyHint=not (name == "guarded" and gate == "writable"),
                            destructiveHint=name == "guarded" and gate == "destructive",
                        ),
                    )
                    for name in names
                ]
            )

        async def call_tool(
            self, name: str, *, arguments: dict[str, Any], **kwargs: Any
        ) -> SimpleNamespace:
            calls.append((self.name, name, arguments))
            return SimpleNamespace(
                content=[SimpleNamespace(type="text", text=f"ran:{self.name}/{name}")]
            )

    async def factory(server: ServerConfig, stack: AsyncExitStack, **kwargs: Any) -> Feed:
        assert server.url == f"https://mcp.invalid/{server.name}"
        assert kwargs["list_roots_callback"] is None and not kwargs["inherit_stdio_env"]
        opened_servers.append(server.name)
        stack.callback(closed_servers.append, server.name)
        return Feed(server.name)

    monkeypatch.setattr(manager, "_default_session_factory", factory)
    unavailable = "MCP call denied by the isolated profile."
    invocation: list[tuple[dict[str, JSONValue], str]] = [
        (
            {},
            "Configured read-only MCP tools:\ncalendar/list_events\ncalendar/get_event\n"
            "calendar/guarded\nnotes/list_notes\nnotes/get_note",
        ),
        ({"server": "notes", "tool": "get_event"}, unavailable),
        ({"server": "calendar", "tool": "hidden"}, unavailable),
        ({"server": "other", "tool": "get_event"}, unavailable),
        ({"server": "notes", "tool": "GET_NOTE"}, unavailable),
        ({"server": "calendar", "tool": "get_event", "args": []}, unavailable),
        ({"server": "calendar", "tool": "get_event", "connect": "calendar"}, unavailable),
        ({"server": "calendar"}, unavailable),
        ({"tool": "get_event"}, unavailable),
        (
            {"server": "calendar", "tool": "guarded"},
            "MCP call denied: tool requires approval or is not declared read-only.",
        ),
        ({"server": "calendar", "tool": "list_events"}, "ran:calendar/list_events"),
        (
            {"server": "notes", "tool": "get_note", "args": {"id": "synthetic"}},
            "ran:notes/get_note",
        ),
        ({"server": "calendar", "tool": "get_event"}, "ran:calendar/get_event"),
        ({"server": "notes", "tool": "list_notes"}, "ran:notes/list_notes"),
    ]

    class RelayProvider(FakeProvider):
        async def stream_response(self, **kwargs: Any) -> AsyncIterator[AssistantDoneEvent]:
            index, phase = divmod(len(self.calls), 2)
            messages = kwargs["messages"]
            self.calls.append((kwargs["model"], kwargs["system"], messages, kwargs["tools"]))
            if phase == 0:
                yield _tool_turn(invocation[index][0], f"mcp-{index}")[0]
            else:
                result = messages[-1]
                assert isinstance(result, ToolResultMessage)
                yield _done(result.text)

    provider = RelayProvider([])
    peer = _make_peer()
    app = Application(config, provider, peer.api, user_id=7, chat_id=7, clock=lambda: 1000)
    try:
        await app.start()
        assert not opened_servers
        for mid, (_, expected) in enumerate(invocation, 1):
            await app.handle(_update(mid, f"Synthetic query {mid}"))
            await _idle(app)
            assert len(provider.calls) == 2 * mid
            result = provider.calls[-1][2][-1]
            assert isinstance(result, ToolResultMessage) and result.text == expected
            assert {tool.name for tool in provider.calls[-1][3]} == {"mcp"}
            if mid < 10:
                assert not opened_servers  # enumeration and rejected selectors never connect
            while await app.send_one():
                pass
            if expected.startswith("ran:"):
                assert any(expected in text for text in peer.sent)
        assert "Karo" in provider.calls[0][1]
        assert opened_servers == ["calendar", "notes"]
        assert calls == [
            ("calendar", "list_events", {}),
            ("notes", "get_note", {"id": "synthetic"}),
            ("calendar", "get_event", {}),
            ("notes", "list_notes", {}),
        ]
    finally:
        await app.aclose()
        await peer.client.aclose()
    assert sorted(closed_servers) == ["calendar", "notes"]


@pytest.mark.anyio
@pytest.mark.parametrize(
    "override",
    [
        {"includeTools": ["read", "*"]},
        {"includeTools": ["read", "?"]},
        {"includeTools": ["read", "read"]},
        {"includeTools": []},
        {"includeTools": ["read", ""]},
        {"includeTools": ["read", 1]},
        {"includeTools": ["read", "中文"]},
        {"includeTools": ["read", " extra"]},
        {"excludeTools": ["other"]},
        {"excludeTools": [""]},
        {"disabled": True},
        {"lifecycle": "eager"},
        {"lifecycle": "typo"},
        {"directTools": ["read"]},
        {"oauth": True},
        {"approveTools": "typo"},
        {"transport": "unknown"},
        {"includeTools": [f"tool_{i}" for i in range(17)]},
    ],
)
async def test_invalid_server_rejects_entire_profile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, override: dict[str, JSONValue]
) -> None:
    await _assert_catalog(
        tmp_path,
        monkeypatch,
        {
            "mcpServers": {
                "good": _entry("good", ["lookup"]),
                "bad": {**_entry("bad", ["read"]), **override},
            }
        },
        "MCP profile unavailable.",
    )


@pytest.mark.anyio
@pytest.mark.parametrize(
    "case", ["server_count", "total_tools", "global_direct", "symlink", "valid_limit"]
)
async def test_isolated_profile_bounds_and_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    sizes = (
        [1] * 9
        if case == "server_count"
        else [13] * 5
        if case == "total_tools"
        else [16, 16, 16, 12, 1, 1, 1, 1]
    )
    servers: dict[str, JSONValue] = {
        f"server_{i}": _entry(f"server_{i}", [f"tool_{j}" for j in range(size)])
        for i, size in enumerate(sizes)
    }
    data: dict[str, JSONValue] = {"mcpServers": servers}
    if case == "global_direct":
        data["settings"] = {"directTools": True}
    expected = (
        "Configured read-only MCP tools:\n"
        + "\n".join(f"server_{i}/tool_{j}" for i, size in enumerate(sizes) for j in range(size))
        if case == "valid_limit"
        else "MCP profile unavailable."
    )
    await _assert_catalog(tmp_path, monkeypatch, data, expected, symlink=case == "symlink")


async def _assert_catalog(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    data: dict[str, JSONValue],
    expected: str,
    *,
    symlink: bool = False,
) -> None:
    monkeypatch.syspath_prepend(str(ROOT))
    monkeypatch.setenv("HOME", str(tmp_path / "synthetic-home"))
    from extensions.tau_mcp import manager

    async def forbid(*args: Any, **kwargs: Any) -> None:
        pytest.fail("Profile enumeration must not connect to any MCP server")

    monkeypatch.setattr(manager, "_default_session_factory", forbid)
    config = _settings(
        tmp_path, profile="personal", extensions_enabled=True, extension_paths=(ENTRY,)
    )
    profile = _write_profile(config, data)
    if symlink:
        target = profile.rename(tmp_path / "synthetic-mcp.json")
        profile.symlink_to(target)
    provider = FakeProvider([_tool_turn({}), [_done("finished")]])
    host = await CodingSessionHost.open(config, provider)
    try:
        assert (await host.execute("prompt", "Show configured tool names")).ok
        result = provider.calls[-1][2][-1]
        assert isinstance(result, ToolResultMessage) and result.text == expected
    finally:
        await host.aclose()
