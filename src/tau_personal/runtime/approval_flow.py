"""P6 SDK flow: zero-model direct effect and durable public Native result append."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, cast

from tau_agent.messages import TextContent
from tau_agent.session import CustomEntry, JsonlSessionStorage, SessionEntry, SessionState
from tau_agent.tools import AgentToolResult
from tau_agent.types import JSONValue
from tau_coding.session_manager import SessionManager, validate_session_id
from tau_personal.alwayson.approval_models import ApprovalFailure
from tau_personal.alwayson.approval_outcomes import Outcomes
from tau_personal.alwayson.approval_outcomes import checkpoint as checkpoint
from tau_personal.alwayson.models import Route, SessionMode
from tau_personal.alwayson.parking import ParkedOutcome, quarantine
from tau_personal.alwayson.store import PlatformStore
from tau_personal.runtime.approvals_runtime import ApprovalRuntime, Turn, branch_proof
from tau_personal.runtime.tool_registry import ManagedTool

if TYPE_CHECKING:
    from tau_personal.runtime.host import CodingSessionHost

Loader = Callable[[Route, SessionMode, str], Awaitable["CodingSessionHost"]]


class EffectRefused(Exception):
    """Audited executor guarantees no effect occurred; no exception body is published."""


@dataclass(slots=True)
class ExecutionPermit:
    run_id: int
    tool_name: str
    call_id: str
    pending_hash: str
    effect_key: str
    task: asyncio.Task[object] | None = field(repr=False)
    active: bool = True
    consumed: bool = False


_EFFECT: ContextVar[ExecutionPermit | None] = ContextVar("personal-approval-effect", default=None)


def current_effect_key() -> str:
    permit = _EFFECT.get()
    if permit is None or not permit.active or permit.task is not asyncio.current_task():
        raise ApprovalFailure("permission")
    return permit.effect_key  # optional audited business idempotence; never injected into args


class ApprovalFlow(ApprovalRuntime):
    answer_commands = True

    @property
    def outcomes(self) -> Outcomes:
        return Outcomes(self.repo)

    def stamp(self) -> str:
        return self.now().isoformat(timespec="microseconds")

    def check_start(self, store: PlatformStore) -> None:
        if not self.active or store is not self.store or store.approval_access != "inspect":
            raise ApprovalFailure("scope")
        self.repo.validate_inventory()
        if any(self.repo.policy(tool.name).revision == 0 for tool in self.registry.tools):
            raise ApprovalFailure("contract")
        if store.db.execute(
            "SELECT 1 FROM approval_executions x JOIN runs r ON r.id=x.run_id "
            "WHERE x.pending_hash!=r.pending_hash OR x.executor_revision IS NULL "
            "OR (x.ended_at IS NULL AND r.status!='executing_approved') LIMIT 1"
        ).fetchone():
            raise ApprovalFailure("tampered")

    async def native_entries(self, run_id: int) -> list[SessionEntry]:
        value = self.repo.verify(run_id)
        native = str(value["native_session_id"])
        validate_session_id(native)
        manager = SessionManager(self.settings.tau_paths)
        record = manager.get_session(native, cwd=self.settings.cwd)
        expected = (
            self.settings.tau_paths.project_session_dir(self.settings.cwd) / f"{native}.jsonl"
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
        return await JsonlSessionStorage(record.path).read_all()

    async def read_original(self, run_id: int) -> tuple[list[SessionEntry], str, str]:
        entries = await self.native_entries(run_id)
        row = self.store.db.execute(
            "SELECT settled_native_anchor,settled_branch_hash FROM approval_requests "
            "WHERE run_id=? AND ready_at IS NOT NULL",
            (run_id,),
        ).fetchone()
        if row is None:
            raise ApprovalFailure("not_ready")
        return entries, str(row[0]), str(row[1])

    async def verify_original(self, run_id: int) -> None:
        entries, anchor, digest = await self.read_original(run_id)
        if branch_proof(
            entries, SessionState.from_entries(entries).active_leaf_id, self.repo.verify(run_id)
        ) != (anchor, digest):
            raise ApprovalFailure("stale")

    async def settle(self, turn: Turn) -> ParkedOutcome | None:
        current = self.outcome(turn.run_id)
        if current is None:
            return None
        try:
            if turn.session.is_running:
                raise ApprovalFailure("not_ready")
            value = self.repo.verify(turn.run_id)
            entries = list(await turn.session.session_entries())
            anchor, digest = branch_proof(entries, turn.session.state.active_leaf_id, value)
            with self.store._atomic():
                effective = self.repo._clock(self.stamp())
                row = self.repo.get(turn.run_id)
                if effective >= row.expires_at and row.status in {"parked", "approved_queued"}:
                    self.outcomes.outcome(turn.run_id, "expired", effective)
                if not row.ready:
                    self.store.db.execute(
                        "UPDATE approval_requests SET ready_at=?,settled_native_anchor=?,"
                        "settled_branch_hash=? WHERE run_id=? AND ready_at IS NULL",
                        (effective, anchor, digest, turn.run_id),
                    )
                    self.store.db.execute(
                        "UPDATE runs SET version=version+1 WHERE id=?", (turn.run_id,)
                    )
            return self.outcome(turn.run_id)
        except Exception:
            quarantine(self.repo, turn.run_id)
            return self.outcome(turn.run_id)

    async def recover(self) -> None:
        self.outcomes.recover_started(self.stamp())
        await super().recover()  # only genuinely parked requests; never effect replay
        for (run_id,) in self.store.db.execute(
            "SELECT run_id FROM approval_requests WHERE ready_at IS NULL"
        ).fetchall():
            try:
                entries = await self.native_entries(int(run_id))
                anchor, digest = branch_proof(
                    entries,
                    SessionState.from_entries(entries).active_leaf_id,
                    self.repo.verify(int(run_id)),
                )
                with self.store._atomic():
                    self.store.db.execute(
                        "UPDATE approval_requests SET ready_at=?,settled_native_anchor=?,"
                        "settled_branch_hash=? WHERE run_id=? AND ready_at IS NULL",
                        (self.stamp(), anchor, digest, run_id),
                    )
                    self.store.db.execute("UPDATE runs SET version=version+1 WHERE id=?", (run_id,))
            except Exception:
                pass  # cannot prove old Native settlement: retain slot, no retry/effect
        with self.store._atomic():
            # Generic event recovery explicitly excludes approval child runs/events.
            self.store.db.execute(
                "UPDATE runs SET phase='approval_appending' WHERE source='approval' "
                "AND phase='approval_recording_unknown'"
            )
        self.outcomes.sweep(self.stamp())

    def has_work(self) -> bool:
        return self.active and self.outcomes.pending() is not None

    async def step(self, load: Loader) -> None:
        pending = self.outcomes.pending()
        if pending is None or not self.active:
            return
        kind, ident = pending
        if kind == "effect":
            await self._effect(ident, load)
        else:
            await self._record(ident, load)

    async def _invoke(
        self, descriptor: ManagedTool, permit: ExecutionPermit, args: dict[str, JSONValue]
    ) -> AgentToolResult:
        row = self.store.db.execute(
            "SELECT status,pending_hash FROM runs WHERE id=?", (permit.run_id,)
        ).fetchone()
        if (
            not permit.active
            or permit.consumed
            or permit.task is None
            or permit.task.cancelling()
            or permit.task is not asyncio.current_task()
            or _EFFECT.get() is not permit
            or permit.tool_name != descriptor.name
            or row != ("executing_approved", permit.pending_hash)
        ):
            raise ApprovalFailure("permission")
        permit.consumed = True
        async with asyncio.timeout(descriptor.timeout):
            return await descriptor.executor(permit.call_id, args, None, None)

    async def _effect(self, run_id: int, load: Loader) -> None:
        try:
            await self.verify_original(run_id)
            value = self.repo.verify(run_id)
            route = self.outcomes.route(run_id)
            host = await load(
                route, cast(SessionMode, value["mode"]), str(value["native_session_id"])
            )
            if (
                host.approvals is not self
                or host.session.session_id != value["native_session_id"]
                or host.session.is_running
                or host.session.resource_diagnostics
            ):
                raise ApprovalFailure("contract")
            await self.verify_original(run_id)  # prepare/adopt must not silently move the branch
            descriptor = self.registry.tool(str(value["tool_name"]))
            if (
                descriptor.revision != value["executor_revision"]
                or descriptor.identity.schema_hash != value["tool_schema_hash"]
                or not any(
                    tool.name == descriptor.name and tool.parameters == descriptor.parameters
                    for tool in host.session.tools
                )
            ):
                raise ApprovalFailure("stale")
            arguments = value["args"]
            if not isinstance(arguments, dict):
                raise ApprovalFailure("tampered")
            args = descriptor.arguments(arguments)
            attempt = self.outcomes.claim_effect(run_id, self.stamp())
            if attempt is None:
                return
            pending_hash = str(
                self.store.db.execute(
                    "SELECT pending_hash FROM runs WHERE id=?", (run_id,)
                ).fetchone()[0]
            )
            permit = ExecutionPermit(
                run_id,
                descriptor.name,
                str(value["tool_call_id"]),
                pending_hash,
                f"approval:{run_id}:{pending_hash}:{attempt}",
                asyncio.current_task(),
            )
            token = _EFFECT.set(permit)
            code, safe = "execution_unknown", ""
            try:
                raw = await self._invoke(descriptor, permit, args)
                result = descriptor.filter_result(raw)
                if any(not isinstance(item, TextContent) for item in result.content):
                    raise ApprovalFailure("contract")
                safe = "\n".join(
                    item.text for item in result.content if isinstance(item, TextContent)
                )
                if len(safe.encode()) > 6000:
                    raise ApprovalFailure("capacity")
                code = "succeeded"
            except EffectRefused:
                code, safe = "refused", ""
            except (Exception, asyncio.CancelledError):
                code, safe = "execution_unknown", ""
            finally:
                permit.active = False
                _EFFECT.reset(token)
            with self.store._atomic():
                self.outcomes.outcome(run_id, code, self.stamp(), safe)
            checkpoint("outcome_committed")
        except (Exception, asyncio.CancelledError) as error:
            with self.store._atomic():
                started = self.store.db.execute(
                    "SELECT ended_at FROM approval_executions WHERE run_id=?", (run_id,)
                ).fetchone()
                if isinstance(error, asyncio.CancelledError) and started is None:
                    return  # unstarted approval remains queued across grace=0 shutdown
                self.outcomes.outcome(
                    run_id, "execution_unknown" if started else "stale", self.stamp()
                )

    async def _record(self, event_id: int, load: Loader) -> None:
        child, parent, payload = self.outcomes.begin_record(event_id, self.stamp())
        try:
            entries, anchor, digest = await self.read_original(parent)
            matches = [
                entry
                for entry in entries
                if isinstance(entry, CustomEntry)
                and entry.namespace == "approval_result"
                and entry.data.get("outcome_key") == payload.get("outcome_key")
            ]
            if matches:
                if (
                    len(matches) != 1
                    or matches[0].data != payload
                    or matches[0].parent_id != anchor
                    or SessionState.from_entries(entries).active_leaf_id != matches[0].id
                ):
                    raise ApprovalFailure("tampered")
                before = [entry for entry in entries if entry.id != matches[0].id]
                if branch_proof(before, anchor, self.repo.verify(parent)) != (anchor, digest):
                    raise ApprovalFailure("stale")
            else:
                phase = self.store.db.execute(
                    "SELECT phase FROM runs WHERE id=?", (child,)
                ).fetchone()[0]
                if phase != "approval_recording":
                    raise ApprovalFailure(
                        "unresolved"
                    )  # append began/unknown: read-only alignment only
                await self.verify_original(parent)
                value = self.repo.verify(parent)
                host = await load(
                    self.outcomes.route(parent),
                    cast(SessionMode, value["mode"]),
                    str(value["native_session_id"]),
                )
                if (
                    host.approvals is not self
                    or host.session.session_id != value["native_session_id"]
                    or host.session.is_running
                ):
                    raise ApprovalFailure("scope")
                await self.verify_original(parent)
                with self.store._atomic():
                    changed = self.store.db.execute(
                        "UPDATE runs SET phase='approval_appending' WHERE id=? "
                        "AND phase='approval_recording'",
                        (child,),
                    ).rowcount
                    if changed != 1:
                        raise ApprovalFailure("conflict")
                checkpoint("append_intent")
                append = asyncio.create_task(
                    self.api_for(str(value["native_session_id"])).append_entry(
                        "approval_result", payload
                    ),
                    name="personal-approval-append",
                )
                while not append.done():
                    try:
                        await asyncio.shield(append)
                    except asyncio.CancelledError:
                        continue  # drain public Native persistence before platform/Host closure
                append.result()
                checkpoint("native_appended")
                actual = list(await host.session.session_entries())
                own = [
                    entry
                    for entry in actual
                    if isinstance(entry, CustomEntry)
                    and entry.namespace == "approval_result"
                    and entry.data == payload
                ]
                if (
                    len(own) != 1
                    or own[0].parent_id != anchor
                    or host.session.state.active_leaf_id != own[0].id
                ):
                    raise ApprovalFailure("stale")
                before = [entry for entry in actual if entry.id != own[0].id]
                if branch_proof(before, anchor, self.repo.verify(parent)) != (anchor, digest):
                    raise ApprovalFailure("stale")
            self.outcomes.recorded(
                child,
                parent,
                event_id,
                self.stamp(),
                unknown=payload.get("code") == "execution_unknown",
            )
        except (Exception, asyncio.CancelledError):
            self.outcomes.recording_unknown(child, parent)
