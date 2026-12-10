"""V3 storage foundation on the borrowed platform connection; no Native/Provider/effects.

Mutation requires explicit inspect access in P4. These primitives are not a product
Park/Answer/Effect flow: caller-owned transactions will add cards/events/Native proof
in P5/P6. Slots deliberately remain held until that durable result protocol exists.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Callable, Sequence
from dataclasses import asdict
from datetime import datetime, timedelta
from typing import Literal, cast

from tau_agent.types import JSONValue
from tau_personal.alwayson.approval_freeze import (
    freeze_call,
    short_code,
    text,
    valid_code,
    verify_frozen,
)
from tau_personal.alwayson.approval_models import (
    ApprovalActor,
    ApprovalFailure,
    ApprovalRow,
    DeadlineAction,
    Decision,
    FreezeContext,
    FrozenCall,
    PolicyMode,
    Rule,
    ToolIdentity,
)
from tau_personal.alwayson.models import Route, SessionMode
from tau_personal.alwayson.store import PlatformStore
from tau_personal.alwayson.validation import utc_stamp


class ApprovalStore:
    def __init__(self, store: PlatformStore, contracts: Sequence[ToolIdentity] = ()) -> None:
        self.store, self.db = store, store.db
        self.contracts = {item.name: item for item in contracts}
        if len(self.contracts) != len(contracts):
            raise ApprovalFailure("contract")
        for item in contracts:
            if (
                not re.fullmatch(r"[a-zA-Z_][a-zA-Z_0-9]{0,99}", item.name)
                or item.name in {"bash", "write", "edit", "mcp"}
                or not re.fullmatch(r"[0-9a-f]{64}", item.schema_hash)
            ):
                raise ApprovalFailure("contract")
            text(item.revision)
            text(item.label, 80)

    def _scope(self, *, mutate: bool = True) -> str:
        if self.store._requested_scope is None:
            raise ApprovalFailure("scope")
        if mutate and self.store.approval_access != "inspect":
            raise ApprovalFailure("not_ready")
        return self.store.default_route.scope_id

    def _clock(self, now: str) -> str:
        try:
            utc_stamp(now)
        except ValueError:
            raise ApprovalFailure("clock") from None
        row = self.db.execute("SELECT value FROM meta WHERE key='approval_clock'").fetchone()
        if row:
            try:
                utc_stamp(str(row[0]))
            except ValueError:
                raise ApprovalFailure("clock") from None
        effective = max(now, str(row[0])) if row else now
        self.db.execute("INSERT OR REPLACE INTO meta VALUES('approval_clock',?)", (effective,))
        return effective

    def policy(self, tool: str) -> Rule:
        scope = self._scope(mutate=False)
        if tool not in self.contracts:
            raise ApprovalFailure("contract")
        row = self.db.execute(
            "SELECT mode,revision FROM approvals WHERE scope_id=? AND tool_name=?", (scope, tool)
        ).fetchone()
        return Rule(cast(PolicyMode, row[0]), int(row[1])) if row else Rule("allow", 0)

    def set_rule(self, tool: str, mode: PolicyMode, *, expected_revision: int, now: str) -> Rule:
        scope = self._scope()
        if (
            mode not in {"allow", "ask", "deny"}
            or type(expected_revision) is not int
            or expected_revision < 0
        ):
            raise ApprovalFailure()
        with self.store._write():
            current = self.policy(tool)
            if current.revision != expected_revision:
                raise ApprovalFailure("conflict")
            stamp = self._clock(now)
            self.db.execute(
                "INSERT INTO approvals VALUES(?,?,?,?,?,?) ON CONFLICT(scope_id,tool_name) "
                "DO UPDATE SET mode=excluded.mode,revision=excluded.revision,"
                "updated_at=excluded.updated_at",
                (scope, tool, mode, current.revision + 1, stamp, stamp),
            )
            return Rule(mode, current.revision + 1)

    def validate_inventory(self) -> None:
        scope = self._scope(mutate=False)
        if any(
            row[0] not in self.contracts
            for row in self.db.execute("SELECT tool_name FROM approvals WHERE scope_id=?", (scope,))
        ):
            raise ApprovalFailure("contract")
        if self.db.execute(
            "SELECT 1 FROM runs WHERE (pending_call!='' OR pending_hash!='') "
            "AND id NOT IN (SELECT run_id FROM approval_requests) LIMIT 1"
        ).fetchone():
            raise ApprovalFailure("reserved")  # never adopt old nonempty placeholder calls

    def reserve(
        self,
        context: FreezeContext,
        arguments: object,
        summary: str,
        *,
        expected_version: int,
        now: str,
        code_factory: Callable[[], str] = short_code,
    ) -> ApprovalRow:
        scope = self._scope()
        self.store.check_route(context.route)
        if type(expected_version) is not int or expected_version < 1:
            raise ApprovalFailure()
        text(summary, 512)
        frozen = freeze_call(context, arguments)
        with self.store._write():
            self.validate_inventory()
            effective = self._clock(now)
            if context.requested_at > effective or effective >= context.expires_at:
                raise ApprovalFailure("clock")
            contract = self.contracts.get(context.tool_name)
            policy = self.policy(context.tool_name)
            if (
                contract is None
                or contract.revision != context.executor_revision
                or contract.schema_hash != context.tool_schema_hash
                or policy.mode != "ask"
                or policy.revision != context.policy_revision
            ):
                raise ApprovalFailure("contract")
            row = self.db.execute(
                "SELECT status,version,origin_instance,conversation_id,route_id,native_session_id,"
                "session_mode,pending_call,pending_hash FROM runs WHERE id=?",
                (context.run_id,),
            ).fetchone()
            expected = (
                "running",
                expected_version,
                context.route.instance_id,
                context.route.conversation_id,
                context.route.route_id,
                context.native_session_id,
                context.mode,
                "",
                "",
            )
            if row != expected:
                raise ApprovalFailure("conflict")
            if (
                self.store.native_route(context.route, cast(SessionMode, context.mode))
                != context.native_session_id
            ):
                raise ApprovalFailure("stale")
            if self.db.execute(
                "SELECT 1 FROM approval_slots WHERE scope_id=? AND conversation_id=?",
                (scope, context.route.conversation_id),
            ).fetchone():
                raise ApprovalFailure("conflict")
            if (
                self.db.execute(
                    "SELECT COUNT(*) FROM approval_slots WHERE scope_id=?", (scope,)
                ).fetchone()[0]
                >= 128
            ):
                raise ApprovalFailure("capacity")
            code = ""
            for _ in range(16):
                candidate = code_factory()
                if not valid_code(candidate):
                    raise ApprovalFailure()
                if not self.db.execute(
                    "SELECT 1 FROM approval_requests WHERE code=?", (candidate,)
                ).fetchone():
                    code = candidate
                    break
            if not code:
                raise ApprovalFailure("capacity")
            remind = (datetime.fromisoformat(context.requested_at) + timedelta(hours=48)).isoformat(
                timespec="microseconds"
            )
            changed = self.db.execute(
                "UPDATE runs SET status='parked',version=version+1,parked_at=?,"
                "pending_call=?,pending_hash=? "
                "WHERE id=? AND status='running' AND version=?",
                (
                    context.requested_at,
                    frozen.envelope,
                    frozen.digest,
                    context.run_id,
                    expected_version,
                ),
            )
            if changed.rowcount != 1:
                raise ApprovalFailure("conflict")
            self.db.execute(
                "INSERT INTO approval_requests(run_id,scope_id,conversation_id,"
                "code,tool_name,safe_label,"
                "safe_summary,requested_at,remind_at,expires_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
                (
                    context.run_id,
                    scope,
                    context.route.conversation_id,
                    code,
                    context.tool_name,
                    contract.label,
                    summary,
                    context.requested_at,
                    remind,
                    context.expires_at,
                ),
            )
            self.db.execute(
                "INSERT INTO approval_slots VALUES(?,?,?)",
                (scope, context.route.conversation_id, context.run_id),
            )
            return self.get(context.run_id)

    def get(self, run_id: int) -> ApprovalRow:
        row = self.db.execute(
            "SELECT a.run_id,r.status,r.version,a.tool_name,a.expires_at,a.ready_at "
            "FROM approval_requests a JOIN runs r ON r.id=a.run_id WHERE a.run_id=?",
            (run_id,),
        ).fetchone()
        if row is None:
            raise ApprovalFailure("not_found")
        return ApprovalRow(
            int(row[0]), str(row[1]), int(row[2]), str(row[3]), str(row[4]), row[5] is not None
        )

    def verify(self, run_id: int) -> dict[str, JSONValue]:
        """Check full frozen context against current platform metadata, not Native branch files."""
        self._scope(mutate=False)
        row = self.db.execute(
            "SELECT r.pending_call,r.pending_hash,r.origin_instance,r.conversation_id,r.route_id,"
            "r.native_session_id,r.session_mode,r.parked_at,a.scope_id,a.tool_name,a.requested_at,"
            "a.expires_at FROM runs r JOIN approval_requests a ON a.run_id=r.id WHERE r.id=?",
            (run_id,),
        ).fetchone()
        if row is None:
            raise ApprovalFailure("not_found")
        value = verify_frozen(FrozenCall(str(row[0]), str(row[1])))
        route = self.store.route(str(row[4]))
        if (
            value.get("schema_version") != 1
            or value.get("run_id") != run_id
            or value.get("route") != asdict(route)
            or row[2:5] != (route.instance_id, route.conversation_id, route.route_id)
            or row[8] != route.scope_id
            or value.get("native_session_id") != row[5]
            or value.get("mode") != row[6]
            or value.get("requested_at") != row[7]
            or value.get("tool_name") != row[9]
            or value.get("requested_at") != row[10]
            or value.get("expires_at") != row[11]
        ):
            raise ApprovalFailure("tampered")
        contract = self.contracts.get(str(row[9]))
        policy = self.policy(str(row[9]))
        if (
            contract is None
            or value.get("executor_revision") != contract.revision
            or value.get("tool_schema_hash") != contract.schema_hash
            or policy.mode != "ask"
            or value.get("policy_revision") != policy.revision
            or self.store.native_route(route, cast(SessionMode, row[6])) != row[5]
        ):
            raise ApprovalFailure("stale")
        return value

    def ready(
        self, run_id: int, *, expected_version: int, anchor: str, branch_hash: str, now: str
    ) -> ApprovalRow:
        self._scope()
        if type(expected_version) is not int or expected_version < 1:
            raise ApprovalFailure()
        text(anchor)
        if not re.fullmatch(r"[0-9a-f]{64}", branch_hash):
            raise ApprovalFailure()
        with self.store._write():
            self.verify(run_id)
            current = self.get(run_id)
            effective = self._clock(now)
            if effective >= current.expires_at and current.status in {"parked", "approved_queued"}:
                self._expire(run_id, effective)
                return self.get(run_id)
            if current.version != expected_version or current.status != "parked" or current.ready:
                raise ApprovalFailure("conflict")
            self.db.execute(
                "UPDATE approval_requests SET ready_at=?,settled_native_anchor=?,"
                "settled_branch_hash=? WHERE run_id=? AND ready_at IS NULL",
                (effective, anchor, branch_hash, run_id),
            )
            self.db.execute(
                "UPDATE runs SET version=version+1 WHERE id=? AND version=?",
                (run_id, expected_version),
            )
            return self.get(run_id)

    def _actor(self, actor: ApprovalActor, capability: str) -> None:
        self._scope(mutate=False)
        self.store.check_route(actor.route)
        scope = self.store._requested_scope
        if scope is None or actor.owner != scope.owner:
            raise ApprovalFailure("permission")
        if actor.principal.private is not True or capability not in actor.principal.capabilities:
            raise ApprovalFailure("permission")

    def decide(
        self,
        actor: ApprovalActor,
        code: str,
        decision: Decision,
        *,
        expected_version: int,
        expected_hash: str,
        source_ref: str,
        now: str,
    ) -> ApprovalRow:
        self._scope()
        self._actor(actor, "approval_answer")
        text(source_ref, 200)
        if type(expected_version) is not int or expected_version < 1:
            raise ApprovalFailure()
        if not valid_code(code) or decision not in {"approve", "deny", "cancel"}:
            raise ApprovalFailure()
        with self.store._write():
            row = self.db.execute(
                "SELECT a.run_id,r.route_id,r.pending_hash FROM approval_requests a JOIN runs r "
                "ON r.id=a.run_id WHERE a.code=? AND a.scope_id=? AND a.conversation_id=?",
                (code, actor.route.scope_id, actor.route.conversation_id),
            ).fetchone()
            if row is None or row[1] != actor.route.route_id:
                raise ApprovalFailure("not_found")
            current = self.get(int(row[0]))
            effective = self._clock(now)
            if current.status in {"parked", "approved_queued"} and effective >= current.expires_at:
                self._expire(current.run_id, effective)
                return self.get(current.run_id)
            if current.status != "parked" or current.version != expected_version:
                return current  # existing decision/expiry wins, never overwritten
            if not current.ready:
                raise ApprovalFailure("not_ready")
            if row[2] != expected_hash:
                raise ApprovalFailure("tampered")
            self.verify(current.run_id)
            self.db.execute(
                "UPDATE approval_requests SET decision=?,decided_at=?,decided_by_ref=?,"
                "decision_source_ref=? "
                "WHERE run_id=? AND decision IS NULL",
                (
                    decision,
                    effective,
                    hashlib.sha256(actor.principal.subject.encode()).hexdigest(),
                    source_ref,
                    current.run_id,
                ),
            )
            self.db.execute(
                "UPDATE runs SET status=?,version=version+1 "
                "WHERE id=? AND status='parked' AND version=?",
                (
                    "approved_queued"
                    if decision == "approve"
                    else "denied"
                    if decision == "deny"
                    else "cancelled",
                    current.run_id,
                    expected_version,
                ),
            )
            return self.get(current.run_id)

    def _expire(self, run_id: int, effective: str) -> None:
        self.db.execute(
            "UPDATE runs SET status='expired',version=version+1 WHERE id=? "
            "AND status IN ('parked','approved_queued')",
            (run_id,),
        )
        self.db.execute(
            "UPDATE approval_requests SET decided_at=COALESCE(decided_at,?) WHERE run_id=?",
            (effective, run_id),
        )

    def sweep(self, now: str, *, limit: int = 128) -> list[DeadlineAction]:
        """Storage CAS only; no producer, notification, result event or slot release in P4."""
        self._scope()
        if type(limit) is not int or not 1 <= limit <= 128:
            raise ApprovalFailure()
        actions: list[DeadlineAction] = []
        with self.store._write():
            effective = self._clock(now)
            rows = self.db.execute(
                "SELECT a.run_id,a.expires_at,a.remind_at,a.reminded_at,a.ready_at,r.status "
                "FROM approval_requests a JOIN runs r ON r.id=a.run_id "
                "WHERE r.status IN ('parked','approved_queued') AND (a.expires_at<=? OR "
                "(r.status='parked' AND a.remind_at<=? AND a.reminded_at IS NULL "
                "AND a.ready_at IS NOT NULL)) "
                "ORDER BY a.expires_at,a.run_id LIMIT ?",
                (effective, effective, limit),
            ).fetchall()
            for run_id, expires, _, _, _, _ in rows:
                if effective >= expires:
                    self._expire(int(run_id), effective)
                    action = "expired"
                else:
                    self.db.execute(
                        "UPDATE approval_requests SET reminded_at=? "
                        "WHERE run_id=? AND reminded_at IS NULL",
                        (effective, run_id),
                    )
                    self.db.execute("UPDATE runs SET version=version+1 WHERE id=?", (run_id,))
                    action = "remind"
                actions.append(
                    DeadlineAction(
                        int(run_id),
                        cast(Literal["remind", "expired"], action),
                        self.get(int(run_id)).version,
                    )
                )
        return actions

    def waiting(self, route: Route, *, actor: ApprovalActor | None = None) -> list[ApprovalRow]:
        self.store.check_route(route)
        if actor is not None:
            self._actor(actor, "approval_view")
            if actor.route != route:
                raise ApprovalFailure("permission")
        # Different SELECT lists are deliberate: model-level authorizers deny summary/code reads.
        extra = ",a.code,a.safe_summary,a.safe_label" if actor is not None else ""
        rows = self.db.execute(
            "SELECT a.run_id,r.status,r.version,a.tool_name,a.expires_at,a.ready_at"
            + extra
            + " FROM approval_requests a JOIN runs r ON r.id=a.run_id "
            "JOIN approval_slots s ON s.run_id=r.id WHERE a.scope_id=? "
            "AND a.conversation_id=? AND r.route_id=? ORDER BY a.expires_at,a.run_id LIMIT 101",
            (route.scope_id, route.conversation_id, route.route_id),
        ).fetchall()
        return [
            ApprovalRow(
                int(r[0]),
                str(r[1]),
                int(r[2]),
                str(r[3]),
                str(r[4]),
                r[5] is not None,
                str(r[6]) if actor else None,
                str(r[7]) if actor else None,
                str(r[8]) if actor else None,
            )
            for r in rows
        ]
