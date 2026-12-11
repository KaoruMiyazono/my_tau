"""Durable park/Native proof recovery and cancellation races; no effect replay."""

from __future__ import annotations

import asyncio
from datetime import timedelta
from pathlib import Path

import pytest

from tau_agent.session import SessionEntry
from tau_agent.types import JSONValue
from tau_ai.fake import FakeProvider
from tau_personal.alwayson.parking import ParkedOutcome
from tau_personal.runtime import approvals_runtime
from tau_personal.runtime.approvals_runtime import Turn
from tau_personal.tests.approval_p5_fixture import (
    ACTION,
    NOW,
    SIBLING,
    STAMP,
    call,
    done,
    rig,
    until,
)

pytestmark = pytest.mark.anyio


@pytest.mark.parametrize("ready", [False, True])
async def test_restart_checks_original_native_without_model_tool_or_input_replay(
    tmp_path: Path, ready: bool
) -> None:
    first = rig(tmp_path, FakeProvider([[done(call(), call(SIBLING, "sibling"))]]))
    first.worker.start()
    first.store.admit_event(1, "prompt", "synthetic original", STAMP)
    first.worker.wake()
    await first.wait_run()
    native = first.store.current_session
    assert native is not None
    record = first.hosts[0].manager.get_session(native)
    assert record is not None
    path = record.path
    before = path.read_bytes()
    if not ready:
        first.store.db.execute(
            "UPDATE approval_requests SET ready_at=NULL,settled_native_anchor=NULL,"
            "settled_branch_hash=NULL"
        )
    await first.close()
    second = rig(tmp_path, FakeProvider([]))
    second.worker.start()
    try:
        await until(lambda: second.runtime.repo.get(1).ready)
        assert second.store.current_session == native and not second.hosts
        assert not second.effects and not second.provider.calls and path.read_bytes() == before
        assert second.runtime.repo.get(1).status == "parked"
    finally:
        await second.close()


async def test_changed_native_branch_quarantines_and_never_sends_or_replays(tmp_path: Path) -> None:
    first = rig(tmp_path, FakeProvider([[done(call())]]))
    first.worker.start()
    first.store.admit_event(1, "prompt", "synthetic original", STAMP)
    first.worker.wake()
    await first.wait_run()
    # Public Native append, never fabricate JSONL or fake ToolResult messages.
    await first.hosts[0].session.append_custom_entry("synthetic_late", {"safe": True})
    await first.close()
    second = rig(tmp_path, FakeProvider([]))
    second.worker.start()
    try:
        await until(lambda: second.runtime.repo.get(1).status == "stale")
        assert not second.effects and not second.provider.calls
        assert second.store.db.execute(
            "SELECT status FROM outbox WHERE group_key='approval:1:request'"
        ).fetchone() == ("obsolete",)
        assert second.store.db.execute("SELECT COUNT(*) FROM approval_slots").fetchone() == (1,)
    finally:
        await second.close()


