"""Platform V1 data contracts; no transport, Native session or credential objects."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal

from tau_agent.types import JSONValue

# V1 vocabulary/binding are deliberately unchanged. New routes/sources require P2.
Source = Literal["telegram", "timer"]
SessionMode = Literal["main", "isolated"]
Repeat = Literal["", "daily", "weekdays", "interval"]
LegacyBinding = tuple[int, int, int, str]


class BindingMismatch(RuntimeError):
    """Local platform binding mismatch; adapters choose their safe presentation."""

    def __init__(self) -> None:
        super().__init__("Platform binding mismatch")


@dataclass(frozen=True, slots=True)
class Delivery:
    id: int
    group: str
    text: str
    attempts: int


@dataclass(frozen=True, slots=True)
class EventRow:
    id: int
    received_at: str
    source: Source
    external_id: str
    session_mode: SessionMode
    kind: str
    payload: dict[str, JSONValue] = field(repr=False)
    status: str = "pending"

    @property
    def batchable(self) -> bool:
        text = self.payload.get("text")
        return (
            self.source == "telegram"
            and self.kind == "prompt"
            and isinstance(text, str)
            and bool(text.strip())
            and len(text) <= 16000
            and not text.lstrip().startswith("/")
            and self.payload.get("batchable", True) is True
        )


@dataclass(frozen=True, slots=True)
class TimerRow:
    id: int
    created_at: str
    due_at: str
    session_mode: SessionMode
    note: str = field(repr=False)
    idempotency_key: str = field(repr=False)
    status: str
    repeat: Repeat
    interval_minutes: int
    local_time: str
    zone: str
