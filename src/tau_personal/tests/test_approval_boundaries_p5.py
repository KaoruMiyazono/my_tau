"""Copied capability, independent notification capacity and final delivery boundaries."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from contextvars import Context, copy_context
from dataclasses import replace
from pathlib import Path

import pytest

from tau_agent.tools import AgentToolResult
from tau_agent.types import JSONValue
from tau_ai.fake import FakeProvider
from tau_coding.extensions.api import ExtensionContext
from tau_personal.alwayson import parking
from tau_personal.alwayson.models import Route, SessionMode
from tau_personal.alwayson.parking import ParkedOutcome
from tau_personal.application.dispatcher import Dispatcher
from tau_personal.runtime.alwayson_environment import require_run
from tau_personal.runtime.approvals_runtime import Turn
from tau_personal.runtime.diagnostics import SafeFailure
from tau_personal.runtime.host import CodingSessionHost
from tau_personal.runtime.tool_registry import ManagedRegistry
from tau_personal.tests.approval_p5_fixture import ACTION, STAMP, call, done, rig
from tau_personal.tests.service_p3_fixture import MockSender

pytestmark = pytest.mark.anyio


async def test_copied_turn_and_old_run_lease_are_invalid_immediately_after_park(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = rig(tmp_path, FakeProvider([[done(call())]]))
    contexts: list[Context] = []
    first, sibling = app.runtime.registry.tools

    def validate(arguments: Mapping[str, JSONValue]) -> None:
        first.validate(arguments)
        contexts.append(copy_context())

    app.runtime.registry = ManagedRegistry.build([replace(first, validate=validate), sibling])
    entered, release = asyncio.Event(), asyncio.Event()
    original = app.runtime.settle

    async def settle(turn: Turn) -> ParkedOutcome | None:
        entered.set()
        await release.wait()
        return await original(turn)

    monkeypatch.setattr(app.runtime, "settle", settle)
    app.worker.start()
    try:
        app.store.admit_event(1, "prompt", "synthetic copied capability", STAMP)
        app.worker.wake()
        await asyncio.wait_for(entered.wait(), 3)
        binding = app.hosts[0].alwayson
        assert binding is not None
        with pytest.raises(SafeFailure):
            contexts[0].run(require_run, binding)
        tool = next(tool for tool in app.hosts[0].session.tools if tool.name == ACTION)
        copied = contexts[0].run(
            asyncio.create_task, tool.execute("synthetic-call", {"value": "forged"})
        )
        result = await copied
        assert isinstance(result, AgentToolResult) and not app.effects
        assert not app.runtime.repo.get(1).ready
        release.set()
        await app.wait_run()
        assert app.runtime.repo.get(1).status == "parked" and len(app.provider.calls) == 1
    finally:
        release.set()
        await app.close()


@pytest.mark.parametrize("capacity", ["ordinary_full", "control_full", "codec_failure"])
async def test_card_reservation_has_independent_bounded_capacity_and_rolls_back_on_failure(
    tmp_path: Path,
    capacity: str,
) -> None:
    app = rig(tmp_path, FakeProvider([[done(call())]]))
    original = app.worker.routed_factory
    assert original is not None

    async def factory(route: Route, mode: SessionMode, native: str | None) -> CodingSessionHost:
        host = await original(route, mode, native)
        assert host.session.session_id is not None
        api = app.runtime.api_for(host.session.session_id)

        def fill(event: object, context: ExtensionContext) -> None:
            del event, context
            if capacity == "codec_failure":

                def encode(text: str) -> tuple[str, ...]:
                    if text.startswith("待主人审批"):
                        raise RuntimeError("SYNTHETIC_PRIVATE_CODEC")
                    return (text,)

                app.store._encoders[route.instance_id] = encode
            else:
                for index in range(32 if capacity == "ordinary_full" else 384):
                    key = (
                        f"synthetic-ordinary:{index}"
                        if capacity == "ordinary_full"
                        else f"approval:synthetic:{index}"
                    )
                    app.store.queue(key, "synthetic backlog")

        api.on("tool_call", fill)
        return host

    app.worker.routed_factory = factory
    app.worker.start()
    try:
        app.store.admit_event(1, "prompt", "synthetic capacity", STAMP)
        app.worker.wake()
        await app.wait_run()
        assert not app.effects and len(app.provider.calls) == 1
        count = app.store.db.execute("SELECT COUNT(*) FROM approval_requests").fetchone()[0]
        assert count == (1 if capacity == "ordinary_full" else 0)
        if count:
            assert app.runtime.repo.get(1).ready
        else:
            assert app.store.db.execute("SELECT pending_call FROM runs").fetchone() == ("",)
    finally:
        await app.close()


async def test_post_commit_failure_uses_database_authority_not_model_pending_text(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = rig(tmp_path, FakeProvider([[done(call())]]))

    def fail(stage: str) -> None:
        if stage == "committed":
            raise RuntimeError("synthetic failure after durable commit")

    monkeypatch.setattr(parking, "checkpoint", fail)
    app.worker.start()
    try:
        app.store.admit_event(1, "prompt", "synthetic committed failure", STAMP)
        app.worker.wake()
        await app.wait_run()
        assert app.runtime.repo.get(1).status == "parked" and app.runtime.repo.get(1).ready
        assert not app.effects and not app.worker.failed and len(app.provider.calls) == 1
        assert app.store.db.execute(
            "SELECT COUNT(*) FROM outbox WHERE group_key GLOB 'run:1:*final*'"
        ).fetchone() == (0,)
    finally:
        await app.close()


async def test_removed_policy_at_final_boundary_does_not_fall_back_to_allow(tmp_path: Path) -> None:
    app = rig(tmp_path, FakeProvider([[done(call())], [done()]]))
    original = app.worker.routed_factory
    assert original is not None

    async def factory(route: Route, mode: SessionMode, native: str | None) -> CodingSessionHost:
        host = await original(route, mode, native)
        assert host.session.session_id is not None
        api = app.runtime.api_for(host.session.session_id)

        def remove(event: object, context: ExtensionContext) -> None:
            del event, context
            app.store.db.execute("DELETE FROM approvals WHERE tool_name=?", (ACTION,))

        api.on("tool_call", remove)
        return host

    app.worker.routed_factory = factory
    app.worker.start()
    try:
        app.store.admit_event(1, "prompt", "synthetic policy race", STAMP)
        app.worker.wake()
        await app.wait_run()
        assert not app.effects and len(app.provider.calls) == 1
        assert app.store.db.execute("SELECT COUNT(*) FROM approval_requests").fetchone() == (0,)
    finally:
        await app.close()


async def test_quarantine_does_not_obsolete_another_channel_same_group_key(tmp_path: Path) -> None:
    app = rig(tmp_path, FakeProvider([[done(call())]]))
    app.worker.start()
    try:
        app.store.admit_event(1, "prompt", "synthetic quarantine", STAMP)
        app.worker.wake()
        await app.wait_run()
        app.store.register_instance(
            "web:local", "web", "synthetic", encode_delivery=lambda text: (text,)
        )
        route = app.store.conversation("web:local", "synthetic-peer", "synthetic-target")
        app.store.queue_routed(route, "approval:1:request", "synthetic foreign metadata")
        parking.quarantine(app.runtime.repo, 1)
        assert app.store.db.execute(
            "SELECT status FROM outbox WHERE channel_instance='web:local'"
        ).fetchone() == ("pending",)
    finally:
        await app.close()


async def test_explicit_dispatcher_routes_ready_card_once_and_revocation_stops_new_claim(
    tmp_path: Path,
) -> None:
    app = rig(tmp_path, FakeProvider([[done(call())]]))
    sender = MockSender("telegram:primary")
    dispatcher = Dispatcher(app.store, [sender], clock=lambda: 0, park_runtime=app.runtime)
    app.worker.start()
    try:
        app.store.admit_event(1, "prompt", "synthetic card send", STAMP)
        app.worker.wake()
        await app.wait_run()
        while await dispatcher.send_one():
            pass
        assert len([item for item in sender.sent if item.group == "approval:1:request"]) == 1
        app.store.queue("after-revoke", "must remain pending")
        app.runtime.active = False
        assert not await dispatcher.send_one()
        assert app.store.db.execute(
            "SELECT status FROM outbox WHERE group_key='after-revoke'"
        ).fetchone() == ("pending",)
    finally:
        await app.close()
