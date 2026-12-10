"""P0 public-API evidence only: no product approvals, channels or migration yet."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

import pytest

from tau_agent.messages import (
    AssistantMessage,
    TextContent,
    ToolCall,
    ToolResultMessage,
    message_text,
)
from tau_agent.provider_events import AssistantDoneEvent
from tau_agent.session import CustomEntry, MessageEntry
from tau_agent.types import JSONValue
from tau_ai.fake import FakeProvider
from tau_personal.channels.telegram.alwayson_store import SessionMode
from tau_personal.channels.telegram.store import ChannelStore
from tau_personal.runtime.host import CodingSessionHost, HostSettings
from tau_personal.runtime.worker import Worker
from tau_personal.tests.approvals_probe import (
    ACTION,
    MARKER,
    SIBLING,
    Mode,
    Probe,
    open_probe,
)

pytestmark = pytest.mark.anyio
STAMP = "2026-03-27T12:00:00.000000+00:00"


def done(*calls: ToolCall, text: str = "P0 final") -> AssistantDoneEvent:
    reason: Literal["stop", "toolUse"] = "toolUse" if calls else "stop"
    return AssistantDoneEvent(
        reason=reason,
        message=AssistantMessage(
            content=list(calls) if calls else [TextContent(text=text)], stop_reason=reason
        ),
    )


def call(name: str = ACTION, ident: str = "guarded-1") -> ToolCall:
    return ToolCall(
        id=ident, name=name, arguments={"value": "ORIGINAL", "nested": {"items": ["original"]}}
    )


async def until(predicate: Callable[[], bool]) -> None:
    async with asyncio.timeout(10):
        while not predicate():
            await asyncio.sleep(0.001)


@pytest.mark.parametrize("mode", ["cancel", "cancel_terminate"])
@pytest.mark.parametrize("replace_result", [False, True])
async def test_cancel_stops_followup_and_sibling_effects_with_final_id_and_arguments(
    tmp_path: Path, mode: Mode, replace_result: bool
) -> None:
    original = call()
    provider = FakeProvider([[done(original, call(SIBLING, "sibling-1"))], [done()]])
    probe = Probe(mode=mode, rewrite=True, replace_result=replace_result)
    host = await open_probe(tmp_path, provider, probe)
    try:
        result = await host.execute("prompt", "P0 synthetic park request")
        assert result.ok and result.text == MARKER  # test-only classification, NOT product park
        assert len(provider.calls) == 1 and not probe.effects and len(probe.pending) == 1
        assert not probe.owner_answer.is_set() and probe.settled.is_set()
        assert not host.session.is_running and not host.native_results[-1].ok
        assert probe.native_settled == 1
        frozen = probe.pending[0]
        assert frozen.native_id == host.session.session_id
        assert frozen.tool_name == ACTION and frozen.call_id == original.id
        assert frozen.arguments == {"value": "FINAL", "nested": {"items": ["final"]}}
        assert original.arguments == {"value": "ORIGINAL", "nested": {"items": ["original"]}}
        assert probe.hook_names == [ACTION] and probe.hook_has_id == [False]
        assert len(frozen.digest) == 64 and "FINAL" not in repr(frozen)
        # A caller mutating the returned nested tree cannot alter the frozen record.
        tree = frozen.arguments
        nested = tree["nested"]
        assert isinstance(nested, dict)
        nested["items"] = ["tampered-copy"]
        assert frozen.arguments["nested"] == {"items": ["final"]}
        entries = await host.session.session_entries()
        messages = [entry.message for entry in entries if isinstance(entry, MessageEntry)]
        requested = {
            tool.id
            for message in messages
            if isinstance(message, AssistantMessage)
            for tool in message.tool_calls
        }
        results = [message for message in messages if isinstance(message, ToolResultMessage)]
        assert requested == {"guarded-1", "sibling-1"}
        assert {message.tool_call_id for message in results} == requested
        assert len(results) == 2
        assert any(message.tool_call_id == "sibling-1" and message.is_error for message in results)
        assert not host.session.resource_diagnostics
    finally:
        await host.aclose()
    assert len(provider.calls) == 1 and not probe.effects


async def test_soft_hook_block_is_not_a_hard_park(tmp_path: Path) -> None:
    provider = FakeProvider([[done(call(), call(SIBLING, "sibling-1"))], [done()]])
    probe = Probe(mode="soft_block")
    host = await open_probe(tmp_path, provider, probe)
    try:
        result = await host.execute("prompt", "P0 soft-block counterexample")
        assert result.ok and result.text == "P0 final"
        assert len(provider.calls) == 2 and not probe.pending
        assert [effect[0] for effect in probe.effects] == [SIBLING]
        assert probe.hook_has_id == [False, False]
    finally:
        await host.aclose()


@pytest.mark.parametrize("mode,expected_calls", [("terminate_one", 2), ("terminate_all", 1)])
async def test_terminate_hint_does_not_prevent_sibling_effects(
    tmp_path: Path, mode: Mode, expected_calls: int
) -> None:
    provider = FakeProvider([[done(call(), call(SIBLING, "sibling-1"))], [done()]])
    probe = Probe(mode=mode)
    host = await open_probe(tmp_path, provider, probe)
    try:
        await host.execute("prompt", "P0 terminate counterexample")
        assert len(provider.calls) == expected_calls
        assert len(probe.pending) == 1 and [effect[0] for effect in probe.effects] == [SIBLING]
        assert not probe.owner_answer.is_set() and not host.session.is_running
    finally:
        await host.aclose()


async def test_freeze_failure_cancels_without_effect_or_private_error_egress(
    tmp_path: Path,
) -> None:
    secret = "P0_SYNTHETIC_PRIVATE_FREEZE_ERROR"
    provider = FakeProvider([[done(call(), call(SIBLING, "sibling-1"))], [done()]])
    probe = Probe(freeze_error=RuntimeError(secret))
    host = await open_probe(tmp_path, provider, probe)
    try:
        result = await host.execute("prompt", "P0 synthetic failure")
        assert probe.freeze_failed and not probe.pending and not probe.effects
        assert len(provider.calls) == 1 and not host.session.is_running and not result.ok
        assert secret not in result.text
        assert all(secret not in message_text(message) for message in host.session.messages)
    finally:
        await host.aclose()


async def test_disabled_probe_preserves_normal_tool_execution(tmp_path: Path) -> None:
    provider = FakeProvider([[done(call())], [done()]])
    probe = Probe(mode="off")
    host = await open_probe(tmp_path, provider, probe)
    try:
        result = await host.execute("prompt", "P0 explicit allow control")
        assert result.ok and len(provider.calls) == 2 and not probe.pending
        assert len(probe.effects) == 1 and probe.effects[0][1:] == ("guarded-1", call().arguments)
    finally:
        await host.aclose()


async def test_normal_host_has_no_implicit_probe_or_approval_capability(tmp_path: Path) -> None:
    cwd = tmp_path / "work"
    cwd.mkdir()
    provider = FakeProvider([])
    cfg = HostSettings(cwd, tmp_path / "state", "fake", 1_000_000)
    host = await CodingSessionHost.open(cfg, provider, fresh=True)
    try:
        assert not provider.calls and not host.session.messages
        assert not {ACTION, SIBLING} & {tool.name for tool in host.session.tools}
        assert not host.session.extension_names and not host.session.auto_compaction_enabled
        assert cfg.memory is None and not cfg.alwayson_enabled
    finally:
        await host.aclose()


async def test_restore_direct_saved_executor_and_durable_native_receipt_need_no_model(
    tmp_path: Path,
) -> None:
    provider = FakeProvider(
        [[done(call(), call(SIBLING, "sibling-1"))], [done(text="explicit reply")]]
    )
    first = Probe(rewrite=True)
    host = await open_probe(tmp_path, provider, first)
    await host.execute("prompt", "P0 synthetic park")
    frozen = first.pending[0]
    native_id = host.session.session_id
    assert native_id is not None
    previous_results = [
        message.model_dump()
        for message in host.session.messages
        if isinstance(message, ToolResultMessage)
    ]
    await host.aclose()
    assert first.append is not None
    with pytest.raises(RuntimeError):
        await first.append("approval_result", {"outcome_key": "stale-generation"})

    # Simulate a future owner's direct dispatch using a freshly prepared descriptor.
    # This does NOT implement authorization/hash validation/claim recovery (P4-P6).
    resumed = Probe(rewrite=True)
    restored = await open_probe(tmp_path, provider, resumed, native_id=native_id)
    try:
        assert not resumed.pending and not resumed.effects and len(provider.calls) == 1
        outcome = await resumed.effect(frozen.call_id, frozen.arguments)
        assert resumed.effects == [(ACTION, frozen.call_id, frozen.arguments)]
        assert len(provider.calls) == 1
        assert resumed.append is not None
        record: dict[str, JSONValue] = {
            "source": "approval",
            "outcome_key": "p0:" + frozen.digest,
            "tool_name": frozen.tool_name,
            "call_id": frozen.call_id,
            "result": outcome.text,
        }
        await resumed.append("approval_result", record)
        entries = await restored.session.session_entries()
        receipt = [entry for entry in entries if isinstance(entry, CustomEntry)]
        assert len(receipt) == 1 and receipt[0].namespace == "approval_result"
        assert receipt[0].data == record and len(provider.calls) == 1
        assert [
            message.model_dump()
            for message in restored.session.messages
            if isinstance(message, ToolResultMessage)
        ] == previous_results  # no forged replacement for the old pending ToolResult
        receipt_id = receipt[0].id
    finally:
        await restored.aclose()

    final_probe = Probe()
    final = await open_probe(tmp_path, provider, final_probe, native_id=native_id)
    try:
        receipts = [
            entry
            for entry in await final.session.session_entries()
            if isinstance(entry, CustomEntry) and entry.namespace == "approval_result"
        ]
        assert len(receipts) == 1 and receipts[0].id == receipt_id and receipts[0].data == record
        assert not final_probe.effects and not final_probe.pending and len(provider.calls) == 1
        # CustomEntry is durable extension data, not an automatically sent LLM message.
        assert all(outcome.text not in message_text(message) for message in final.session.messages)
        assert (await final.execute("prompt", "P0 owner explicitly asks for another turn")).ok
        assert len(provider.calls) == 2 and not final_probe.effects
    finally:
        await final.aclose()


async def test_trigger_turn_false_queue_is_not_a_durable_native_receipt(tmp_path: Path) -> None:
    probe, provider = Probe(), FakeProvider([])
    host = await open_probe(tmp_path, provider, probe)
    try:
        before = await host.session.session_entries()
        host.session.extension_runtime.send_custom_message(
            "P0 transient queued result", custom_type="approval_result", trigger_turn=False
        )
        assert await host.session.session_entries() == before
        assert not host.session.messages and not provider.calls
        native_id = host.session.session_id
        assert native_id is not None
    finally:
        await host.aclose()
    restored = await open_probe(tmp_path, provider, Probe(), native_id=native_id)
    try:
        assert not provider.calls and not restored.session.messages
        assert not any(
            isinstance(entry, CustomEntry) and entry.namespace == "approval_result"
            for entry in await restored.session.session_entries()
        )
    finally:
        await restored.aclose()


async def test_real_worker_releases_native_owner_before_any_human_answer(tmp_path: Path) -> None:
    state = ChannelStore(tmp_path / "platform.sqlite3", binding=(1, 7, 7, str(tmp_path)))
    probe, other = Probe(), Probe()
    primary = FakeProvider([[done(call(), call(SIBLING, "sibling-1"))]])
    patrol = FakeProvider([[done(text="SILENT")]])

    async def factory(mode: SessionMode, native_id: str | None) -> CodingSessionHost:
        return await open_probe(
            tmp_path,
            primary if mode == "main" else patrol,
            probe if mode == "main" else other,
            native_id=native_id,
        )

    first = state.insert_event("telegram", "p0:1", "main", "prompt", {"text": "P0 park"}, STAMP)
    second = state.insert_event(
        "timer",
        "p0:2",
        "isolated",
        "timer",
        {
            "timer_id": 1,
            "note": "P0 other session",
            "repeat": "",
            "set_at": STAMP,
            "due_at": STAMP,
            "zone": "UTC",
            "interval_minutes": None,
        },
        STAMP,
    )
    assert first is not None and second is not None
    worker = Worker(
        state,
        None,
        event_factory=factory,
        now_fn=lambda: datetime(2026, 3, 27, 12, tzinfo=UTC),
        batch_wait=0,
    )
    worker.start()
    try:

        def completed() -> bool:
            if worker.runner is not None and worker.runner.done():
                worker.runner.result()
                raise AssertionError("P0 synthetic Worker stopped")
            event = state.get_event(second)
            assert event is None or event.status not in {"failed", "cancelled"}
            return event is not None and event.status == "done"

        await until(completed)
        assert len(primary.calls) == len(patrol.calls) == 1
        assert len(probe.pending) == 1 and not probe.effects and not probe.owner_answer.is_set()
        assert probe.settled.is_set() and other.settled.is_set()
        assert probe.native_settled == other.native_settled == 1
        assert worker.host is not None and worker.patrol_host is not None and not worker.failed
        assert worker.host.session.session_id != worker.patrol_host.session.session_id
        assert not worker.host.session.is_running and not worker.patrol_host.session.is_running
        # Current Worker still uses ordinary done; durable parked is deliberately NOT P0.
        assert [row[0] for row in state.db.execute("SELECT status FROM runs ORDER BY id")] == [
            "done",
            "done",
        ]
    finally:
        await worker.aclose()
        state.aclose()
    assert len(primary.calls) == len(patrol.calls) == 1 and not probe.effects
