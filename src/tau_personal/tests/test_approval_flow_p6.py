"""Actual Native Park -> local answer -> exact raw executor -> durable CustomEntry, no model."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest

from tau_agent.session import CustomEntry
from tau_ai.fake import FakeProvider
from tau_personal.alwayson.approval_models import ApprovalFailure
from tau_personal.alwayson.models import Principal, VerifiedInbound
from tau_personal.runtime.approval_flow import current_effect_key
from tau_personal.tests.approval_p5_fixture import call, done
from tau_personal.tests.approval_p6_fixture import rig

pytestmark = pytest.mark.anyio


async def test_exact_direct_execution_no_regenerated_args_model_or_fake_tool_result(
    tmp_path: Path,
) -> None:
    app = rig(tmp_path)
    try:
        await app.park()
        await app.answer()
        await app.recorded()
        assert len(app.calls) == 1 and app.calls[0][:2] == ("synthetic-call", {"value": "ORIGINAL"})
        assert app.calls[0][2].startswith("approval:1:")
        assert len(app.base.provider.calls) == 1
        entries = await app.base.hosts[0].session.session_entries()
        records = [
            e for e in entries if isinstance(e, CustomEntry) and e.namespace == "approval_result"
        ]
        assert len(records) == 1 and records[0].data["code"] == "succeeded"
        assert records[0].data["safe_result"] == "合成效果已完成。"
        assert "SYNTHETIC_PRIVATE_RAW_RESULT" not in repr(entries)
        assert app.base.store.db.execute("SELECT COUNT(*) FROM approval_slots").fetchone() == (0,)
        assert app.base.store.db.execute(
            "SELECT status,payload FROM events WHERE source='approval'"
        ).fetchone() == ("done", "{}")
        assert app.base.store.db.execute(
            "SELECT source,native_session_id,parent_run_id,phase FROM runs WHERE source='approval'"
        ).fetchone() == ("approval", app.base.hosts[0].session.session_id, 1, "approval_recorded")
        terminal = app.base.store.db.execute(
            "SELECT text FROM outbox WHERE group_key='approval:1:terminal'"
        ).fetchone()[0]
        assert "执行成功" in terminal and "未调用模型解释" in terminal
        with pytest.raises(ApprovalFailure):
            current_effect_key()
    finally:
        await app.close()


@pytest.mark.parametrize(
    "operation,expected", [("deny", "denied"), ("approval_cancel", "cancelled")]
)
async def test_owner_refusal_records_without_effect_and_releases_only_after_receipt(
    tmp_path: Path, operation: str, expected: str
) -> None:
    app = rig(tmp_path)
    try:
        await app.park()
        await app.answer(operation)
        await app.recorded()
        assert app.flow.repo.get(1).status == expected and not app.calls
        assert len(app.base.provider.calls) == 1
        assert app.base.store.db.execute("SELECT COUNT(*) FROM approval_executions").fetchone() == (
            0,
        )
        assert app.base.store.db.execute("SELECT COUNT(*) FROM approval_slots").fetchone() == (0,)
    finally:
        await app.close()


async def test_duplicate_opposite_and_shared_default_message_ledger_do_not_reexecute(
    tmp_path: Path,
) -> None:
    app = rig(tmp_path)
    try:
        await app.park()
        await app.answer()
        await app.recorded()
        duplicate = await app.controls.submit(
            app.actor(), VerifiedInbound("2", "approve", app.code)
        )
        opposite = await app.controls.submit(app.actor(), VerifiedInbound("3", "deny", app.code))
        conflict = await app.controls.submit(app.actor(), VerifiedInbound("2", "deny", app.code))
        assert (
            duplicate.status == "duplicate"
            and opposite.status == "accepted"
            and conflict.status == "conflict"
        )
        assert app.base.store.claim(2, "prompt", "cannot reuse control ID") == "conflict"
        assert len(app.calls) == 1 and app.flow.repo.get(1).status == "succeeded"
        assert app.base.store.db.execute(
            "SELECT COUNT(*) FROM events WHERE source='approval'"
        ).fetchone() == (1,)
    finally:
        await app.close()


@pytest.mark.parametrize("wrong", ["owner", "public", "capability", "route"])
async def test_wrong_owner_private_capability_or_original_route_cannot_answer(
    tmp_path: Path, wrong: str
) -> None:
    app = rig(tmp_path)
    try:
        await app.park()
        actor = app.actor()
        if wrong == "owner":
            actor = replace(actor, owner="another-owner")
        elif wrong == "public":
            actor = replace(
                actor, principal=Principal("synthetic", False, frozenset({"approval_answer"}))
            )
        elif wrong == "capability":
            actor = replace(actor, principal=Principal("synthetic", True, frozenset()))
        else:
            app.base.store.register_instance(
                "web:local", "web", "synthetic", encode_delivery=lambda t: (t,)
            )
            actor = replace(actor, route=app.base.store.conversation("web:local", "peer", "target"))
        if wrong != "route":
            with pytest.raises(ApprovalFailure, match="permission"):
                await app.controls.submit(actor, VerifiedInbound("2", "approve", app.code))
        else:
            result = await app.controls.submit(actor, VerifiedInbound("2", "approve", app.code))
            assert result.status == "rejected"
        assert app.flow.repo.get(1).status == "parked" and not app.calls
    finally:
        await app.close()


async def test_post_hook_frozen_final_args_are_directly_executed_not_native_original_args(
    tmp_path: Path,
) -> None:
    from tau_coding.extensions.api import ToolCallHookResult
    from tau_personal.alwayson.models import Route, SessionMode
    from tau_personal.runtime.host import CodingSessionHost

    app = rig(tmp_path)
    actual = app.base.worker.routed_factory
    assert actual is not None

    async def factory(route: Route, mode: SessionMode, native: str | None) -> CodingSessionHost:
        host = await actual(route, mode, native)
        assert host.session.session_id is not None
        app.flow.api_for(host.session.session_id).on(
            "tool_call",
            lambda event, context: ToolCallHookResult(
                arguments={"value": "FINAL", "nested": [1, True, "unchanged"]}
            ),
        )
        return host

    app.base.worker.routed_factory = factory
    try:
        await app.park()
        card = app.base.store.db.execute(
            "SELECT text FROM outbox WHERE group_key='approval:1:request'"
        ).fetchone()[0]
        assert f"/approve {app.code}" in card
        await app.answer()
        await app.recorded()
        assert app.calls[0][1] == {"value": "FINAL", "nested": [1, True, "unchanged"]}
        assert len(app.base.provider.calls) == 1
    finally:
        await app.close()


async def test_competing_approve_deny_has_only_one_durable_decision_and_effect(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import asyncio

    app = rig(tmp_path)
    try:
        await app.park()
        actual = app.flow.has_work
        monkeypatch.setattr(app.flow, "has_work", lambda: False)
        await asyncio.gather(
            app.controls.handle(app.actor(), VerifiedInbound("2", "approve", app.code)),
            app.controls.handle(app.actor(), VerifiedInbound("3", "deny", app.code)),
        )
        assert app.flow.repo.get(1).status in {"approved_queued", "denied"}
        decision = app.base.store.db.execute("SELECT decision FROM approval_requests").fetchone()[0]
        monkeypatch.setattr(app.flow, "has_work", actual)
        app.base.worker.wake()
        await app.recorded()
        assert len(app.calls) == (1 if decision == "approve" else 0)
        assert app.base.store.db.execute(
            "SELECT COUNT(*) FROM events WHERE source='approval'"
        ).fetchone() == (1,)
    finally:
        await app.close()


async def test_live_descriptor_revision_change_after_approval_is_not_executed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tau_personal.runtime.tool_registry import ManagedRegistry

    app = rig(tmp_path)
    try:
        await app.park()
        actual = app.flow.has_work
        monkeypatch.setattr(app.flow, "has_work", lambda: False)
        await app.answer()
        first, sibling = app.flow.registry.tools
        app.flow.registry = ManagedRegistry.build([replace(first, revision="v2"), sibling])
        monkeypatch.setattr(app.flow, "has_work", actual)
        app.base.worker.wake()
        await app.recorded()
        assert app.flow.repo.get(1).status == "stale" and not app.calls
        assert len(app.base.provider.calls) == 1
    finally:
        await app.close()


async def test_changed_reply_route_is_not_used_for_outcome_or_notification(tmp_path: Path) -> None:
    app = rig(tmp_path)
    try:
        await app.park()
        app.base.store.db.execute(
            "UPDATE reply_routes SET version=version+1,target_ref='synthetic-other-target'"
        )
        with pytest.raises(ApprovalFailure, match="stale"), app.base.store._atomic():
            app.flow.outcomes.outcome(1, "stale", app.flow.stamp())
        assert app.base.store.db.execute(
            "SELECT COUNT(*) FROM events WHERE source='approval'"
        ).fetchone() == (0,)
        assert not app.calls
    finally:
        await app.close()


async def test_original_conversation_input_waits_until_receipt_then_is_a_new_human_turn(
    tmp_path: Path,
) -> None:
    app = rig(tmp_path, FakeProvider([[done(call())], [done(text="later explicit user reply")]]))
    try:
        await app.park()
        assert app.base.store.admit_event(9, "prompt", "synthetic new question", app.flow.stamp())
        await app.answer()
        await app.recorded()
        from tau_personal.tests.approval_p5_fixture import until

        await until(lambda: len(app.base.provider.calls) == 2 and app.base.worker.active is None)
        assert len(app.calls) == 1
    finally:
        await app.close()
