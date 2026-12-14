"""Metadata privacy, closed-mode startup and not-ready product config acceptance."""

from __future__ import annotations

import asyncio
import sqlite3
from pathlib import Path

import httpx
import pytest

from tau_ai.fake import FakeProvider
from tau_personal.alwayson.approval_guards import require_disabled_safe
from tau_personal.alwayson.approval_models import ApprovalFailure
from tau_personal.alwayson.approvals import ApprovalStore
from tau_personal.alwayson.models import ServiceScope
from tau_personal.alwayson.store import PlatformStore
from tau_personal.application.config import ConfigError, load_config
from tau_personal.application.dispatcher import Dispatcher
from tau_personal.channels.telegram.app import Application
from tau_personal.channels.telegram.client import TelegramClient
from tau_personal.runtime.diagnostics import Reason, SafeFailure
from tau_personal.runtime.host import HostSettings, RunResult
from tau_personal.runtime.timers import TimerLoop
from tau_personal.runtime.waiting import cancel_waiting, format_waiting_text, list_waiting
from tau_personal.runtime.worker import Worker
from tau_personal.tests.approval_p4_fixture import (
    BINDING,
    T0,
    TOOL,
    actor,
    encode,
    opened,
    reserve_ready,
)
from tau_personal.tests.platform_v1_fixture import dump
from tau_personal.tests.service_p3_fixture import answer


def test_model_and_owner_waiting_select_no_raw_args_results_or_outbox_bodies(
    tmp_path: Path,
) -> None:
    state = opened(tmp_path / "state.db")
    try:
        repo, ctx = reserve_ready(state)
        owner = actor(ctx.route)
        owner_row = repo.waiting(ctx.route, actor=owner)[0]
        assert owner_row.code is not None and owner_row.summary == "合成效果摘要"
        state.queue("synthetic-private", "SYNTHETIC_PRIVATE_HEALTH_RESULT")
        forbidden = {
            ("runs", "pending_call"),
            ("runs", "pending_hash"),
            ("outbox", "text"),
            ("approval_executions", "safe_result"),
        }
        model_only = {
            ("approval_requests", "code"),
            ("approval_requests", "safe_summary"),
            ("approval_requests", "safe_label"),
        }
        blocked_reads: list[tuple[str, str]] = []

        def authorizer(
            action: int,
            table: str | None,
            column: str | None,
            database: str | None,
            trigger: str | None,
        ) -> int:
            del database, trigger
            pair = (table or "", column or "")
            if action == sqlite3.SQLITE_READ and pair in forbidden | model_only:
                blocked_reads.append(pair)
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK

        state.db.set_authorizer(authorizer)
        model_rows = repo.waiting(ctx.route)
        assert model_rows[0].code is None and model_rows[0].summary is None
        result = format_waiting_text(list_waiting(state, route=ctx.route), "UTC")
        assert f"r{ctx.run_id}" in result and "SYNTHETIC_RAW_ARGS" not in result
        assert owner_row.code not in result and "合成效果摘要" not in result
        assert "SYNTHETIC_PRIVATE_HEALTH" not in result and blocked_reads == []
        # Closed-mode decision is metadata-only too, but refuses while slot/result is unresolved.
        with pytest.raises(ApprovalFailure, match="unresolved"):
            require_disabled_safe(state.db)
        assert blocked_reads == []
        model_only.clear()
        assert repo.waiting(ctx.route, actor=owner)[0].summary == owner_row.summary
        assert blocked_reads == []
    finally:
        state.db.set_authorizer(None)
        state.aclose()


def test_r_waiting_is_route_filtered_and_model_cannot_cancel_owner_approval(tmp_path: Path) -> None:
    state = opened(tmp_path / "state.db")
    try:
        state.register_instance("web:local", "web", "synthetic", encode_delivery=encode)
        other = state.conversation("web:local", "peer", "target")
        repo, ctx = reserve_ready(state, other)
        assert repo.waiting(state.default_route) == []
        assert list_waiting(state) == []
        assert "尚不支持" in cancel_waiting(state, f"r{ctx.run_id}", route=other)
        assert repo.get(ctx.run_id).status == "parked"
        with pytest.raises(ApprovalFailure, match="permission"):
            repo.waiting(other, actor=actor(state.default_route))
    finally:
        state.aclose()


@pytest.mark.parametrize(
    "status",
    [
        "parked",
        "approved_queued",
        "executing_approved",
        "execution_unknown",
        "denied",
        "expired",
        "cancelled",
        "tampered",
        "stale",
    ],
)
def test_disabled_startup_refuses_all_unsettled_slots_without_rewriting_data(
    tmp_path: Path, status: str
) -> None:
    path = tmp_path / "state.db"
    state = opened(path)
    _, ctx = reserve_ready(state)
    state.db.execute("UPDATE runs SET status=? WHERE id=?", (status, ctx.run_id))
    state.aclose()
    before = dump(path)
    with pytest.raises(ApprovalFailure, match="unresolved"):
        opened(path, inspect=False)
    assert dump(path) == before
    opened(path).aclose()  # trusted inspection remains possible; does not resolve/re-execute


def test_rule_only_disabled_store_remains_usable_but_cannot_enable_partial_mutation(
    tmp_path: Path,
) -> None:
    path = tmp_path / "state.db"
    state = opened(path)
    ApprovalStore(state, [TOOL]).set_rule(TOOL.name, "ask", expected_revision=0, now=T0)
    state.aclose()
    state = opened(path, inspect=False)
    try:
        require_disabled_safe(state.db)
        with pytest.raises(ApprovalFailure, match="not_ready"):
            ApprovalStore(state, [TOOL]).set_rule(TOOL.name, "allow", expected_revision=1, now=T0)
        assert state.db.execute("SELECT mode FROM approvals").fetchone() == ("ask",)
    finally:
        state.aclose()


