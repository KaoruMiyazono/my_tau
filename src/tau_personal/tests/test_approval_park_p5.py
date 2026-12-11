"""Real Native hard Park, immutable post-hook args, ready barrier and Worker release."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from tau_agent.messages import ToolResultMessage
from tau_agent.session import MessageEntry
from tau_agent.tools import AgentToolResult
from tau_ai.fake import FakeProvider
from tau_coding.extensions.api import (
    ExtensionContext,
    ToolCallHookEvent,
    ToolCallHookResult,
    ToolResultHookResult,
)
from tau_personal.alwayson import parking
from tau_personal.alwayson.approval_freeze import verify_frozen
from tau_personal.alwayson.approval_models import FrozenCall, PolicyMode
from tau_personal.alwayson.models import Route, SessionMode
from tau_personal.alwayson.parking import ParkedOutcome
from tau_personal.runtime.approvals_runtime import Turn
from tau_personal.runtime.host import CodingSessionHost
from tau_personal.tests.approval_p5_fixture import (
    ACTION,
    SIBLING,
    STAMP,
    call,
    done,
    encode,
    rig,
)
from tau_personal.tests.service_p3_fixture import texts

pytestmark = pytest.mark.anyio


async def test_native_hard_park_stops_siblings_followup_and_releases_other_conversation(
    tmp_path: Path,
) -> None:
    provider = FakeProvider([[done(call(), call(SIBLING, "sibling"))], [done(text="other route")]])
    app = rig(tmp_path, provider)
    app.worker.start()
    try:
        assert app.store.admit_event(1, "prompt", "synthetic park", STAMP)
        app.worker.wake()
        await app.wait_run()
        row = app.runtime.repo.get(1)
        assert row.status == "parked" and row.ready and row.version == 3
        assert len(provider.calls) == 1 and not app.effects and not app.worker.failed
        assert app.worker.active is None and not app.hosts[0].session.is_running
        event = app.store.get_event(1)
        assert event is not None and event.status == "done" and event.payload == {}
        assert (
            app.store.db.execute(
                "SELECT group_key FROM outbox WHERE group_key GLOB 'run:1:*final*'"
            ).fetchall()
            == []
        )
        entries = await app.hosts[0].session.session_entries()
        results = [
            entry.message
            for entry in entries
            if isinstance(entry, MessageEntry) and isinstance(entry.message, ToolResultMessage)
        ]
        assert {result.tool_call_id for result in results} == {"synthetic-call", "sibling"}
        assert app.store.admit_event(2, "prompt", "blocked original conversation", STAMP)
        app.store.register_instance("web:local", "web", "synthetic", encode_delivery=encode)
        route = app.store.conversation("web:local", "peer", "target")
        assert app.store.admit_routed_event(route, "1", "other private input", STAMP)
        app.worker.wake()
        await app.wait_run(2)
        assert len(provider.calls) == 2 and "other private input" in texts(provider.calls[-1][2])
        pending = app.store.get_event(2)
        assert pending is not None and pending.status == "pending"
        assert not app.effects and app.runtime.repo.get(1).status == "parked"
    finally:
        await app.close()


async def test_card_cannot_be_claimed_until_native_settled_and_parameters_freeze_after_hooks(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    provider = FakeProvider([[done(call(), call(SIBLING, "sibling"))]])
    app = rig(tmp_path, provider)
    gate, release = asyncio.Event(), asyncio.Event()
    original = app.runtime.settle

    async def settle(turn: Turn) -> ParkedOutcome | None:
        gate.set()
        await release.wait()
        return await original(turn)

    monkeypatch.setattr(app.runtime, "settle", settle)
    original_factory = app.worker.routed_factory
    assert original_factory is not None

    async def factory(route: Route, mode: SessionMode, native: str | None) -> CodingSessionHost:
        host = await original_factory(route, mode, native)
        assert host.session.session_id is not None
        api = app.runtime.api_for(host.session.session_id)

        def rewrite(event: object, context: ExtensionContext) -> ToolCallHookResult | None:
            del context
            if isinstance(event, ToolCallHookEvent) and event.tool_name == ACTION:
                return ToolCallHookResult(
                    arguments={"value": "FINAL", "nested": {"items": ["FINAL"]}}
                )
            return None

        api.on("tool_call", rewrite)
        api.on(
            "tool_result",
            lambda event, context: ToolResultHookResult(content="rewritten pending text"),
        )
        return host

    app.worker.routed_factory = factory
    app.worker.start()
    try:
        app.store.admit_event(1, "prompt", "synthetic post hook request", STAMP)
        app.worker.wake()
        await asyncio.wait_for(gate.wait(), 3)
        assert not app.runtime.repo.get(1).ready
        while (delivery := app.store.take(0)) is not None:
            assert not delivery.group.startswith("approval:")
            app.store.sent(delivery)
        raw = app.store.db.execute(
            "SELECT pending_call,pending_hash FROM runs WHERE id=1"
        ).fetchone()
        frozen = verify_frozen(FrozenCall(raw[0], raw[1]))
        assert frozen["tool_call_id"] == "synthetic-call"
        assert frozen["args"] == {"value": "FINAL", "nested": {"items": ["FINAL"]}}
        assert len(provider.calls) == 1 and not app.effects
        release.set()
        await app.wait_run()
        card = app.store.take(0)
        assert card is not None and card.group == "approval:1:request"
        assert "ORIGINAL" not in card.text and "FINAL" not in card.text
        assert "r1" in card.text and app.runtime.repo.get(1).ready
    finally:
        release.set()
        await app.close()


@pytest.mark.parametrize("stage", ["reserved", "inputs", "card", "progress"])
async def test_park_transaction_failure_never_executes_or_leaves_half_approval(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stage: str
) -> None:
    app = rig(tmp_path, FakeProvider([[done(call(), call(SIBLING, "sibling"))], [done()]]))

    def fail(where: str) -> None:
        if where == stage:
            raise RuntimeError("SYNTHETIC_PRIVATE_FAILURE")

    monkeypatch.setattr(parking, "checkpoint", fail)
    app.worker.start()
    try:
        app.store.admit_event(1, "prompt", "synthetic fault", STAMP)
        app.worker.wake()
        await app.wait_run()
        assert not app.effects and len(app.provider.calls) == 1
        assert app.store.db.execute("SELECT COUNT(*) FROM approval_requests").fetchone() == (0,)
        assert app.store.db.execute("SELECT pending_call,pending_hash FROM runs").fetchone() == (
            "",
            "",
        )
        assert app.store.db.execute(
            "SELECT COUNT(*) FROM outbox WHERE group_key GLOB 'approval:*'"
        ).fetchone() == (0,)
        assert "SYNTHETIC_PRIVATE" not in "".join(
            row[0] for row in app.store.db.execute("SELECT text FROM outbox")
        )
    finally:
        await app.close()


@pytest.mark.parametrize("mode", ["allow", "deny"])
async def test_allow_and_deny_are_exact_while_only_supported_tools_are_exposed(
    tmp_path: Path, mode: PolicyMode
) -> None:
    app = rig(tmp_path, FakeProvider([[done(call())], [done()]]), mode=mode)
    app.worker.start()
    try:
        app.store.admit_event(1, "prompt", "synthetic policy", STAMP)
        app.worker.wake()
        await app.wait_run()
        assert app.effects == ([(ACTION, "synthetic-call")] if mode == "allow" else [])
        assert app.store.db.execute("SELECT COUNT(*) FROM approval_requests").fetchone() == (0,)
        tools = {tool.name for tool in app.provider.calls[0][3]}
        assert {ACTION, SIBLING} <= tools and not {"bash", "write", "edit", "read"} & tools
        native = await app.hosts[0].session.session_entries()
        assert "SYNTHETIC_RAW_RESULT" not in repr(native)
    finally:
        await app.close()


async def test_saved_executor_cannot_execute_outside_native_task_or_after_park(
    tmp_path: Path,
) -> None:
    app = rig(tmp_path, FakeProvider([[done(call())]]))
    app.worker.start()
    try:
        app.store.admit_event(1, "prompt", "synthetic request", STAMP)
        app.worker.wake()
        await app.wait_run()
        tool = next(tool for tool in app.hosts[0].session.tools if tool.name == ACTION)
        result = await tool.execute("old-call", {"value": "cannot run"})
        assert isinstance(result, AgentToolResult) and not app.effects
        assert app.runtime.repo.get(1).status == "parked" and len(app.provider.calls) == 1
    finally:
        await app.close()
