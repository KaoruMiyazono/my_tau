"""Whole-Service reopen/unknown acceptance over two real async Mock adapter instances."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from pathlib import Path

import pytest

from tau_agent.tools import AgentToolResult, ToolCancellationToken, ToolUpdateCallback
from tau_agent.types import JSONValue
from tau_personal.alwayson.approval_guards import require_disabled_safe
from tau_personal.alwayson.approval_models import ApprovalFailure
from tau_personal.alwayson.models import Delivery, SendOutcome, VerifiedInbound
from tau_personal.tests.approval_p5_fixture import ACTION, done
from tau_personal.tests.multichannel_p7_fixture import TG, WEB, make, tool
from tau_personal.tests.service_p3_fixture import texts, until

pytestmark = pytest.mark.anyio


async def test_registered_foreign_codec_and_exact_native_restore_before_queued_effect(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    first = make(
        tmp_path,
        [tool(ACTION, "saved-web-call", {"value": "saved args"}), [done(text="TG_BEFORE_RESTART")]],
    )
    await first.start()
    try:
        await first.send(WEB, "1", "WEB_BEFORE_RESTART")
        run = await first.parked()
        await first.send(TG, "1", "TG_BEFORE_RESTART")
        await first.idle(2)
        native = first.store.native_route(first.route(WEB), "main")
        assert first.flow is not None
        monkeypatch.setattr(first.flow, "has_work", lambda: False)
        code = first.code(run)
        await first.send(WEB, "2", code, "approve")
        assert first.flow.repo.get(run).status == "approved_queued" and not first.effects
    finally:
        await first.close()
    second = make(tmp_path, [])
    await second.start()
    try:
        await second.recorded(run)
        assert not second.provider.calls and len(second.effects) == 1
        assert second.effects[0][:2] == ("saved-web-call", {"value": "saved args"})
        assert second.hosts[0][2].session.session_id == native
        assert second.hosts[0][0] == second.route(WEB)
        duplicate = await second.service.ingresses[WEB].accept(
            VerifiedInbound("2", "approve", code)
        )
        assert duplicate.status == "duplicate" and len(second.effects) == 1
        assert len((tmp_path / "synthetic-effects.jsonl").read_text().splitlines()) == 1
        await until(
            lambda: any(d.group == f"approval:{run}:terminal" for d in second.senders[WEB].sent)
        )
        assert not any(d.group.startswith(f"approval:{run}:") for d in second.senders[TG].sent)
    finally:
        await second.close()


async def test_stop_drain_started_effect_keeps_db_memory_open_and_unknown_does_not_rerun(
    tmp_path: Path,
) -> None:
    entered, cleaning, release = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def raw(
        tool_call_id: str,
        arguments: Mapping[str, JSONValue],
        signal: ToolCancellationToken | None = None,
        on_update: ToolUpdateCallback | None = None,
    ) -> AgentToolResult:
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            cleaning.set()
            await release.wait()
        return AgentToolResult()

    first = make(
        tmp_path, [tool(ACTION, "unknown-web", {"value": "effect before interruption"})], raw=raw
    )
    await first.start()
    closer = None
    try:
        await first.send(WEB, "1", "WEB_STARTED_UNKNOWN")
        run = await first.parked()
        code = first.code(run)
        await first.send(WEB, "2", code, "approve")
        await asyncio.wait_for(entered.wait(), 4)
        await first.send(TG, "1", "TG_ACCEPTED_UNSTARTED")
        saved_store = first.store
        saved_memory = first.service.memory
        closer = asyncio.create_task(first.close())
        await asyncio.wait_for(cleaning.wait(), 4)
        assert saved_store.db.execute("SELECT 1").fetchone() == (1,)
        assert saved_memory is not None and not saved_memory.closed
        assert not closer.done()
        late = await first.service.ingresses[WEB].accept(
            VerifiedInbound("3", "prompt", "late input")
        )
        assert late.status == "closed"
        assert saved_store.db.execute(
            "SELECT status FROM events WHERE source='telegram'"
        ).fetchone() == ("pending",)
        release.set()
        await asyncio.wait_for(closer, 4)
        assert saved_memory.closed and len(first.effects) == 1
    finally:
        release.set()
        await first.close()
    # Known-unstarted ordinary input can continue, but the started effect never runs again.
    second = make(tmp_path, [[done(text="TG_AFTER_RESTART")]])
    await second.start()
    try:
        await second.recorded(run)
        await second.idle(1)
        assert second.flow is not None and second.flow.repo.get(run).status == "execution_unknown"
        assert (
            not second.effects
            and len((tmp_path / "synthetic-effects.jsonl").read_text().splitlines()) == 1
        )
        assert "TG_ACCEPTED_UNSTARTED" in texts(second.provider.calls[0][2])
        assert "WEB_STARTED_UNKNOWN" not in texts(second.provider.calls[0][2])
        assert second.store.db.execute("SELECT COUNT(*) FROM approval_slots").fetchone() == (1,)
        with pytest.raises(ApprovalFailure, match="unresolved"):
            require_disabled_safe(second.store.db)
        await second.send(WEB, "4", code, "approve")
        assert not second.effects
    finally:
        await second.close()


async def test_uncertain_web_terminal_does_not_regenerate_effect_receipt_or_model(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    first = make(tmp_path, [tool(ACTION, "uncertain-delivery", {"value": "synthetic"})])

    async def send(delivery: Delivery) -> SendOutcome:
        first.senders[WEB].sent.append(delivery)
        return (
            SendOutcome("uncertain")
            if delivery.group.endswith(":terminal")
            else SendOutcome("sent")
        )

    monkeypatch.setattr(first.senders[WEB], "send", send)
    await first.start()
    try:
        await first.send(WEB, "1", "WEB_DELIVERY_UNKNOWN")
        run = await first.parked()
        code = first.code(run)
        await first.send(WEB, "2", code, "approve")
        await first.recorded(run)
        await until(
            lambda: (
                first.store.db.execute(
                    "SELECT status FROM outbox WHERE group_key=?", (f"approval:{run}:terminal",)
                ).fetchone()
                == ("uncertain",)
            )
        )
    finally:
        await first.close()
    second = make(tmp_path, [])
    await second.start()
    try:
        await second.send(WEB, "2", code, "approve")
        assert not second.effects and not second.provider.calls and not second.hosts
        assert second.store.db.execute(
            "SELECT status FROM outbox WHERE group_key=?", (f"approval:{run}:terminal",)
        ).fetchone() == ("uncertain",)
        assert not any(d.group == f"approval:{run}:terminal" for d in second.senders[WEB].sent)
    finally:
        await second.close()
