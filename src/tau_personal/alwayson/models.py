"""Platform V2 data contracts; no transport, Native session or credential objects."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

from tau_agent.types import JSONValue
from tau_personal.alwayson.schema import DEFAULT_CONVERSATION, DEFAULT_INSTANCE, DEFAULT_ROUTE

Source = Literal["telegram", "timer", "web", "approval"]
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
    channel_instance: str = DEFAULT_INSTANCE
    route_id: str = DEFAULT_ROUTE
    scope_id: str = ""


@dataclass(frozen=True, slots=True)
class ServiceScope:
    owner: str = field(repr=False)
    workspace: Path = field(repr=False)

    def __post_init__(self) -> None:
        if (
            not isinstance(self.owner, str)
            or not self.owner.strip()
            or len(self.owner) > 200
            or "\x00" in self.owner
        ):
            raise ValueError("Invalid service owner")
        object.__setattr__(self, "workspace", self.workspace.resolve())

    @property
    def key(self) -> str:
        return hashlib.sha256(
            json.dumps(
                [self.owner, str(self.workspace)], ensure_ascii=False, separators=(",", ":")
            ).encode()
        ).hexdigest()


@dataclass(frozen=True, slots=True)
class Route:
    instance_id: str
    conversation_id: str
    route_id: str
    scope_version: int
    route_version: int
    scope_id: str


class AdapterFailure(RuntimeError):
    """Adapters may propagate only fixed, explicitly safe protocol failures."""


@dataclass(frozen=True, slots=True)
class Principal:
    """Trusted adapter identity; not a logical memory/service owner."""

    subject: str = field(repr=False)
    private: bool
    capabilities: frozenset[str]


@dataclass(frozen=True, slots=True)
class PreparedSource:
    instance_id: str
    kind: Literal["telegram", "web"]
    principal: Principal
    binding_ref: str = field(repr=False)
    peer_ref: str = field(repr=False)
    target_ref: str = field(repr=False)
    legacy_binding: LegacyBinding | None = field(default=None, repr=False)


@dataclass(frozen=True, slots=True)
class VerifiedInbound:
    """No caller-controlled owner, route, source or approval outcome fields."""

    external_id: str
    operation: str
    text: str = field(default="", repr=False)
    page: int = 1
    rejection: str | None = field(default=None, repr=False)


@dataclass(frozen=True, slots=True)
class IngressReceipt:
    status: Literal["accepted", "duplicate", "conflict", "rejected", "closed"]
    event_id: int | None = None


@dataclass(frozen=True, slots=True)
class SendOutcome:
    status: Literal["sent", "refused", "retry_after", "uncertain", "fatal"]
    diagnostic: str = ""  # fixed adapter classification only, never raw transport details
    retry_after: int | None = None
    uncertain: bool = False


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
    origin_instance: str = DEFAULT_INSTANCE
    conversation_id: str = DEFAULT_CONVERSATION
    route_id: str = DEFAULT_ROUTE
    parent_run_id: int | None = None

    @property
    def batchable(self) -> bool:
        text = self.payload.get("text")
        return (
            self.source in {"telegram", "web"}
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
    origin_instance: str = DEFAULT_INSTANCE
    conversation_id: str = DEFAULT_CONVERSATION
    route_id: str = DEFAULT_ROUTE
