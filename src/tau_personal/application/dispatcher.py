"""Single claim owner and sequential, fair, channel-specific outbox delivery."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable, Sequence
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from tau_personal.runtime.approvals_runtime import ApprovalRuntime

from tau_personal.alwayson.approval_guards import require_runtime_safe
from tau_personal.alwayson.models import SendOutcome
from tau_personal.alwayson.ports import Sender
from tau_personal.alwayson.schema import DEFAULT_INSTANCE, DEFAULT_ROUTE
from tau_personal.alwayson.store import PlatformStore
from tau_personal.runtime.diagnostics import Diagnostic, Reason, SafeFailure, Stage


class Dispatcher:
    def __init__(
        self,
        store: PlatformStore,
        senders: Sequence[Sender],
        *,
        clock: Callable[[], float] = time.time,
        park_runtime: ApprovalRuntime | None = None,
    ) -> None:
        if park_runtime is not None:
            park_runtime.check_start(store)
        else:
            require_runtime_safe(store.db, store.approval_access)
        self.store, self.clock = store, clock
        self.park_runtime = park_runtime
        self.senders = {sender.instance_id: sender for sender in senders}
        if len(self.senders) != len(senders):
            raise ValueError("Duplicate Sender registration")
        self._lock = asyncio.Lock()
        self._index = 0
        self.closing = False

    async def send_one(self) -> bool:
        async with self._lock:
            if self.closing or self.park_runtime is not None and not self.park_runtime.active:
                return False
            instances = list(self.senders)
            for _ in instances:
                instance = instances[self._index % len(instances)]
                self._index = (self._index + 1) % len(instances)
                # Default Telegram Sender is deliberately not an arbitrary peer router.
                delivery = self.store.take_routed(
                    instance,
                    self.clock(),
                    route_id=DEFAULT_ROUTE if instance == DEFAULT_INSTANCE else None,
                )
                if delivery is None:
                    continue
                try:
                    self.store.route(delivery.route_id)
                    result = await self.senders[instance].send(delivery)
                    if not isinstance(result, SendOutcome):
                        raise ValueError("Invalid delivery outcome")
                except BaseException as error:
                    self.store.failed(delivery, uncertain=True)
                    if isinstance(error, asyncio.CancelledError):
                        raise
                    raise SafeFailure(Diagnostic(Stage.DELIVERY, Reason.UNKNOWN)) from None
                if result.status == "sent":
                    self.store.sent(delivery)
                elif (
                    result.status == "retry_after"
                    and type(result.retry_after) is int
                    and 0 < result.retry_after <= 60
                ):
                    self.store.retry(delivery, self.clock() + result.retry_after)
                else:
                    uncertain = result.status == "uncertain" or result.uncertain
                    # Malformed outcomes are not proof of a definitely-unsent request.
                    if result.status not in {"refused", "fatal", "uncertain"}:
                        uncertain = True
                    self.store.failed(delivery, uncertain=uncertain)
                    if result.status == "fatal":
                        raise SafeFailure(Diagnostic(Stage.DELIVERY, Reason.CONDITION))
                return True
            return False

    async def run(self) -> None:
        while not self.closing:
            if not await self.send_one():
                await asyncio.sleep(0.05)

    def stop(self) -> None:
        self.closing = True
