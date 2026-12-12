"""Async lifecycle owner; adapters are borrowed, platform/memory owners are singular."""

from __future__ import annotations

import asyncio
import hashlib
import json
import time
from collections.abc import Awaitable, Callable, Sequence
from typing import TYPE_CHECKING

from tau_personal.alwayson.approval_guards import require_runtime_safe
from tau_personal.alwayson.approval_models import ApprovalActor
from tau_personal.alwayson.models import (
    AdapterFailure,
    IngressReceipt,
    PreparedSource,
    Route,
    VerifiedInbound,
)
from tau_personal.alwayson.ports import AsyncSource, Sender
from tau_personal.alwayson.schema import DEFAULT_INSTANCE
from tau_personal.alwayson.store import PlatformStore
from tau_personal.application.dispatcher import Dispatcher
from tau_personal.runtime.alwayson_environment import AlwaysOnBinding
from tau_personal.runtime.approval_controls import ApprovalControls
from tau_personal.runtime.approval_flow import ApprovalFlow
from tau_personal.runtime.diagnostics import (
    Diagnostic,
    Reason,
    SafeFailure,
    Stage,
    exception_diagnostic,
)
from tau_personal.runtime.memory_runtime import MemoryRuntime
from tau_personal.runtime.timers import TimerLoop, iso_utc, utc_now
from tau_personal.runtime.worker import Worker

if TYPE_CHECKING:
    from datetime import datetime

Bootstrap = Callable[["Service", tuple[PreparedSource, ...]], Awaitable[None]]
LocalHandler = Callable[[VerifiedInbound], Awaitable[None]]


class BoundIngress:
    """Revocable adapter capability: instance/principal/route come from prepare, not payload."""

    def __init__(self, service: Service, prepared: PreparedSource, route: Route) -> None:
        self.service, self.prepared, self.route = service, prepared, route
        self.active = True

    @property
    def cursor(self) -> str:
        store = self.service.store
        if not self.active or not self.service.accepting or store is None:
            raise SafeFailure(Diagnostic(Stage.REQUEST, Reason.CONDITION))
        return store.cursor(self.prepared.instance_id)[0]

    def advance(self, value: str) -> None:
        store = self.service.store
        if not self.active or not self.service.accepting or store is None:
            return
        if self.prepared.instance_id == DEFAULT_INSTANCE:
            if not value.isascii() or not value.isdecimal():
                raise ValueError("Invalid default cursor")
            store.advance(int(value))
        else:
            _, version = store.cursor(self.prepared.instance_id)
            if not store.advance_cursor(self.prepared.instance_id, value, expected_version=version):
                raise SafeFailure(Diagnostic(Stage.STATE, Reason.CONDITION))

    async def accept(self, message: VerifiedInbound) -> IngressReceipt:
        service, prepared = self.service, self.prepared
        store, worker = service.store, service.worker
        if not self.active or not service.accepting or store is None or worker is None:
            return IngressReceipt("closed")
        store.check_route(self.route)
        if (
            service.approvals is not None
            and service.controls is not None
            and (
                message.operation
                in {"approve", "deny", "approval_cancel", "approval_invalid", "approval_view"}
                or message.operation == "waiting"
                and (not message.text or message.text.startswith("cancel r"))
            )
        ):
            scope = store._requested_scope
            assert scope is not None
            operation = (
                "approval_cancel"
                if message.operation == "waiting" and message.text
                else "approval_view"
                if message.operation == "waiting"
                else message.operation
            )
            text = (
                message.text.removeprefix("cancel ")
                if operation == "approval_cancel"
                else message.text
            )
            capability = "approval_view" if operation == "approval_view" else "approval_answer"
            if not prepared.principal.private or capability not in prepared.principal.capabilities:
                return IngressReceipt("rejected")
            return await service.controls.submit(
                ApprovalActor(scope.owner, prepared.principal, self.route),
                VerifiedInbound(message.external_id, operation, text),
            )
        if message.operation in {
            "approve",
            "deny",
            "approval_cancel",
            "approval_invalid",
            "approval_view",
        }:
            return IngressReceipt("rejected")
        if (
            not prepared.principal.private
            or ("prompt" if message.operation == "prompt" else "local_control")
            not in prepared.principal.capabilities
        ):
            return IngressReceipt("rejected")
        if prepared.instance_id == DEFAULT_INSTANCE and service.local_handler is not None:
            before = store.db.execute(
                "SELECT digest FROM ingress_receipts WHERE instance_id=? AND external_id=?",
                (prepared.instance_id, message.external_id),
            ).fetchone()
            await service.local_handler(message)
            if before is not None:
                text = (
                    str(message.page)
                    if message.operation == "session"
                    else ""
                    if message.operation in {"start", "help", "status", "cancel", "new", "compact"}
                    else message.text
                )
                digest = hashlib.sha256((message.operation + "\0" + text).encode()).hexdigest()
                return IngressReceipt("duplicate" if before[0] in (None, digest) else "conflict")
            row = store.db.execute(
                "SELECT status FROM ingress_receipts WHERE instance_id=? AND external_id=?",
                (prepared.instance_id, message.external_id),
            ).fetchone()
            return IngressReceipt("accepted" if row and row[0] != "rejected" else "rejected")
        if message.operation != "prompt" or message.rejection is not None:
            return IngressReceipt("rejected")  # no generic model/control/approval protocol
        previous = store.db.execute(
            "SELECT 1 FROM ingress_receipts WHERE instance_id=? AND external_id=?",
            (prepared.instance_id, message.external_id),
        ).fetchone()
        if previous:
            result = store.claim_ingress(self.route, message.external_id, "prompt", message.text)
            return IngressReceipt("conflict" if result == "conflict" else "duplicate")
        ident = store.admit_routed_event(
            self.route, message.external_id, message.text, iso_utc(service.now())
        )
        if ident is None:
            return IngressReceipt("rejected")
        worker.wake()
        return IngressReceipt("accepted", ident)


