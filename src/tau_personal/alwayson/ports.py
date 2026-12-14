"""Consumed async adapter ports and small storage views; no transport dependencies."""

from __future__ import annotations

import sqlite3
from collections.abc import Sequence
from typing import Protocol

from tau_agent.types import JSONValue
from tau_personal.alwayson.models import (
    Delivery,
    IngressReceipt,
    PreparedSource,
    Route,
    SendOutcome,
    SessionMode,
    Source,
    TimerRow,
    VerifiedInbound,
)


class DeliveryEncoder(Protocol):
    """Pure bounded text splitting supplied by an adapter; never do I/O here."""

    def __call__(self, text: str) -> Sequence[str]: ...


class Ingress(Protocol):
    @property
    def cursor(self) -> str: ...

    async def accept(self, message: VerifiedInbound) -> IngressReceipt: ...

    def advance(self, value: str) -> None: ...


class AsyncSource(Protocol):
    async def prepare(self) -> PreparedSource: ...

    async def run(self, ingress: Ingress) -> None: ...

    async def stop_receiving(self) -> None: ...

    async def aclose(self) -> None: ...


class Sender(Protocol):
    instance_id: str

    @property
    def encode_delivery(self) -> DeliveryEncoder: ...

    async def send(self, delivery: Delivery) -> SendOutcome: ...

    async def aclose(self) -> None: ...


class TimerStore(Protocol):
    """Only the state operations the timer producer actually uses."""

    def get_timer(self, timer_id: int) -> TimerRow | None: ...

    def insert_event(
        self,
        source: Source,
        external_id: str,
        session_mode: SessionMode,
        kind: str,
        payload: dict[str, JSONValue],
        received_at: str,
    ) -> int | None: ...

    def mark_timer_fired(self, timer_id: int) -> bool: ...

    def cancel_waiting_item(
        self, prefix: str, item_id: int, *, route: Route | None = None
    ) -> bool: ...

    def advance_timer(self, timer_id: int, next_due_iso: str) -> bool: ...

    def due_timers(self, now_iso: str, *, limit: int = 128) -> list[TimerRow]: ...

    def next_timer_due(self) -> str | None: ...


class WaitingStore(Protocol):
    """Metadata query/cancel seam; the view continues selecting no outbox body."""

    @property
    def db(self) -> sqlite3.Connection: ...

    def get_timer(self, timer_id: int) -> TimerRow | None: ...

    def cancel_waiting_item(self, prefix: str, item_id: int) -> bool: ...
