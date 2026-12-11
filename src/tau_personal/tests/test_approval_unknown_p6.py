"""Started unknown is durable, no automatic effect retry; persistence uncertainty is separate."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from contextvars import copy_context
from dataclasses import replace
from pathlib import Path

import pytest

from tau_agent.messages import TextContent
from tau_agent.tools import AgentToolResult, ToolCancellationToken, ToolUpdateCallback
from tau_agent.types import JSONValue
from tau_ai.fake import FakeProvider
from tau_personal.alwayson.approval_freeze import canonical
from tau_personal.alwayson.approval_models import ApprovalFailure
from tau_personal.runtime.approval_flow import EffectRefused, current_effect_key
from tau_personal.runtime.tool_registry import ManagedRegistry
from tau_personal.tests.approval_p5_fixture import until
from tau_personal.tests.approval_p6_fixture import rig

pytestmark = pytest.mark.anyio


@pytest.mark.parametrize("kind", ["exception", "timeout", "filter", "refused", "oversize"])
async def test_raw_exception_timeout_filter_failure_and_known_refusal_are_not_retried(
    tmp_path: Path, kind: str
) -> None:
    async def raw(
        tool_call_id: str,
        arguments: Mapping[str, JSONValue],
        signal: ToolCancellationToken | None = None,
        on_update: ToolUpdateCallback | None = None,
    ) -> AgentToolResult:
        if kind == "exception":
            raise RuntimeError("SYNTHETIC_PRIVATE_EFFECT_EXCEPTION")
        if kind == "timeout":
            await asyncio.sleep(10)
        if kind == "refused":
            raise EffectRefused("SYNTHETIC_PRIVATE_NO_EFFECT")
        return AgentToolResult(content=[TextContent(text="SYNTHETIC_PRIVATE_RAW")])

    app = rig(tmp_path, raw=raw)
    first, sibling = app.flow.registry.tools

    def broken(result: AgentToolResult) -> AgentToolResult:
        raise RuntimeError("SYNTHETIC_PRIVATE_FILTER")

    def oversized(result: AgentToolResult) -> AgentToolResult:
        pending_hash = str(
            app.base.store.db.execute("SELECT pending_hash FROM runs WHERE id=1").fetchone()[0]
        )
        overhead = len(
            canonical(
                {
                    "outcome_key": "approval:1:outcome",
                    "run_id": 1,
                    "pending_hash": pending_hash,
                    "code": "succeeded",
                    "safe_result": "",
                }
            ).encode()
        )
        count, rest = divmod(7990 - overhead, 2)
        text = "\n" * count + "x" * rest
        assert len(text.encode()) < 6000
        return AgentToolResult(content=[TextContent(text=text)])

    changed = (
        replace(first, timeout=0.02, filter_result=oversized)
        if kind == "oversize"
        else replace(first, timeout=0.02, filter_result=broken)
        if kind == "filter"
        else replace(first, timeout=0.02)
    )
    app.flow.registry = ManagedRegistry.build([changed, sibling])
    try:
        await app.park()
        await app.answer()
        await app.recorded()
        expected = "refused" if kind == "refused" else "execution_unknown"
        assert app.flow.repo.get(1).status == expected
        assert len(app.calls) == 1 and len(app.base.provider.calls) == 1
        assert app.base.store.db.execute("SELECT COUNT(*) FROM approval_slots").fetchone() == (
            (0 if kind == "refused" else 1),
        )
        entries = await app.base.hosts[0].session.session_entries()
        assert "SYNTHETIC_PRIVATE" not in repr(entries)
    finally:
        await app.close()
    again = rig(tmp_path, FakeProvider([]))
    again.base.worker.start()
    try:
        await until(lambda: again.base.worker._approvals_recovered)
        assert not again.calls and not again.base.provider.calls
    finally:
        await again.close()


@pytest.mark.parametrize("kind", ["cancel", "shutdown"])
async def test_cancellation_during_actual_effect_becomes_unknown_and_drains(
    tmp_path: Path, kind: str
) -> None:
    entered, cleaned = asyncio.Event(), asyncio.Event()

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
            cleaned.set()
        return AgentToolResult()

    app = rig(tmp_path, raw=raw)
    try:
        await app.park()
        await app.answer()
        await asyncio.wait_for(entered.wait(), 3)
        if kind == "cancel":
            app.base.worker.cancel(99)
            await app.recorded()
        else:
            await app.base.worker.aclose()
        assert cleaned.is_set() and len(app.calls) == 1
        assert app.flow.repo.get(1).status == "execution_unknown"
        assert app.base.store.db.execute("SELECT COUNT(*) FROM approval_slots").fetchone() == (1,)
    finally:
        await app.close()
    again = rig(tmp_path, FakeProvider([]))
    again.base.worker.start()
    try:
        await again.recorded()
        assert not again.calls and not again.base.provider.calls
    finally:
        await again.close()


async def test_effect_key_copied_context_cannot_authorize_a_different_task(tmp_path: Path) -> None:
    async def raw(
        tool_call_id: str,
        arguments: Mapping[str, JSONValue],
        signal: ToolCancellationToken | None = None,
        on_update: ToolUpdateCallback | None = None,
    ) -> AgentToolResult:
        key = current_effect_key()

        async def copied() -> None:
            with pytest.raises(ApprovalFailure, match="permission"):
                current_effect_key()

        await copy_context().run(asyncio.create_task, copied())
        assert key == current_effect_key()
        return AgentToolResult()

    app = rig(tmp_path, raw=raw)
    try:
        await app.park()
        await app.answer()
        await app.recorded()
        assert app.flow.repo.get(1).status == "succeeded" and len(app.calls) == 1
    finally:
        await app.close()


@pytest.mark.parametrize("after", [False, True])
async def test_native_append_failure_alignment_never_reexecutes_or_blindly_appends_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, after: bool
) -> None:
    app = rig(tmp_path)
    await app.park()
    native = app.base.store.current_session
    assert native is not None
    actual = app.flow.api_for(native)

    class FailingAPI:
        async def append_entry(self, namespace: str, payload: dict[str, JSONValue]) -> None:
            if after:
                await actual.append_entry(namespace, payload)
            raise RuntimeError("SYNTHETIC_PRIVATE_APPEND")

    monkeypatch.setattr(app.flow, "api_for", lambda native: FailingAPI())
    try:
        await app.answer()
        await until(
            lambda: (
                app.base.store.db.execute(
                    "SELECT phase FROM runs WHERE source='approval'"
                ).fetchone()
                == ("approval_recording_unknown",)
            )
        )
        assert len(app.calls) == 1 and app.flow.repo.get(1).status == "succeeded"
        assert app.base.store.db.execute("SELECT COUNT(*) FROM approval_slots").fetchone() == (1,)
    finally:
        await app.close()
    again = rig(tmp_path, FakeProvider([]))
    again.base.worker.start()
    try:
        if after:
            await again.recorded()
            assert again.base.store.db.execute(
                "SELECT COUNT(*) FROM approval_slots"
            ).fetchone() == (0,)
        else:
            await until(
                lambda: (
                    again.base.store.db.execute(
                        "SELECT phase FROM runs WHERE source='approval'"
                    ).fetchone()
                    == ("approval_recording_unknown",)
                )
            )
        assert not again.calls and not again.base.provider.calls and not again.base.hosts
    finally:
        await again.close()
