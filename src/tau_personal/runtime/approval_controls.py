"""Independent bounded owner control queue; never calls a tool or model."""

from __future__ import annotations

import asyncio
import hashlib
from collections.abc import Callable
from dataclasses import dataclass

from tau_personal.alwayson.approval_freeze import valid_code
from tau_personal.alwayson.approval_models import ApprovalActor, ApprovalFailure
from tau_personal.alwayson.models import IngressReceipt, VerifiedInbound
from tau_personal.runtime.approval_flow import ApprovalFlow
from tau_personal.runtime.waiting import format_waiting_text, list_waiting


@dataclass(slots=True)
class Control:
    actor: ApprovalActor
    message: VerifiedInbound
    result: asyncio.Future[IngressReceipt]


class ApprovalControls:
    def __init__(self, flow: ApprovalFlow, wake: Callable[[], None]) -> None:
        self.flow, self.wake = flow, wake
        self.queue: asyncio.Queue[Control] = asyncio.Queue(8)
        self.closing = False
        self.runner: asyncio.Task[None] | None = None

    def start(self) -> None:
        if self.runner is not None or self.closing:
            raise ApprovalFailure("conflict")
        self.runner = asyncio.create_task(self.run(), name="personal-approval-controls")

    async def submit(self, actor: ApprovalActor, message: VerifiedInbound) -> IngressReceipt:
        if self.closing or self.queue.full():
            return IngressReceipt("rejected")
        self.flow.repo._actor(
            actor, "approval_view" if message.operation == "approval_view" else "approval_answer"
        )
        future: asyncio.Future[IngressReceipt] = asyncio.get_running_loop().create_future()
        self.queue.put_nowait(Control(actor, message, future))
        return await asyncio.shield(future)

    async def handle(self, actor: ApprovalActor, message: VerifiedInbound) -> IngressReceipt:
        flow, store = self.flow, self.flow.store
        flow.repo._actor(
            actor, "approval_view" if message.operation == "approval_view" else "approval_answer"
        )
        text, accepted = "审批请求无效或不可用；未执行工具/模型。", False
        decision: tuple[int, str, int, str] | None = None
        # Bounded read-only Native proof outside the transaction; final CAS below rechecks context.
        try:
            if message.operation == "approval_view":
                rows = flow.repo.waiting(actor.route, actor=actor)
                text = (
                    "\n".join(
                        f"r{r.run_id} {r.status}；{r.label}；{r.summary}；"
                        f"到期 {r.expires_at}；代码 {r.code}"
                        for r in rows
                    )
                    or "当前路由无未决审批。"
                )
                ordinary = [
                    item
                    for item in list_waiting(store, route=actor.route)
                    if not item.id.startswith("r")
                ]
                if ordinary:
                    text += "\n" + format_waiting_text(ordinary)
                accepted = True
            elif message.operation in {"approve", "deny", "approval_cancel"}:
                if message.operation == "approval_cancel":
                    if (
                        not message.text.startswith("r")
                        or not message.text[1:].isascii()
                        or not message.text[1:].isdecimal()
                        or len(message.text) > 20
                        or not 1 <= int(message.text[1:]) <= 9223372036854775807
                    ):
                        raise ApprovalFailure("invalid")
                    row = store.db.execute(
                        "SELECT a.run_id,a.code,r.version,r.pending_hash FROM approval_requests a "
                        "JOIN runs r ON r.id=a.run_id WHERE a.run_id=? AND r.route_id=?",
                        (int(message.text[1:]), actor.route.route_id),
                    ).fetchone()
                else:
                    if not valid_code(message.text):
                        raise ApprovalFailure("invalid")
                    row = store.db.execute(
                        "SELECT a.run_id,a.code,r.version,r.pending_hash FROM approval_requests a "
                        "JOIN runs r ON r.id=a.run_id WHERE a.code=? AND r.route_id=?",
                        (message.text, actor.route.route_id),
                    ).fetchone()
                if row is None:
                    raise ApprovalFailure("not_found")
                current = flow.repo.get(int(row[0]))
                if not current.ready:
                    raise ApprovalFailure("not_ready")
                if current.status in {"parked", "approved_queued"}:
                    await flow.verify_original(current.run_id)
                decision = (int(row[0]), str(row[1]), int(row[2]), str(row[3]))
        except ApprovalFailure:
            pass
        with store._atomic():
            count = store.db.execute(
                "SELECT COUNT(*) FROM (SELECT channel_instance,group_key FROM outbox "
                "WHERE group_key GLOB 'control:approval:*' AND status IN ('pending','sending') "
                "GROUP BY channel_instance,group_key)"
            ).fetchone()[0]
            if count >= 32:
                return IngressReceipt("rejected")
            claimed = store.claim_ingress(
                actor.route, message.external_id, message.operation, message.text
            )
            if claimed != "new":
                return IngressReceipt(claimed)
            if decision is not None:
                run_id, code, version, digest = decision
                store.db.execute("SAVEPOINT approval_decision")
                try:
                    effective = flow.repo._clock(flow.stamp())
                    current = flow.repo.get(run_id)
                    if (
                        message.operation == "approval_cancel"
                        and current.status == "approved_queued"
                        and current.version == version
                        and effective < current.expires_at
                    ):
                        flow.repo.verify(run_id)
                        store.db.execute(
                            "UPDATE runs SET status='cancelled',version=version+1 WHERE id=? "
                            "AND status='approved_queued' AND version=?",
                            (run_id, version),
                        )
                        flow.outcomes.outcome(run_id, "cancelled", effective)
                    else:
                        result = flow.repo.decide(
                            actor,
                            code,
                            "approve"
                            if message.operation == "approve"
                            else "deny"
                            if message.operation == "deny"
                            else "cancel",
                            expected_version=version,
                            expected_hash=digest,
                            source_ref=self.reference(actor, message),
                            now=effective,
                        )
                        if result.status in {"denied", "cancelled", "expired"}:
                            flow.outcomes.outcome(run_id, result.status, effective)
                    current = flow.repo.get(run_id)
                    if current.status == "approved_queued":
                        flow.outcomes.obsolete(run_id)
                    text = f"审批 r{run_id}：当前 {current.status}。决定已处理；不表示工具已执行。"
                    accepted = True
                except ApprovalFailure:
                    store.db.execute("ROLLBACK TO approval_decision")
                finally:
                    store.db.execute("RELEASE approval_decision")
            parts = store._delivery_statements(
                "control:approval:" + self.reference(actor, message), text, route=actor.route
            )
            if len(parts) > 10:
                raise ApprovalFailure("capacity")
            for sql, values in parts:
                store.db.execute(sql, values)
            status = "done" if accepted else "rejected"
            store.db.execute(
                "UPDATE ingress_receipts SET status=? WHERE instance_id=? AND external_id=?",
                (status, actor.route.instance_id, message.external_id),
            )
            store.db.execute(
                "UPDATE requests SET status=? WHERE id=(SELECT legacy_message_id "
                "FROM ingress_receipts WHERE instance_id=? AND external_id=?)",
                (status, actor.route.instance_id, message.external_id),
            )
        self.wake()
        return IngressReceipt("accepted" if accepted else "rejected")

    @staticmethod
    def reference(actor: ApprovalActor, message: VerifiedInbound) -> str:
        return hashlib.sha256(
            (actor.route.instance_id + "\0" + message.external_id).encode()
        ).hexdigest()

    async def run(self) -> None:
        while not self.closing:
            item = await self.queue.get()
            try:
                result = await self.handle(item.actor, item.message)
                if not item.result.done():
                    item.result.set_result(result)
            except BaseException:
                if not item.result.done():
                    item.result.set_result(IngressReceipt("rejected"))
                raise
            finally:
                self.queue.task_done()

    async def aclose(self) -> None:
        self.closing = True
        while not self.queue.empty():
            item = self.queue.get_nowait()
            if not item.result.done():
                item.result.set_result(IngressReceipt("closed"))
            self.queue.task_done()
        if self.runner is not None:
            self.runner.cancel()
            await asyncio.gather(self.runner, return_exceptions=True)