@pytest.mark.parametrize("cancel_kind", ["user", "timeout", "shutdown"])
async def test_cancel_timeout_shutdown_drain_proof_without_overwriting_park(
    tmp_path: Path, cancel_kind: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = rig(tmp_path, FakeProvider([[done(call(), call(SIBLING, "sibling"))]]))
    entered, release = asyncio.Event(), asyncio.Event()
    original = app.runtime.settle

    async def settle(turn: Turn) -> ParkedOutcome | None:
        entered.set()
        await release.wait()
        return await original(turn)

    monkeypatch.setattr(app.runtime, "settle", settle)
    if cancel_kind == "timeout":
        app.worker.timeout = 0.03
    app.worker.start()
    closing = None
    try:
        app.store.admit_event(1, "prompt", "synthetic race", STAMP)
        app.worker.wake()
        await asyncio.wait_for(entered.wait(), 3)
        if cancel_kind == "user":
            app.worker.cancel(99)
        elif cancel_kind == "shutdown":
            closing = asyncio.create_task(app.worker.aclose())
        else:
            await asyncio.sleep(0.05)
        assert app.runtime.repo.get(1).status == "parked"
        assert not app.runtime.repo.get(1).ready
        release.set()
        if closing is not None:
            await asyncio.wait_for(closing, 3)
        else:
            await app.wait_run()
        assert app.runtime.repo.get(1).ready
        assert app.runtime.repo.get(1).status == "parked"
        assert not app.effects and len(app.provider.calls) == 1
        assert app.store.db.execute(
            "SELECT COUNT(*) FROM outbox WHERE group_key GLOB 'run:1:*final*'"
        ).fetchone() == (0,)
    finally:
        release.set()
        await app.close()


async def test_proof_failure_marks_stale_not_ordinary_failed_and_leaves_slot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = rig(tmp_path, FakeProvider([[done(call())]]))

    def refuse(
        entries: list[SessionEntry], leaf: str | None, value: dict[str, JSONValue]
    ) -> tuple[str, str]:
        raise RuntimeError("SYNTHETIC_PRIVATE_PROOF")

    monkeypatch.setattr(approvals_runtime, "branch_proof", refuse)
    app.worker.start()
    try:
        app.store.admit_event(1, "prompt", "synthetic proof failure", STAMP)
        app.worker.wake()
        await app.wait_run()
        assert app.runtime.repo.get(1).status == "stale" and not app.worker.failed
        assert not app.effects and len(app.provider.calls) == 1
        assert app.store.db.execute("SELECT COUNT(*) FROM approval_slots").fetchone() == (1,)
    finally:
        await app.close()


async def test_earlier_tool_effect_is_not_rolled_back_and_only_first_ask_is_frozen(
    tmp_path: Path,
) -> None:
    app = rig(
        tmp_path, FakeProvider([[done(call(SIBLING, "earlier"), call(), call(ACTION, "second"))]])
    )
    app.worker.start()
    try:
        app.store.admit_event(1, "prompt", "synthetic partial batch", STAMP)
        app.worker.wake()
        await app.wait_run()
        assert app.effects == [(SIBLING, "earlier")]
        assert app.store.db.execute("SELECT COUNT(*) FROM approval_requests").fetchone() == (1,)
        assert len(app.provider.calls) == 1
    finally:
        await app.close()


async def test_delivery_observation_of_expiry_survives_restart_and_wall_clock_rollback(
    tmp_path: Path,
) -> None:
    first = rig(tmp_path, FakeProvider([[done(call())]]))
    first.worker.start()
    first.store.admit_event(1, "prompt", "synthetic clock rollback", STAMP)
    first.worker.wake()
    await first.wait_run()
    late = NOW + timedelta(hours=73)
    while (delivery := first.store.take(late.timestamp())) is not None:
        assert not delivery.group.startswith("approval:")
        first.store.sent(delivery)
    await first.close()
    second = rig(tmp_path, FakeProvider([]))
    try:
        assert second.store.take(NOW.timestamp()) is None
        assert second.store.db.execute(
            "SELECT value FROM meta WHERE key='approval_clock'"
        ).fetchone() == (late.isoformat(timespec="microseconds"),)
        assert second.runtime.repo.sweep(STAMP)[0].action == "expired"
        assert not second.effects and not second.provider.calls
    finally:
        await second.close()


async def test_expired_card_is_not_claimed_even_if_deadline_producer_has_not_run(
    tmp_path: Path,
) -> None:
    app = rig(tmp_path, FakeProvider([[done(call())]]))
    app.worker.start()
    try:
        app.store.admit_event(1, "prompt", "synthetic expiry", STAMP)
        app.worker.wake()
        await app.wait_run()
        while (delivery := app.store.take((NOW + timedelta(hours=73)).timestamp())) is not None:
            assert not delivery.group.startswith("approval:")
            app.store.sent(delivery)
    finally:
        await app.close()