class Service:
    def __init__(
        self,
        sources: Sequence[AsyncSource],
        senders: Sequence[Sender],
        bootstrap: Bootstrap,
        *,
        local_handler: LocalHandler | None = None,
        clock: Callable[[], float] = time.time,
        now: Callable[[], datetime] = utc_now,
        multichannel: bool = False,
        passive: bool = False,
    ) -> None:
        if not sources or not senders:
            raise ValueError("Source and Sender required")
        self.sources, self.senders = tuple(sources), tuple(senders)
        self.bootstrap, self.local_handler = bootstrap, local_handler
        self.clock, self.now, self.multichannel = clock, now, multichannel
        if type(passive) is not bool:
            raise ValueError("Invalid passive mode")
        self.passive = passive
        self.approvals: ApprovalFlow | None = None
        self.controls: ApprovalControls | None = None
        self.store: PlatformStore | None = None
        self.worker: Worker | None = None
        self.query_worker: Worker | None = None
        self.memory: MemoryRuntime | None = None
        self.alwayson: AlwaysOnBinding | None = None
        self.timer_loop: TimerLoop | None = None
        self.timer_runner: asyncio.Task[None] | None = None
        self.sender: asyncio.Task[None] | None = None
        self.pollers: list[asyncio.Task[None]] = []
        self.dispatcher: Dispatcher | None = None
        self.ingresses: dict[str, BoundIngress] = {}
        self.accepting = False
        self.started = False
        self._close_task: asyncio.Task[None] | None = None

    async def start(self) -> None:
        if self.started or self._close_task is not None:
            raise RuntimeError("Service may only be started once")
        self.started = True
        try:
            # Identity/webhook checks happen before opening the platform database.
            prepared = tuple([await source.prepare() for source in self.sources])
            ids = [item.instance_id for item in prepared]
            if len(ids) != len(set(ids)) or set(ids) != {s.instance_id for s in self.senders}:
                raise ValueError("Adapter registry mismatch")
            if not self.multichannel and ids != [DEFAULT_INSTANCE]:
                raise ValueError("Additional channels require explicit opt-in")
            await self.bootstrap(self, prepared)
            if self.store is None or self.worker is None:
                raise ValueError("Incomplete Service assembly")
            if self.approvals is not None:
                self.approvals.check_start(self.store)
                if (
                    self.worker.park_runtime is not self.approvals
                    or self.timer_loop is None
                    or self.timer_loop.approvals is not self.approvals
                    or self.query_worker is not None
                    and self.query_worker.park_runtime is not self.approvals
                ):
                    raise ValueError("Incomplete approval assembly")
            else:
                require_runtime_safe(self.store.db, self.store.approval_access)
            if (
                self.worker.query is not None
                or self.worker.store is not self.store
                or (
                    self.query_worker is not None
                    and (
                        self.query_worker.store is not self.store or self.query_worker.query is None
                    )
                )
            ):
                raise ValueError("Service requires one platform owner and one Agent Worker")
            if self.passive and (
                not self.worker.passive
                or self.alwayson is not None
                or self.timer_loop is not None
                or self.approvals is not None
                or self.worker.routed_factory is None
            ):
                raise ValueError("Passive service refuses proactive producers")
            if (
                self.multichannel
                and not self.passive
                and (
                    self.worker.routed_factory is None
                    or self.alwayson is None
                    or self.alwayson.store is not self.store
                    or not self.alwayson.active
                    or self.timer_loop is None
                    or self.timer_loop._routed is not self.store
                )
            ):
                raise ValueError("Additional channels require routed Always-On assembly")
            for item in prepared:
                adapter = next(s for s in self.senders if s.instance_id == item.instance_id)
                if item.instance_id == DEFAULT_INSTANCE:
                    binding = item.legacy_binding
                    stored = self.store.db.execute(
                        "SELECT value FROM meta WHERE key='binding'"
                    ).fetchone()
                    if (
                        binding is None
                        or item.kind != "telegram"
                        or stored != (json.dumps([1, *binding], separators=(",", ":")),)
                        or item.peer_ref != str(binding[2])
                        or item.target_ref != str(binding[2])
                    ):
                        raise ValueError("Prepared default binding mismatch")
                    route = self.store.default_route
                else:
                    self.store.register_instance(
                        item.instance_id,
                        item.kind,
                        item.binding_ref,
                        encode_delivery=adapter.encode_delivery,
                    )
                    route = self.store.conversation(
                        item.instance_id, item.peer_ref, item.target_ref
                    )
                self.ingresses[item.instance_id] = BoundIngress(self, item, route)
            if self.approvals is not None:
                await self.worker.prepare_approvals()
                self.controls = ApprovalControls(self.approvals, self.worker.wake)
                self.controls.start()
            self.worker.start()
            if self.query_worker is not None:
                self.query_worker.start()
            self.dispatcher = Dispatcher(
                self.store, self.senders, clock=self.clock, park_runtime=self.approvals
            )
            self.sender = asyncio.create_task(self.dispatcher.run(), name="personal-dispatcher")
            if self.timer_loop is not None:
                self.timer_runner = asyncio.create_task(
                    self.timer_loop.run_forever(), name="personal-timer-loop"
                )
            self.accepting = True
        except BaseException as error:
            try:
                await self.aclose()
            finally:
                self.store = None
            if isinstance(error, Exception) and not isinstance(
                error, (AdapterFailure, SafeFailure)
            ):
                raise SafeFailure(exception_diagnostic(error, Stage.STATE)) from None
            raise

    async def receive(self) -> None:
        if not self.accepting or self.pollers:
            raise RuntimeError("Sources unavailable or already running")
        self.pollers = [
            asyncio.create_task(source.run(ingress), name="personal-source")
            for source, ingress in zip(self.sources, self.ingresses.values(), strict=True)
        ]

    async def supervise(self) -> None:
        assert (
            self.worker is not None and self.worker.runner is not None and self.sender is not None
        )
        tasks = {self.worker.runner, self.sender, *self.pollers}
        if self.query_worker is not None and self.query_worker.runner is not None:
            tasks.add(self.query_worker.runner)
        if self.timer_runner is not None:
            tasks.add(self.timer_runner)
        if self.controls is not None and self.controls.runner is not None:
            tasks.add(self.controls.runner)
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for task in done:
            try:
                task.result()
            except (AdapterFailure, SafeFailure):
                raise
            except Exception:
                stage = Stage.DELIVERY if task is self.sender else Stage.REQUEST
                raise SafeFailure(Diagnostic(stage, Reason.UNKNOWN)) from None
        raise SafeFailure(Diagnostic(Stage.REQUEST, Reason.CONDITION))

    async def run(self) -> None:
        try:
            await self.start()
            await self.receive()
            await self.supervise()
        finally:
            await self.aclose()

    async def send_one(self) -> bool:
        if self.dispatcher is None:
            raise RuntimeError("Dispatcher unavailable")
        return await self.dispatcher.send_one()

    async def _close(self) -> None:
        self.accepting = False
        for worker in (self.worker, self.query_worker):
            if worker is not None:
                worker.stop_event.set()
                worker.wake()
        for ingress in self.ingresses.values():
            ingress.active = False
        errors: list[BaseException] = []

        async def drain(operations: Sequence[Awaitable[object]]) -> None:
            results = await asyncio.gather(*operations, return_exceptions=True)
            errors.extend(result for result in results if isinstance(result, BaseException))

        # Close admission/parse and join Sources before any downstream producer/consumer.
        await drain([source.stop_receiving() for source in self.sources])
        for task in self.pollers:
            task.cancel()
        await asyncio.gather(*self.pollers, return_exceptions=True)
        if self.controls is not None:
            await drain([self.controls.aclose()])
        if self.alwayson is not None:
            self.alwayson.active = False
        if self.timer_loop is not None:
            self.timer_loop.stop()
        if self.timer_runner is not None:
            await asyncio.gather(self.timer_runner, return_exceptions=True)
        await drain([w.aclose() for w in (self.worker, self.query_worker) if w is not None])
        if self.approvals is not None:
            self.approvals.active = False
        if self.dispatcher is not None:
            self.dispatcher.stop()
        if self.sender is not None:
            self.sender.cancel()
            await asyncio.gather(self.sender, return_exceptions=True)
        await drain([source.aclose() for source in self.sources])
        await drain([sender.aclose() for sender in self.senders])
        if self.memory is not None:
            await drain([self.memory.aclose()])
        if self.store is not None:
            try:
                self.store.aclose()
            except BaseException as error:
                errors.append(error)
        if errors:
            raise SafeFailure(Diagnostic(Stage.SHUTDOWN, Reason.UNKNOWN)) from None

    async def aclose(self) -> None:
        if self._close_task is None:
            self._close_task = asyncio.create_task(self._close(), name="personal-service-close")
        cancelled = False
        while not self._close_task.done():
            try:
                await asyncio.shield(self._close_task)
            except asyncio.CancelledError:
                cancelled = True
        self._close_task.result()
        if cancelled:
            raise asyncio.CancelledError