@pytest.mark.anyio
@pytest.mark.parametrize("pending", [False, True])
async def test_inspection_handle_cannot_drive_worker_dispatcher_or_timers(
    tmp_path: Path, pending: bool
) -> None:
    state = opened(tmp_path / "state.db")
    if pending:
        reserve_ready(state)
    calls: list[str] = []

    async def query(kind: str, text: str) -> RunResult:
        calls.append(kind + text)
        return RunResult(True, "must not run")

    worker = Worker(state, None, query=query)
    try:
        with pytest.raises(SafeFailure) as caught:
            worker.start()
        assert caught.value.diagnostic.reason == Reason.APPROVAL_NOT_READY
        assert worker.runner is None and not calls
        with pytest.raises(ApprovalFailure, match="not_ready"):
            Dispatcher(state, [])
        loop = TimerLoop(state, on_event_queued=lambda: calls.append("timer"))
        with pytest.raises(SafeFailure) as timer_error:
            loop.step()
        assert timer_error.value.diagnostic.reason == Reason.APPROVAL_NOT_READY
        assert not calls
    finally:
        await worker.aclose()
        state.aclose()


def test_implicit_scope_cannot_manage_rules_even_with_inspection_access(tmp_path: Path) -> None:
    state = PlatformStore(
        tmp_path / "state.db", binding=BINDING, encode_delivery=encode, approval_access="inspect"
    )
    try:
        with pytest.raises(ApprovalFailure, match="scope"):
            ApprovalStore(state, [TOOL]).set_rule(TOOL.name, "ask", expected_revision=0, now=T0)
    finally:
        state.aclose()


@pytest.mark.parametrize("setting", ["true", '"yes"', "1", "false"])
def test_explicit_config_true_is_not_ready_false_compatible_and_types_strict(
    tmp_path: Path, setting: str
) -> None:
    work = tmp_path / "work"
    work.mkdir()
    config = tmp_path / "synthetic.toml"
    config.write_text(
        """[telegram]
token="123:SYNTHETIC_TOKEN"
user_id=7
chat_id=7
[model]
api_key="SYNTHETIC_SECRET"
name="fake"
base_url="https://model.invalid/v1"
context_window_tokens=1000000
[runtime]
profile="coding"
cwd="work"
data_dir="state"
approvals_enabled="""
        + setting
    )
    if setting == "false":
        assert not load_config(config).host.alwayson_enabled
    else:
        with pytest.raises(ConfigError) as caught:
            load_config(config)
        assert caught.value.diagnostic.field == "runtime.approvals_enabled"
        assert caught.value.diagnostic.reason == (
            Reason.APPROVAL_NOT_READY if setting == "true" else Reason.INVALID
        )
        assert "SYNTHETIC" not in str(caught.value)
    assert not (tmp_path / "state").exists()


@pytest.mark.anyio
@pytest.mark.parametrize("pending", [False, True])
async def test_default_frontend_ignores_rules_but_refuses_unresolved_before_worker(
    tmp_path: Path,
    pending: bool,
) -> None:
    work = tmp_path / "work"
    work.mkdir()
    root = tmp_path / "state"
    state = PlatformStore(
        root / "telegram.sqlite3",
        binding=(123, 7, 7, str(work)),
        encode_delivery=encode,
        scope=ServiceScope("synthetic-owner", work),
        approval_access="inspect",
    )
    if pending:
        reserve_ready(state)
    else:
        ApprovalStore(state, [TOOL]).set_rule(TOOL.name, "ask", expected_revision=0, now=T0)
    state.aclose()

    def handle(request: httpx.Request) -> httpx.Response:
        result = (
            {"id": 123, "username": "test_bot", "is_bot": True}
            if request.url.path.endswith("getMe")
            else {"url": ""}
        )
        return httpx.Response(200, json={"ok": True, "result": result})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        provider = FakeProvider([[answer("synthetic ordinary reply")]])
        app = Application(
            HostSettings(work, root, "fake", 1_000_000),
            provider,
            TelegramClient("123:SYNTHETIC_TOKEN", client=client),
            user_id=7,
            chat_id=7,
        )
        try:
            if pending:
                with pytest.raises(SafeFailure) as caught:
                    await app.start()
                assert caught.value.diagnostic.reason == Reason.APPROVAL_PENDING
                assert app.worker is None and app.store is None
            else:
                await app.start()
                assert app.worker is not None and app.worker.host is None
                assert not app.service.multichannel and app.alwayson is None
                assert app.store is not None

                def no_rule_reads(
                    action: int,
                    table: str | None,
                    column: str | None,
                    database: str | None,
                    trigger: str | None,
                ) -> int:
                    del column, database, trigger
                    return (
                        sqlite3.SQLITE_DENY
                        if action == sqlite3.SQLITE_READ and table == "approvals"
                        else sqlite3.SQLITE_OK
                    )

                app.store.db.set_authorizer(no_rule_reads)
                await app.handle(
                    {
                        "update_id": 1,
                        "message": {
                            "message_id": 1,
                            "date": app.started_at,
                            "from": {"id": 7, "is_bot": False},
                            "chat": {"id": 7, "type": "private"},
                            "text": "synthetic ordinary request",
                        },
                    }
                )
                await asyncio.wait_for(app.worker.queue.join(), 2)
                app.store.db.set_authorizer(None)
                assert len(provider.calls) == 1
                tools = {tool.name for tool in provider.calls[0][3]}
                assert {"bash", "write", "edit"} <= tools
                assert not any("approval" in name for name in tools)
            if pending:
                assert not provider.calls and not (root / "tau" / "sessions").exists()
        finally:
            await app.aclose()
