"""Explicit SDK-only hard Park bridge. No Answer/Effect/Resume/product enablement in P5."""

from __future__ import annotations

import asyncio
import hashlib
import json
import secrets
import threading
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

from tau_agent.events import ToolExecutionStartEvent
from tau_agent.messages import AssistantMessage, TextContent, ToolResultMessage, UserMessage
from tau_agent.session import JsonlSessionStorage, MessageEntry, SessionEntry, SessionState
from tau_agent.session.tree import path_to_entry
from tau_agent.tools import (
    AgentTool,
    AgentToolResult,
    ToolCancellationToken,
    ToolExecutor,
    ToolUpdateCallback,
)
from tau_agent.types import JSONValue
from tau_coding.extensions import ExtensionAPI
from tau_coding.extensions.api import ExtensionContext
from tau_coding.session import CodingSession
from tau_coding.session_manager import SessionManager, validate_session_id
from tau_personal.alwayson.approval_models import ApprovalFailure, FreezeContext
from tau_personal.alwayson.approvals import ApprovalStore
from tau_personal.alwayson.parking import ParkedOutcome, park, quarantine
from tau_personal.alwayson.store import PlatformStore
from tau_personal.runtime.alwayson_environment import AlwaysOnBinding, require_run
from tau_personal.runtime.tool_registry import ManagedRegistry, ManagedTool

if TYPE_CHECKING:
    from tau_personal.runtime.host import HostSettings

MARKER = "工具调用已挂起等待主人审批；本次未执行。"
REFUSED = "托管调用被安全拒绝；未继续执行或重试。"


@dataclass(slots=True)
class Turn:
    session: CodingSession = field(repr=False)
    binding: AlwaysOnBinding = field(repr=False)
    task: asyncio.Task[object] | None = field(default=None, repr=False)
    run_id: int = 0
    active: bool = True
    native_task: asyncio.Task[object] | None = field(default=None, repr=False)
    call_id: str = ""
    name: str = ""
    claimed: bool = True
    parked: ParkedOutcome | None = None


_CURRENT: ContextVar[ApprovalRuntime | None] = ContextVar(
    "personal-approval-registry", default=None
)
_TURN: ContextVar[Turn | None] = ContextVar("personal-approval-turn", default=None)


@contextmanager
def approval_environment(runtime: ApprovalRuntime | None) -> Iterator[None]:
    token = _CURRENT.set(runtime)
    try:
        yield
    finally:
        _CURRENT.reset(token)


def branch_proof(
    entries: list[SessionEntry], leaf: str | None, value: dict[str, JSONValue]
) -> tuple[str, str]:
    if leaf is None or len(entries) > 4096:
        raise ApprovalFailure("stale")
    path = path_to_entry(entries, leaf)
    if not path or len({entry.id for entry in entries}) != len(entries):
        raise ApprovalFailure("stale")
    anchor = value.get("native_anchor_id")
    if anchor not in {entry.id for entry in path}:
        raise ApprovalFailure("stale")
    calls = [
        (i, call)
        for i, entry in enumerate(path)
        if isinstance(entry, MessageEntry) and isinstance(entry.message, AssistantMessage)
        for call in entry.message.tool_calls
        if call.id == value.get("tool_call_id") and call.name == value.get("tool_name")
    ]
    if len(calls) != 1:
        raise ApprovalFailure("stale")
    index, _ = calls[0]
    if not any(
        isinstance(entry, MessageEntry) and isinstance(entry.message, UserMessage)
        for entry in path[:index]
    ):
        raise ApprovalFailure("stale")
    if any(
        isinstance(entry, MessageEntry) and isinstance(entry.message, UserMessage)
        for entry in path[index + 1 :]
    ):
        raise ApprovalFailure("stale")
    results = [
        entry.message
        for entry in path[index + 1 :]
        if isinstance(entry, MessageEntry)
        and isinstance(entry.message, ToolResultMessage)
        and entry.message.tool_call_id == value.get("tool_call_id")
    ]
    if len(results) != 1:
        raise ApprovalFailure("stale")
    body = json.dumps(
        [entry.model_dump(mode="json") for entry in entries],
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    ).encode()
    if len(body) > 4 * 1024 * 1024:
        raise ApprovalFailure("stale")
    return leaf, hashlib.sha256(body).hexdigest()


