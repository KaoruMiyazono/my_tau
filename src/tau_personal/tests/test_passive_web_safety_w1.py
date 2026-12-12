"""Passive lifecycle/capability safety, without sockets or actual health data."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from tau_agent.messages import ToolCall
from tau_ai.fake import FakeProvider
from tau_personal.alwayson.ports import Ingress
from tau_personal.application.cli import process_lock
from tau_personal.runtime.passive_web import PassiveWeb, Source, WebRefused
from tau_personal.tests.approval_p5_fixture import done
from tau_personal.tests.test_passive_web_w1 import build, collect

pytestmark = pytest.mark.anyio


async def wait_done(runtime: PassiveWeb, ident: int) -> None:
    async with asyncio.timeout(3):
        while (event := runtime.store.get_event(ident)) is not None and event.status not in {
            "done",
            "failed",
            "cancelled",
        }:
            await asyncio.sleep(0.01)


async def test_model_tool_call_without_current_request_consent_never_reads_data(
    tmp_path: Path,
) -> None:
    provider = FakeProvider(
        [[done(ToolCall(id="read", name="x21_status", arguments={}))], [done(text="read refused")]]
    )
    runtime = build(tmp_path, provider)
    calls: list[int] = []

    async def forbidden() -> str:
        calls.append(1)
        return "MUST_NOT_READ"

    runtime.tools.status = forbidden
    await runtime.start()
    try:
        await collect(runtime, "request-001", "synthetic greeting")
        assert not calls and "MUST_NOT_READ" not in repr(provider.calls)
        assert "未确认" in repr(provider.calls[1][2])
    finally:
        await runtime.aclose()


async def test_disconnect_does_not_cancel_or_auto_regenerate_and_duplicate_fetch_is_explicit(
    tmp_path: Path,
) -> None:
    provider = FakeProvider([[done(text="saved result")]])
    runtime = build(tmp_path, provider)
    await runtime.start()
    try:
        view = runtime.chat(None, "request-001", "one user intent")
        first = await anext(view)
        await view.aclose()
        ident = runtime.store.db.execute(
            "SELECT event_id FROM ingress_receipts WHERE external_id='request-001'"
        ).fetchone()[0]
        await wait_done(runtime, ident)
        assert len(provider.calls) == 1
        events = await collect(runtime, "request-001", "one user intent", str(first["session_id"]))
        assert events[-1]["text"] == "saved result" and len(provider.calls) == 1
    finally:
        await runtime.aclose()


async def test_two_simultaneous_rooms_keep_distinct_native_histories_and_one_worker(
    tmp_path: Path,
) -> None:
    provider = FakeProvider([[done(text="first")], [done(text="second")]])
    runtime = build(tmp_path, provider)
    await runtime.start()
    try:
        left, right = await asyncio.gather(
            collect(runtime, "request-001", "LEFT_CONTEXT"),
            collect(runtime, "request-002", "RIGHT_CONTEXT"),
        )
        assert left[0]["session_id"] != right[0]["session_id"]
        assert {left[-1]["text"], right[-1]["text"]} == {"first", "second"}
        assert "LEFT_CONTEXT" not in repr(provider.calls[1][2])
        assert len(runtime.sessions()) == 2
    finally:
        await runtime.aclose()


async def test_active_native_cancel_settles_without_replaying_model(tmp_path: Path) -> None:
    provider = FakeProvider([[done(ToolCall(id="read", name="x21_status", arguments={}))]])
    runtime = build(tmp_path, provider)
    entered, release = asyncio.Event(), asyncio.Event()

    async def slow_read() -> str:
        entered.set()
        await release.wait()
        return "synthetic read only"

    runtime.tools.status = slow_read
    await runtime.start()
    task = asyncio.create_task(
        collect(runtime, "request-001", "synthetic query", allow_health=True)
    )
    try:
        async with asyncio.timeout(3):
            await entered.wait()
            runtime.cancel(runtime.sessions()[0]["session_id"])
            release.set()
            events = await task
        assert events[-1]["status"] == "failed"  # Existing event mapping; not a no-effect claim.
        assert "取消" in str(events[-1]["text"])
        assert runtime.service.worker is not None and runtime.service.worker.active is None
        assert len(provider.calls) == 1
    finally:
        release.set()
        await runtime.aclose()
        await asyncio.gather(task, return_exceptions=True)


async def test_consumed_source_failure_supervises_common_close_without_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[int] = []

    async def fail(self: Source, ingress: Ingress) -> None:
        calls.append(1)
        raise RuntimeError("SYNTHETIC_PRIVATE_DIAGNOSTIC")

    monkeypatch.setattr(Source, "run", fail)
    provider = FakeProvider([])
    runtime = build(tmp_path, provider)
    await runtime.start()
    async with asyncio.timeout(3):
        while not runtime.closed:
            await asyncio.sleep(0.01)
    assert runtime.failed and not runtime.tools.active and calls == [1] and not provider.calls
    assert runtime.supervisor is not None and runtime.supervisor.done()
    assert runtime.service.pollers and all(task.done() for task in runtime.service.pollers)
    with process_lock(tmp_path / "state"):
        pass
    with pytest.raises(WebRefused):
        await collect(runtime, "request-001", "late")
    await runtime.aclose()


async def test_cancel_queued_room_does_not_run_model(tmp_path: Path) -> None:
    provider = FakeProvider([])
    runtime = build(tmp_path, provider)
    await runtime.start()
    try:
        view = runtime.chat(None, "request-001", "cancel before dispatch")
        accepted = await anext(view)
        runtime.cancel(str(accepted["session_id"]))
        rest = [item async for item in view]
        assert rest[-1]["status"] == "cancelled"
        assert not provider.calls
    finally:
        await runtime.aclose()
