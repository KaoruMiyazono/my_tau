"""Atomic platform Park/card foundation; never Native, model or tool execution."""

from __future__ import annotations

import json
from dataclasses import dataclass

from tau_personal.alwayson.approval_models import ApprovalFailure, FreezeContext
from tau_personal.alwayson.approvals import ApprovalStore


@dataclass(frozen=True, slots=True)
class ParkedOutcome:
    run_id: int
    ready: bool
    status: str


def checkpoint(stage: str) -> None:
    """Deterministic disposable-test fault seam; never a business callback."""


def request_key(run_id: int) -> str:
    return f"approval:{run_id}:request"


def park(
    repo: ApprovalStore,
    context: FreezeContext,
    arguments: object,
    summary: str,
    *,
    now: str,
    answer_commands: bool = False,
) -> ParkedOutcome:
    store = repo.store
    with store._atomic():
        # Independent bounded control capacity, not the ordinary 32-message backlog gate.
        count = store.db.execute(
            "SELECT COUNT(*) FROM (SELECT channel_instance,group_key FROM outbox "
            "WHERE group_key GLOB 'approval:*' AND status IN ('pending','sending') "
            "GROUP BY channel_instance,group_key)"
        ).fetchone()[0]
        if (
            count >= 384
            or store.db.execute(
                "SELECT 1 FROM outbox WHERE channel_instance=? AND group_key=?",
                (context.route.instance_id, request_key(context.run_id)),
            ).fetchone()
        ):
            raise ApprovalFailure("capacity")
        row = repo.reserve(context, arguments, summary, expected_version=1, now=now)
        checkpoint("reserved")
        raw = store.db.execute(
            "SELECT event_ids FROM runs WHERE id=?", (context.run_id,)
        ).fetchone()
        ids = json.loads(raw[0])
        if not isinstance(ids, list) or not ids or len(ids) > 9:
            raise ApprovalFailure("conflict")
        for ident in ids:
            event = store.get_event(ident)
            if (
                event is None
                or event.status != "claimed"
                or (event.origin_instance, event.conversation_id, event.route_id)
                != (
                    context.route.instance_id,
                    context.route.conversation_id,
                    context.route.route_id,
                )
            ):
                raise ApprovalFailure("conflict")
            store.db.execute(
                "UPDATE events SET status='done',payload='{}' WHERE id=? AND status='claimed'",
                (ident,),
            )
        checkpoint("inputs")
        owner = store.db.execute(
            "SELECT code,safe_label,safe_summary,expires_at FROM approval_requests WHERE run_id=?",
            (row.run_id,),
        ).fetchone()
        instructions = (
            f"/approve {owner[0]} 或 /deny {owner[0]}；批准仅入队，不表示已执行。"
            if answer_commands
            else "审批操作尚未开放；请勿将此卡视为已执行。"
        )
        card = (
            f"待主人审批 r{row.run_id}\n工具：{owner[1]}\n效果：{owner[2]}\n"
            f"到期：{owner[3]}\n代码：{owner[0]}\n{instructions}"
        )
        parts = store._delivery_statements(request_key(row.run_id), card, route=context.route)
        if not 1 <= len(parts) <= 10:
            raise ApprovalFailure("capacity")
        for sql, values in parts:
            store.db.execute(sql, values)
        checkpoint("card")
        store.db.execute(
            "UPDATE outbox SET status='obsolete' WHERE channel_instance=? AND route_id=? "
            "AND group_key GLOB ? AND status='pending'",
            (context.route.instance_id, context.route.route_id, f"run:{row.run_id}:progress:*"),
        )
        checkpoint("progress")
    checkpoint("committed")
    return ParkedOutcome(row.run_id, False, "parked")


def quarantine(repo: ApprovalStore, run_id: int) -> ParkedOutcome:
    with repo.store._write():
        repo.db.execute(
            "UPDATE runs SET status='stale',version=version+1 WHERE id=? AND status='parked'",
            (run_id,),
        )
        route = repo.db.execute(
            "SELECT origin_instance,route_id FROM runs WHERE id=?", (run_id,)
        ).fetchone()
        if route is not None:
            repo.db.execute(
                "UPDATE outbox SET status='obsolete' WHERE channel_instance=? AND route_id=? "
                "AND group_key=? AND status='pending'",
                (route[0], route[1], request_key(run_id)),
            )
    return ParkedOutcome(run_id, False, "stale")
