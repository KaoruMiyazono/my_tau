"""Source authentication/parsing, shared receipt CAS, bounded independent owner controls."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from typing import Any, cast

import pytest

from tau_personal.alwayson.models import PreparedSource, VerifiedInbound
from tau_personal.application.service import Service
from tau_personal.channels.telegram.client import TelegramClient
from tau_personal.channels.telegram.source import TelegramSource
from tau_personal.runtime.timers import TimerLoop
from tau_personal.tests.approval_p5_fixture import NOW, until
from tau_personal.tests.approval_p6_fixture import rig
from tau_personal.tests.service_p3_fixture import MockSender, MockSource

pytestmark = pytest.mark.anyio


@pytest.mark.parametrize(
    "text,operation",
    [
        ("/approve 0123456789", "approve"),
        ("/deny@synthetic_bot 0123456789", "deny"),
        ("批准 0123456789", "approve"),
        ("拒绝 0123456789", "deny"),
        ("/approve WRONG", "approval_invalid"),
        ("批准 bad", "approval_invalid"),
        ("yes", "prompt"),
    ],
)
async def test_telegram_exact_local_approval_syntax_never_guesses_yes(
    tmp_path: Path, text: str, operation: str
) -> None:
    source = TelegramSource(
        cast(TelegramClient, object()),
        user_id=7,
        chat_id=7,
        workspace=str(tmp_path),
        clock=lambda: 0,
        approvals=True,
    )
    source.username = "synthetic_bot"
    message: dict[str, Any] = {
        "message_id": 1,
        "date": 1,
        "from": {"id": 7, "is_bot": False},
        "chat": {"id": 7, "type": "private"},
        "text": text,
    }
    result = source.parse(message)
    assert result is not None and result.operation == operation
    changes: list[dict[str, Any]] = [
        {"from": {"id": 8, "is_bot": False}},
        {"chat": {"id": 7, "type": "group"}},
        {"from": {"id": 7, "is_bot": True}},
        {"date": -1},
        {"text": "/approve@another_bot 0123456789"},
    ]
    for changed in changes:
        assert source.parse({**message, **changed}) is None


async def test_single_service_source_control_sender_and_deadline_assembly(tmp_path: Path) -> None:
    app = rig(tmp_path)

    class OwnerSource(MockSource):
        async def prepare(self) -> PreparedSource:
            prepared = await super().prepare()
            return replace(
                prepared,
                principal=replace(
                    app.actor().principal,
                    capabilities=app.actor().principal.capabilities | {"prompt", "local_control"},
                ),
            )

    source = OwnerSource("telegram:primary", app.flow.settings.cwd)
    sender = MockSender("telegram:primary")

    async def bootstrap(service: Service, prepared: tuple[PreparedSource, ...]) -> None:
        del prepared
        service.store, service.worker = app.base.store, app.base.worker
        service.approvals, service.alwayson = app.flow, app.binding
        service.timer_loop = TimerLoop(
            app.base.store,
            on_event_queued=app.base.worker.wake,
            now_fn=lambda: NOW,
            routed=True,
            approvals=app.flow,
        )

    service = Service([source], [sender], bootstrap, clock=lambda: NOW.timestamp(), now=lambda: NOW)
    try:
        await service.start()
        ingress = service.ingresses["telegram:primary"]
        assert (
            await ingress.accept(VerifiedInbound("1", "prompt", "synthetic ask"))
        ).status == "accepted"
        await app.base.wait_run()
        assert (
            await ingress.accept(VerifiedInbound("2", "approve", app.code))
        ).status == "accepted"
        await app.recorded()
        await until(lambda: any(item.group == "approval:1:terminal" for item in sender.sent))
        assert len(app.calls) == 1 and len(app.base.provider.calls) == 1
        assert service.controls is not None and service.controls.runner is not None
        # Owner view stays local and uses the same receipt namespace as prompt/answers.
        assert (
            await ingress.accept(VerifiedInbound("2", "prompt", "reuse answer id"))
        ).status == "conflict"
    finally:
        await service.aclose()
    assert not service.accepting and app.flow.active is False


async def test_control_ack_is_independent_of_ordinary_outbox_capacity_and_duplicates_bounded(
    tmp_path: Path,
) -> None:
    app = rig(tmp_path)
    try:
        await app.park()
        for n in range(32):
            app.base.store.queue(f"synthetic-normal:{n}", "synthetic backlog")
        await app.answer("deny")
        await app.recorded()
        assert not app.calls
        assert app.base.store.db.execute(
            "SELECT COUNT(*) FROM outbox WHERE group_key GLOB 'control:approval:*'"
        ).fetchone() == (1,)
        for _ in range(4):
            assert (
                await app.controls.submit(app.actor(), VerifiedInbound("2", "deny", app.code))
            ).status == "duplicate"
        assert app.base.store.db.execute(
            "SELECT COUNT(*) FROM outbox WHERE group_key GLOB 'control:approval:*'"
        ).fetchone() == (1,)
    finally:
        await app.close()


async def test_control_capacity_refuses_without_consuming_or_deciding_new_request(
    tmp_path: Path,
) -> None:
    app = rig(tmp_path)
    try:
        await app.park()
        for n in range(32):
            app.base.store.queue(f"control:approval:synthetic-{n}", "synthetic backlog")
        result = await app.controls.submit(app.actor(), VerifiedInbound("2", "approve", app.code))
        assert result.status == "rejected" and app.flow.repo.get(1).status == "parked"
        assert (
            app.base.store.db.execute(
                "SELECT 1 FROM ingress_receipts WHERE external_id='2'"
            ).fetchone()
            is None
        )
    finally:
        await app.close()


async def test_owner_waiting_reads_only_safe_metadata_not_raw_frozen_or_outbox_body(
    tmp_path: Path,
) -> None:
    import sqlite3

    app = rig(tmp_path)
    try:
        await app.park()

        def guard(
            action: int,
            table: str | None,
            column: str | None,
            database: str | None,
            origin: str | None,
        ) -> int:
            del database, origin
            if action == sqlite3.SQLITE_READ and (table, column) in {
                ("runs", "pending_call"),
                ("runs", "pending_hash"),
                ("outbox", "text"),
                ("approval_executions", "safe_result"),
            }:
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK

        app.base.store.db.set_authorizer(guard)
        assert (
            await app.controls.submit(app.actor(), VerifiedInbound("2", "approval_view"))
        ).status == "accepted"
        app.base.store.db.set_authorizer(None)
        body = app.base.store.db.execute(
            "SELECT text FROM outbox WHERE group_key GLOB 'control:approval:*'"
        ).fetchone()[0]
        assert app.code in body and "ORIGINAL" not in body
        bad_code = app.code[:-1] + ("0" if app.code[-1] != "0" else "1")
        assert (
            await app.controls.submit(app.actor(), VerifiedInbound("3", "approve", bad_code))
        ).status == "rejected"
        assert (
            await app.controls.submit(
                app.actor(), VerifiedInbound("4", "approval_cancel", "r9223372036854775808")
            )
        ).status == "rejected"
        assert app.flow.repo.get(1).status == "parked" and not app.calls
    finally:
        app.base.store.db.set_authorizer(None)
        await app.close()


async def test_control_codec_failure_rolls_back_decision_and_receipt_together(
    tmp_path: Path,
) -> None:
    app = rig(tmp_path)
    try:
        await app.park()

        def bad(text: str) -> tuple[str, ...]:
            if text.startswith("审批 r"):
                raise RuntimeError("SYNTHETIC_PRIVATE_CODEC")
            return (text,)

        app.base.store._encoders["telegram:primary"] = bad
        with pytest.raises(RuntimeError, match="SYNTHETIC_PRIVATE_CODEC"):
            await app.controls.handle(app.actor(), VerifiedInbound("2", "deny", app.code))
        assert app.flow.repo.get(1).status == "parked"
        assert (
            app.base.store.db.execute(
                "SELECT 1 FROM ingress_receipts WHERE external_id='2'"
            ).fetchone()
            is None
        )
        assert (
            app.base.store.db.execute("SELECT 1 FROM events WHERE source='approval'").fetchone()
            is None
        )
    finally:
        await app.close()
