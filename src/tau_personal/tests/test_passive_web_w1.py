"""Passive SDK acceptance: actual Native, no listener, tools or real model."""

from __future__ import annotations

from pathlib import Path

import pytest

from tau_agent.messages import AssistantMessage, TextContent, ToolCall
from tau_agent.provider_events import TextDeltaEvent, ThinkingDeltaEvent
from tau_ai.fake import FakeProvider
from tau_personal.alwayson.models import ServiceScope
from tau_personal.alwayson.store import PlatformStore
from tau_personal.runtime.diagnostics import SafeFailure
from tau_personal.runtime.host import HostSettings
from tau_personal.runtime.passive_web import INSTANCE, PassiveWeb, Sender, WebRefused
from tau_personal.tests.approval_p5_fixture import done

pytestmark = pytest.mark.anyio


def build(root: Path, provider: FakeProvider) -> PassiveWeb:
    work = root / "workspace"
    work.mkdir(exist_ok=True)

    return PassiveWeb(
        HostSettings(work, root / "state", "fake", 100000, passive_web=True),
        provider,
        "synthetic-web-owner",
    )


async def collect(
    runtime: PassiveWeb, key: str, text: str, room: str | None = None
) -> list[dict[str, object]]:
    return [event async for event in runtime.chat(room, key, text)]


async def test_passive_real_native_text_stream_never_thinking_or_coding_tools(
    tmp_path: Path,
) -> None:
    partial = AssistantMessage(content=[TextContent(text="hello")])
    provider = FakeProvider(
        [
            [
                ThinkingDeltaEvent(
                    content_index=0, delta="SYNTHETIC_PRIVATE_THINKING", partial=partial
                ),
                TextDeltaEvent(content_index=1, delta="hello", partial=partial),
                done(text="hello"),
            ]
        ]
    )
    runtime = build(tmp_path, provider)
    await runtime.start()
    try:
        events = await collect(runtime, "request-001", "hello")
        assert events[-1]["text"] == "hello"
        assert any(e.get("type") == "token" and e.get("text") == "hello" for e in events)
        assert "SYNTHETIC_PRIVATE_THINKING" not in repr(events)
        assert not provider.calls[0][3]
        assert runtime.service.timer_loop is None
        assert runtime.service.alwayson is None
        assert runtime.service.approvals is None
        assert runtime.store.db.execute("SELECT COUNT(*) FROM timers").fetchone() == (0,)
    finally:
        await runtime.aclose()


async def test_unregistered_tool_call_cannot_execute(
    tmp_path: Path,
) -> None:
    provider = FakeProvider(
        [
            [done(ToolCall(id="read", name="unregistered_tool", arguments={}))],
            [done(text="synthetic result")],
        ]
    )
    runtime = build(tmp_path, provider)
    await runtime.start()
    try:
        events = await collect(runtime, "request-001", "synthetic status")
        assert "unregistered_tool" in repr(provider.calls[1][2])
        assert not provider.calls[0][3] and not provider.calls[1][3]
        assert events[-1]["text"] == "synthetic result" and len(provider.calls) == 2
        assert runtime.service.worker is not None and runtime.service.worker.host is not None
        assert not runtime.service.worker.host.settings.alwayson_enabled
    finally:
        await runtime.aclose()


async def test_duplicate_durable_key_returns_saved_result_without_model_regeneration(
    tmp_path: Path,
) -> None:
    provider = FakeProvider([[done(text="one result")]])
    runtime = build(tmp_path, provider)
    await runtime.start()
    try:
        first = await collect(runtime, "request-001", "one request")
        again = await collect(runtime, "request-001", "one request")
        assert first[-1]["text"] == again[-1]["text"] == "one result"
        assert again[0]["duplicate"] is True and len(provider.calls) == 1
        with pytest.raises(WebRefused):
            await collect(runtime, "request-001", "changed request")
        assert len(runtime.sessions()) == 1
    finally:
        await runtime.aclose()


async def test_room_restores_exact_native_after_restart_without_history_replay(
    tmp_path: Path,
) -> None:
    first = build(tmp_path, FakeProvider([[done(text="first reply")]]))
    await first.start()
    initial = await collect(first, "request-001", "FIRST_SYNTHETIC_CONTEXT")
    room = str(initial[0]["session_id"])
    native = first.store.native_route(first.route(room), "main")
    await first.aclose()
    provider = FakeProvider([[done(text="second reply")]])
    second = build(tmp_path, provider)
    await second.start()
    try:
        events = await collect(second, "request-002", "second question", room)
        assert events[-1]["text"] == "second reply" and len(provider.calls) == 1
        assert second.store.native_route(second.route(room), "main") == native
        assert "FIRST_SYNTHETIC_CONTEXT" in repr(provider.calls[0][2])
        assert second.service.worker is not None and second.service.worker.passive
    finally:
        await second.aclose()


async def test_unknown_room_cannot_select_an_arbitrary_native_id(tmp_path: Path) -> None:
    provider = FakeProvider([])
    runtime = build(tmp_path, provider)
    await runtime.start()
    try:
        for room in ("../../private", "w_" + "a" * 32, "native-session-id"):
            with pytest.raises(WebRefused):
                await collect(runtime, "request-001", "hello", room)
        assert not provider.calls
    finally:
        await runtime.aclose()


async def test_passive_web_refuses_mismatched_binding_without_consuming_its_events(
    tmp_path: Path,
) -> None:
    provider = FakeProvider([])
    runtime = build(tmp_path, provider)
    cfg = runtime.settings

    def open_store() -> PlatformStore:
        return PlatformStore(
            cfg.data_dir / "telegram.sqlite3",
            binding=(0, 0, 0, str(cfg.cwd)),
            scope=ServiceScope(runtime.owner, cfg.cwd),
            encode_delivery=Sender.encode_delivery,
        )

    cfg.data_dir.mkdir()
    store = open_store()
    try:
        store.register_instance(
            INSTANCE, "web", "different-web-binding", encode_delivery=Sender.encode_delivery
        )
        room = "w_" + "1" * 32
        route = store.conversation(INSTANCE, room, room)
        event_id = store.insert_event(
            "web",
            "old-request",
            "main",
            "prompt",
            {"text": "synthetic old room"},
            "2026-03-27T00:00:00.000000+00:00",
            route=route,
        )
        assert event_id is not None
    finally:
        store.aclose()
    with pytest.raises(SafeFailure):
        await runtime.start()
    assert runtime.closed and not provider.calls
    store = open_store()
    try:
        event = store.get_event(event_id)
        assert event is not None and event.status == "pending"
    finally:
        store.aclose()


async def test_close_rejects_late_requests(tmp_path: Path) -> None:
    runtime = build(tmp_path, FakeProvider([]))
    await runtime.start()
    await runtime.aclose()
    with pytest.raises(WebRefused):
        await collect(runtime, "request-001", "late")
