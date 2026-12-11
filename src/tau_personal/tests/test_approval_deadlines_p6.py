"""Clock/deadline producer is independent of the busy Agent/effect task."""

from __future__ import annotations

import asyncio
from datetime import timedelta
from pathlib import Path

import pytest

from tau_personal.alwayson.models import VerifiedInbound
from tau_personal.alwayson.parking import ParkedOutcome
from tau_personal.runtime.approval_flow import ApprovalFlow
from tau_personal.runtime.approvals_runtime import Turn
from tau_personal.runtime.host import RunResult
from tau_personal.runtime.timers import TimerLoop
from tau_personal.tests.approval_p5_fixture import NOW, STAMP, until
from tau_personal.tests.approval_p6_fixture import rig

pytestmark = pytest.mark.anyio


async def test_busy_execution_slot_does_not_block_expire_or_owner_ack(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = rig(tmp_path)
    try:
        await app.park()
        # Agent execution slot is held by unrelated synthetic async work, not the deadline producer.
        entered, release = asyncio.Event(), asyncio.Event()
        original = app.base.worker._approval_step

        async def busy(flow: ApprovalFlow) -> RunResult:
            entered.set()
            await release.wait()
            return await original(flow)

        monkeypatch.setattr(app.base.worker, "_approval_step", busy)
        await app.answer()
        await asyncio.wait_for(entered.wait(), 3)
        current = NOW + timedelta(hours=73)
        app.flow.now = lambda: current
        loop = TimerLoop(
            app.base.store,
            on_event_queued=app.base.worker.wake,
            now_fn=lambda: current,
            routed=True,
            approvals=app.flow,
        )
        assert loop.step() == 1
        assert app.flow.repo.get(1).status == "expired"
        result = await app.controls.submit(app.actor(), VerifiedInbound("3", "deny", app.code))
        assert result.status == "accepted" and not app.calls
        release.set()
        await app.recorded()
        assert not app.calls and len(app.base.provider.calls) == 1
    finally:
        if "release" in locals():
            release.set()
        await app.close()


async def test_expiry_before_native_ready_still_persists_original_receipt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = rig(tmp_path)
    entered, release = asyncio.Event(), asyncio.Event()
    actual = app.flow.settle

    async def delayed(turn: Turn) -> ParkedOutcome | None:
        entered.set()
        await release.wait()
        return await actual(turn)

    monkeypatch.setattr(app.flow, "settle", delayed)
    app.base.worker.start()
    app.controls.start()
    try:
        app.base.store.admit_event(1, "prompt", "synthetic expiry during settle", STAMP)
        app.base.worker.wake()
        await asyncio.wait_for(entered.wait(), 3)
        assert not app.flow.repo.get(1).ready
        assert (
            await app.controls.submit(app.actor(), VerifiedInbound("2", "approve", app.code))
        ).status == "rejected"
        late = NOW + timedelta(hours=73)
        app.flow.now = lambda: late
        timer = TimerLoop(
            app.base.store,
            on_event_queued=app.base.worker.wake,
            now_fn=lambda: late,
            routed=True,
            approvals=app.flow,
        )
        assert timer.step() == 1
        release.set()
        await app.recorded()
        assert app.flow.repo.get(1).status == "expired" and app.flow.repo.get(1).ready
        assert not app.calls and len(app.base.provider.calls) == 1
    finally:
        release.set()
        await app.close()


async def test_reminder_once_expiry_wins_and_clock_rollback_never_extends(tmp_path: Path) -> None:
    app = rig(tmp_path)
    try:
        await app.park()
        now = NOW + timedelta(hours=48)
        app.flow.now = lambda: now
        loop = TimerLoop(
            app.base.store,
            on_event_queued=app.base.worker.wake,
            now_fn=lambda: now,
            routed=True,
            approvals=app.flow,
        )
        assert loop.step() == 1 and loop.step() == 0
        assert app.base.store.db.execute(
            "SELECT COUNT(*) FROM outbox WHERE group_key='approval:1:remind'"
        ).fetchone() == (1,)
        now = NOW + timedelta(hours=72)
        while (delivery := app.base.store.take(now.timestamp())) is not None:
            assert delivery.group not in {"approval:1:request", "approval:1:remind"}
            app.base.store.sent(delivery)
        assert loop.step() == 1
        app.base.worker.wake()
        await app.recorded()
        now = NOW
        assert loop.step() == 0 and app.flow.repo.get(1).status == "expired"
        assert not app.calls
        assert app.base.store.db.execute(
            "SELECT status FROM outbox WHERE group_key='approval:1:remind'"
        ).fetchone() == ("obsolete",)
    finally:
        await app.close()


async def test_effect_claim_checks_expiry_without_sweep_and_can_withdraw_unstarted_approval(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = rig(tmp_path)
    try:
        await app.park()
        original = app.flow.has_work
        monkeypatch.setattr(app.flow, "has_work", lambda: False)
        app.flow.outcomes.sweep((NOW + timedelta(hours=48)).isoformat(timespec="microseconds"))
        app.flow.now = lambda: NOW + timedelta(hours=49)
        await app.answer()
        assert app.flow.repo.get(1).status == "approved_queued"
        assert app.base.store.db.execute(
            "SELECT status FROM outbox WHERE group_key='approval:1:remind'"
        ).fetchone() == ("obsolete",)
        await app.answer("approval_cancel", "3")
        assert app.flow.repo.get(1).status == "cancelled" and not app.calls
        monkeypatch.setattr(app.flow, "has_work", original)
        app.base.worker.wake()
        await app.recorded()
    finally:
        await app.close()


async def test_delayed_effect_claim_never_executes_expired_saved_call(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = rig(tmp_path)
    try:
        await app.park()
        original = app.flow.has_work
        monkeypatch.setattr(app.flow, "has_work", lambda: False)
        await app.answer()
        app.flow.now = lambda: NOW + timedelta(hours=72)
        monkeypatch.setattr(app.flow, "has_work", original)
        app.base.worker.wake()
        await app.recorded()
        assert app.flow.repo.get(1).status == "expired" and not app.calls
        assert app.base.store.db.execute("SELECT COUNT(*) FROM approval_executions").fetchone() == (
            0,
        )
    finally:
        await app.close()


@pytest.mark.parametrize("change", ["branch", "policy", "pointer"])
async def test_changed_proof_policy_or_pointer_after_answer_cannot_execute(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    app = rig(tmp_path)
    try:
        await app.park()
        original = app.flow.has_work
        monkeypatch.setattr(app.flow, "has_work", lambda: False)
        await app.answer()
        if change == "branch":
            await app.base.hosts[0].session.append_custom_entry("synthetic_late", {"safe": True})
        elif change == "pointer":
            app.base.store.set_native_route(
                app.base.store.default_route, "main", "synthetic-other-native"
            )
        else:
            tool = app.flow.registry.tools[0].name
            app.flow.repo.set_rule(tool, "deny", expected_revision=1, now=STAMP)
        monkeypatch.setattr(app.flow, "has_work", original)
        app.base.worker.wake()
        await until(
            lambda: (
                app.base.store.db.execute(
                    "SELECT phase FROM runs WHERE source='approval'"
                ).fetchone()
                == ("approval_recording_unknown",)
            )
        )
        assert app.flow.repo.get(1).status == "stale" and not app.calls
        assert app.base.store.db.execute("SELECT COUNT(*) FROM approval_slots").fetchone() == (1,)
    finally:
        await app.close()