class ApprovalRuntime:
    answer_commands = False

    def __init__(
        self,
        store: PlatformStore,
        registry: ManagedRegistry,
        settings: HostSettings,
        *,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self.store, self.registry, self.settings = store, registry, settings
        self.now = now
        self.repo = ApprovalStore(store, registry.identities)
        self.active = True
        self._apis: list[ExtensionAPI] = []
        self.validate_settings(settings)
        self.check_start(store)

    def validate_settings(self, settings: HostSettings) -> None:
        if (
            settings != self.settings
            or not settings.alwayson_enabled
            or settings.auto_compact_enabled
            or settings.extensions_enabled
            or settings.extension_paths
            or settings.project_extensions_enabled
            or settings.skills_enabled
            or settings.trust_project
            or settings.cwd.resolve()
            != (self.store._requested_scope.workspace if self.store._requested_scope else None)
            or settings.health_mode
            and any(not tool.read_only for tool in self.registry.tools)
        ):
            raise ApprovalFailure("contract")

    def check_start(self, store: PlatformStore) -> None:
        if not self.active or store is not self.store or store.approval_access != "inspect":
            raise ApprovalFailure("scope")
        self.repo.validate_inventory()
        if any(self.repo.policy(tool.name).revision == 0 for tool in self.registry.tools):
            raise ApprovalFailure("contract")  # new managed capabilities require explicit policy
        if store.db.execute("SELECT 1 FROM approval_executions LIMIT 1").fetchone():
            raise ApprovalFailure("not_ready")
        if store.db.execute(
            "SELECT 1 FROM runs WHERE status IN "
            "('approved_queued','executing_approved','execution_unknown') LIMIT 1"
        ).fetchone():
            raise ApprovalFailure("not_ready")

    @contextmanager
    def turn(self, session: CodingSession, binding: AlwaysOnBinding) -> Iterator[Turn]:
        lease = require_run(binding)
        if (
            not self.active
            or binding.store is not self.store
            or binding.thread != threading.get_ident()
            or lease.task is not asyncio.current_task()
        ):
            raise ApprovalFailure("scope")
        turn = Turn(session, binding, asyncio.current_task(), lease.run_id)
        token = _TURN.set(turn)
        try:
            yield turn
        finally:
            turn.active = False
            _TURN.reset(token)

    def api_for(self, native_id: str) -> ExtensionAPI:
        for api in reversed(self._apis):
            try:
                if api.context.session_id == native_id:
                    return api
            except Exception:
                continue
        raise ApprovalFailure("stale")

    def setup(self, api: ExtensionAPI) -> None:
        kept: list[ExtensionAPI] = []
        for old in self._apis:
            try:
                _ = old.name  # public generation-bound liveness check
                kept.append(old)
            except Exception:
                continue
        self._apis = [*kept, api]

        def started(event: object, context: ExtensionContext) -> None:
            del context
            turn = _TURN.get()
            if isinstance(event, ToolExecutionStartEvent) and turn is not None and turn.active:
                turn.native_task = asyncio.current_task()
                turn.call_id, turn.name, turn.claimed = event.tool_call_id, event.tool_name, False

        api.on("tool_execution_start", started)
        for descriptor in self.registry.tools:
            api.register_tool(
                AgentTool(
                    name=descriptor.name,
                    label=descriptor.label,
                    description="显式登记的受控工具；可能需要主人审批。",
                    parameters=descriptor.parameters,
                    execute_fn=self._executor(api, descriptor),
                    execution_mode="sequential",
                )
            )

    def _executor(self, api: ExtensionAPI, descriptor: ManagedTool) -> ToolExecutor:
        async def execute(
            tool_call_id: str,
            arguments: Mapping[str, JSONValue],
            signal: ToolCancellationToken | None = None,
            on_update: ToolUpdateCallback | None = None,
        ) -> AgentToolResult:
            call_id = tool_call_id
            turn = _TURN.get()
            try:
                if (
                    turn is None
                    or not turn.active
                    or turn.claimed
                    or turn.parked is not None
                    or turn.native_task is not asyncio.current_task()
                    or turn.call_id != call_id
                    or turn.name != descriptor.name
                    or not turn.session.is_running
                    or api.context.session_id != turn.session.session_id
                    or turn.task is None
                    or turn.task.cancelling()
                    or not self.active
                ):
                    raise ApprovalFailure("scope")
                turn.claimed = True
                lease = require_run(turn.binding)
                if lease.task is not turn.task or (signal is not None and signal.is_cancelled()):
                    raise ApprovalFailure("scope")
                copied = descriptor.arguments(arguments)
                policy = self.repo.policy(descriptor.name)
                if policy.revision == 0:
                    raise ApprovalFailure("contract")
                if policy.mode == "deny":
                    return AgentToolResult(content=[TextContent(text=REFUSED)])
                if policy.mode == "allow":
                    async with asyncio.timeout(descriptor.timeout):
                        result = await descriptor.executor(call_id, copied, signal, None)
                    safe = descriptor.filter_result(result)
                    if len(json.dumps(safe.model_dump(mode="json"), ensure_ascii=False)) > 8000:
                        raise ApprovalFailure("contract")
                    return safe
                native_id, anchor = turn.session.session_id, turn.session.state.active_leaf_id
                if native_id is None or anchor is None or lease.route is None:
                    raise ApprovalFailure("stale")
                now = self.now().isoformat(timespec="microseconds")
                expires = (datetime.fromisoformat(now) + timedelta(hours=72)).isoformat(
                    timespec="microseconds"
                )
                context = FreezeContext(
                    lease.run_id,
                    lease.route,
                    self.store.db.execute(
                        "SELECT session_mode FROM runs WHERE id=?", (lease.run_id,)
                    ).fetchone()[0],
                    native_id,
                    anchor,
                    descriptor.name,
                    call_id,
                    descriptor.identity.schema_hash,
                    descriptor.revision,
                    policy.revision,
                    now,
                    expires,
                    secrets.token_hex(16),
                )
                turn.parked = park(
                    self.repo,
                    context,
                    copied,
                    descriptor.summary(copied),
                    now=now,
                    answer_commands=self.answer_commands,
                )
                turn.active = False  # immediately revoke every copied reference to this turn
                turn.session.cancel()
                return AgentToolResult(content=[TextContent(text=MARKER)])
            except asyncio.CancelledError:
                raise
            except Exception:
                if turn is not None:
                    try:
                        turn.session.cancel()
                    except Exception:
                        task = asyncio.current_task()
                        if task is not None:
                            task.cancel()
                return AgentToolResult(content=[TextContent(text=REFUSED)])

        return execute

    def outcome(self, run_id: int | None) -> ParkedOutcome | None:
        row = self.store.db.execute(
            "SELECT r.id,r.status,a.ready_at FROM runs r "
            "JOIN approval_requests a ON a.run_id=r.id WHERE r.id=?",
            (run_id,),
        ).fetchone()
        return ParkedOutcome(int(row[0]), row[2] is not None, str(row[1])) if row else None

    async def settle_drained(self, turn: Turn) -> ParkedOutcome | None:
        task = asyncio.create_task(self.settle(turn), name="personal-park-settle")
        cancelled = False
        while not task.done():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                cancelled = True
        outcome = task.result()
        if cancelled and outcome is None:
            raise asyncio.CancelledError
        return outcome

    async def settle(self, turn: Turn) -> ParkedOutcome | None:
        persisted = self.outcome(turn.run_id)
        if persisted is None:
            return None
        run_id = persisted.run_id
        try:
            if turn.session.is_running:
                raise ApprovalFailure("stale")
            value = self.repo.verify(run_id)
            entries = list(await turn.session.session_entries())
            anchor, digest = branch_proof(entries, turn.session.state.active_leaf_id, value)
            current = self.repo.get(run_id)
            if not current.ready:
                current = self.repo.ready(
                    run_id,
                    expected_version=current.version,
                    anchor=anchor,
                    branch_hash=digest,
                    now=self.now().isoformat(timespec="microseconds"),
                )
            return ParkedOutcome(run_id, current.ready, current.status)
        except Exception:
            return quarantine(self.repo, run_id)

    async def recover(self) -> None:
        manager = SessionManager(self.settings.tau_paths)
        rows = self.store.db.execute(
            "SELECT a.run_id,r.native_session_id,a.ready_at,a.settled_native_anchor,"
            "a.settled_branch_hash FROM approval_requests a JOIN runs r ON r.id=a.run_id "
            "WHERE r.status='parked'"
        ).fetchall()
        for run_id, native_id, ready_at, old_anchor, old_hash in rows:
            try:
                validate_session_id(str(native_id))
                value = self.repo.verify(int(run_id))
                record = manager.get_session(str(native_id), cwd=self.settings.cwd)
                expected = (
                    self.settings.tau_paths.project_session_dir(self.settings.cwd)
                    / f"{native_id}.jsonl"
                )
                if (
                    record is None
                    or record.cwd.resolve() != self.settings.cwd.resolve()
                    or record.path.is_symlink()
                    or record.path.resolve() != expected.resolve()
                    or not record.path.is_file()
                    or record.path.stat().st_size > 4 * 1024 * 1024
                ):
                    raise ApprovalFailure("stale")
                entries = await JsonlSessionStorage(record.path).read_all()
                state = SessionState.from_entries(entries)
                anchor, digest = branch_proof(entries, state.active_leaf_id, value)
                if ready_at is not None and (anchor, digest) != (old_anchor, old_hash):
                    raise ApprovalFailure("stale")
                if ready_at is None or str(value["expires_at"]) <= self.now().isoformat(
                    timespec="microseconds"
                ):
                    row = self.repo.get(int(run_id))
                    self.repo.ready(
                        int(run_id),
                        expected_version=row.version,
                        anchor=anchor,
                        branch_hash=digest,
                        now=self.now().isoformat(timespec="microseconds"),
                    )
            except Exception:
                quarantine(self.repo, int(run_id))


def setup(api: ExtensionAPI) -> None:
    runtime = _CURRENT.get()
    if runtime is None:
        raise ApprovalFailure("not_ready")
    runtime.setup(api)
