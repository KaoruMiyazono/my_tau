"""Atomic decision/effect/outcome/receipt transitions on the borrowed V3 connection."""

from __future__ import annotations

import hashlib
import json
import secrets
from dataclasses import asdict

from tau_agent.types import JSONValue
from tau_personal.alwayson.approval_freeze import canonical, verify_frozen
from tau_personal.alwayson.approval_models import ApprovalFailure, FrozenCall
from tau_personal.alwayson.approvals import ApprovalStore
from tau_personal.alwayson.models import Route

TERMINAL = frozenset(
    {
        "denied",
        "cancelled",
        "expired",
        "stale",
        "tampered",
        "succeeded",
        "refused",
        "execution_unknown",
    }
)


def checkpoint(stage: str) -> None:
    """Owned synthetic fault seam; not an effect callback."""


class Outcomes:
    def __init__(self, repo: ApprovalStore) -> None:
        self.repo, self.store, self.db = repo, repo.store, repo.db

    def route(self, run_id: int) -> Route:
        row = self.db.execute(
            "SELECT route_id,pending_call,pending_hash FROM runs WHERE id=?", (run_id,)
        ).fetchone()
        if row is None:
            raise ApprovalFailure("not_found")
        route = self.store.route(str(row[0]))
        if verify_frozen(FrozenCall(str(row[1]), str(row[2]))).get("route") != asdict(route):
            raise ApprovalFailure("stale")
        return route

    def notice(self, run_id: int, kind: str, text: str) -> None:
        route = self.route(run_id)
        for sql, values in self.store._delivery_statements(
            f"approval:{run_id}:{kind}", text, route=route
        ):
            self.db.execute(sql, values)

    def obsolete(self, run_id: int) -> None:
        route = self.route(run_id)
        self.db.execute(
            "UPDATE outbox SET status='obsolete' WHERE channel_instance=? AND route_id=? "
            "AND group_key IN (?,?) AND status='pending'",
            (
                route.instance_id,
                route.route_id,
                f"approval:{run_id}:request",
                f"approval:{run_id}:remind",
            ),
        )

    def outcome(self, run_id: int, code: str, now: str, safe: str = "") -> int:
        """Inside the caller's transaction: immutable outcome + unique internal event."""
        if code not in TERMINAL:
            raise ApprovalFailure("invalid")
        now = self.repo._clock(now)
        route = self.route(run_id)
        parent = self.db.execute(
            "SELECT pending_hash,session_mode FROM runs WHERE id=?", (run_id,)
        ).fetchone()
        key = f"approval:{run_id}:outcome"
        prior = self.db.execute(
            "SELECT id FROM events WHERE source='approval' AND origin_instance=? AND external_id=?",
            (route.instance_id, key),
        ).fetchone()
        if prior:
            return int(prior[0])
        record: dict[str, JSONValue] = {
            "outcome_key": key,
            "run_id": run_id,
            "pending_hash": str(parent[0]),
            "code": code,
            "safe_result": safe,
        }
        body = canonical(record)
        if len(body.encode()) > 8000:
            raise ApprovalFailure("capacity")
        digest = hashlib.sha256(b"my_tau.approval.outcome.v1\0" + body.encode()).hexdigest()
        record["result_hash"] = digest
        payload = canonical(record)
        if len(payload.encode()) > 8000:
            raise ApprovalFailure("capacity")
        cursor = self.db.execute(
            "INSERT INTO events(received_at,source,external_id,session_mode,kind,payload,"
            "origin_instance,conversation_id,route_id,parent_run_id) "
            "VALUES(?,'approval',?,?,'approval_result',?,?,?,?,?)",
            (
                now,
                key,
                parent[1],
                payload,
                route.instance_id,
                route.conversation_id,
                route.route_id,
                run_id,
            ),
        )
        assert cursor.lastrowid is not None
        ident = int(cursor.lastrowid)
        self.db.execute(
            "UPDATE runs SET status=?,version=version+1,ended_at=? WHERE id=?", (code, now, run_id)
        )
        self.db.execute(
            "UPDATE approval_executions SET ended_at=?,outcome_code=?,safe_result=?,"
            "result_hash=?,outcome_event_id=? WHERE run_id=?",
            (now, code, safe, digest, ident, run_id),
        )
        self.obsolete(run_id)
        checkpoint("outcome")
        return ident

    def claim_effect(self, run_id: int, now: str) -> str | None:
        with self.store._atomic():
            current = self.repo.get(run_id)
            effective = self.repo._clock(now)
            if current.status != "approved_queued":
                return None
            if effective >= current.expires_at:
                self.outcome(run_id, "expired", effective)
                return None
            value = self.repo.verify(run_id)
            if not current.ready:
                raise ApprovalFailure("not_ready")
            attempt = secrets.token_hex(16)
            self.db.execute(
                "INSERT INTO approval_executions(run_id,pending_hash,attempt_id,executor_revision,"
                "started_at) SELECT id,pending_hash,?,?,? FROM runs "
                "WHERE id=? AND status='approved_queued'",
                (attempt, value["executor_revision"], effective, run_id),
            )
            changed = self.db.execute(
                "UPDATE runs SET status='executing_approved',version=version+1 "
                "WHERE id=? AND status='approved_queued' AND version=?",
                (run_id, current.version),
            )
            if changed.rowcount != 1:
                raise ApprovalFailure("conflict")
            self.obsolete(run_id)
            checkpoint("started")
        checkpoint("started_committed")
        return attempt

    def pending(self) -> tuple[str, int] | None:
        row = self.db.execute(
            "SELECT e.id FROM events e WHERE e.source='approval' "
            "AND e.status IN ('pending','claimed') AND NOT EXISTS(SELECT 1 FROM runs c "
            "WHERE c.parent_run_id=e.parent_run_id AND c.source='approval' "
            "AND c.phase='approval_recording_unknown') ORDER BY e.id LIMIT 1"
        ).fetchone()
        if row:
            return "record", int(row[0])
        row = self.db.execute(
            "SELECT id FROM runs WHERE status='approved_queued' ORDER BY id LIMIT 1"
        ).fetchone()
        return ("effect", int(row[0])) if row else None

    def begin_record(self, event_id: int, now: str) -> tuple[int, int, dict[str, JSONValue]]:
        with self.store._atomic():
            now = self.repo._clock(now)
            event = self.store.get_event(event_id)
            if (
                event is None
                or event.source != "approval"
                or event.parent_run_id is None
                or event.status not in {"pending", "claimed"}
            ):
                raise ApprovalFailure("conflict")
            parent = event.parent_run_id
            payload = event.payload
            # Verify event body against immutable parent/outcome linkage before any Native write.
            digest = payload.get("result_hash")
            original = {key: value for key, value in payload.items() if key != "result_hash"}
            pending_hash = self.db.execute(
                "SELECT pending_hash FROM runs WHERE id=?", (parent,)
            ).fetchone()[0]
            if (
                payload.get("run_id") != parent
                or payload.get("pending_hash") != pending_hash
                or payload.get("outcome_key") != event.external_id
                or digest
                != hashlib.sha256(
                    b"my_tau.approval.outcome.v1\0" + canonical(original).encode()
                ).hexdigest()
            ):
                raise ApprovalFailure("tampered")
            child = self.db.execute(
                "SELECT id FROM runs WHERE parent_run_id=? AND source='approval'", (parent,)
            ).fetchone()
            if child is None:
                cursor = self.db.execute(
                    "INSERT INTO runs(source,session_mode,started_at,status,event_ids,"
                    "origin_instance,"
                    "conversation_id,route_id,native_session_id,parent_run_id,phase) "
                    "SELECT 'approval',session_mode,?,'approval_recording',?,origin_instance,"
                    "conversation_id,route_id,native_session_id,id,'approval_recording' "
                    "FROM runs WHERE id=?",
                    (now, json.dumps([event_id]), parent),
                )
                assert cursor.lastrowid is not None
                child = (cursor.lastrowid,)
            self.db.execute("UPDATE events SET status='claimed' WHERE id=?", (event_id,))
            checkpoint("record_intent")
            return int(child[0]), parent, payload

    def recorded(self, child: int, parent: int, event: int, now: str, *, unknown: bool) -> None:
        with self.store._atomic():
            now = self.repo._clock(now)
            self.db.execute(
                "UPDATE runs SET status='done',phase='approval_recorded',ended_at=? "
                "WHERE id=? AND source='approval'",
                (now, child),
            )
            self.db.execute("UPDATE runs SET phase='approval_recorded' WHERE id=?", (parent,))
            self.db.execute(
                "UPDATE events SET status='done',payload='{}' WHERE id=? AND source='approval'",
                (event,),
            )
            status = self.db.execute("SELECT status FROM runs WHERE id=?", (parent,)).fetchone()[0]
            label = {
                "succeeded": "执行成功",
                "denied": "主人拒绝，未执行",
                "cancelled": "已取消，未执行",
                "expired": "已过期，未执行",
                "stale": "上下文变化，未执行",
                "tampered": "完整性核验失败，未执行",
                "refused": "工具确定拒绝，无效果",
            }.get(status, "状态须核对")
            self.notice(
                parent,
                "terminal",
                f"审批 r{parent}："
                + (
                    "执行结果未知，未自动重试；须主人核对，审批槽保留。"
                    if unknown
                    else label + "；结果已持久记入原会话，未调用模型解释。"
                ),
            )
            if not unknown:
                self.db.execute("DELETE FROM approval_slots WHERE run_id=?", (parent,))
            checkpoint("recorded")

    def recording_unknown(self, child: int, parent: int) -> None:
        with self.store._atomic():
            self.db.execute(
                "UPDATE runs SET phase='approval_recording_unknown',status='failed' WHERE id=?",
                (child,),
            )
            self.notice(
                parent,
                "terminal",
                f"审批 r{parent}：执行状态保留，原生回灌未确认；未重跑工具/模型，须主人核对。",
            )

    def recover_started(self, now: str) -> None:
        with self.store._atomic():
            for (run_id,) in self.db.execute(
                "SELECT run_id FROM approval_executions WHERE ended_at IS NULL"
            ).fetchall():
                self.outcome(int(run_id), "execution_unknown", now)

    def sweep(self, now: str) -> int:
        with self.store._atomic():
            actions = self.repo.sweep(now)
            for action in actions:
                if action.action == "expired":
                    self.outcome(action.run_id, "expired", now)
                else:
                    self.notice(
                        action.run_id,
                        "remind",
                        f"审批 r{action.run_id}：已等待 48 小时；原期限不延长，请查看 /waiting。",
                    )
            # P5 quarantines and trusted P4 local decisions may predate this complete flow.
            for run_id, status in self.db.execute(
                "SELECT r.id,r.status FROM runs r JOIN approval_requests a ON a.run_id=r.id "
                "WHERE r.phase!='approval_recorded' AND r.status IN "
                "('denied','cancelled','expired','stale','tampered') AND NOT EXISTS"
                "(SELECT 1 FROM events e WHERE e.source='approval' "
                "AND e.parent_run_id=r.id) LIMIT 128"
            ).fetchall():
                self.outcome(int(run_id), str(status), now)
            return len(actions)
