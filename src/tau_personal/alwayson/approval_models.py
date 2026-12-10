"""Approval persistence contracts; not Native execution capabilities or authentication."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal

from tau_personal.alwayson.models import Principal, Route

PolicyMode = Literal["allow", "ask", "deny"]
Decision = Literal["approve", "deny", "cancel"]


class ApprovalFailure(RuntimeError):
    def __init__(self, code: str = "invalid") -> None:
        self.code = (
            code
            if code
            in {
                "invalid",
                "scope",
                "contract",
                "conflict",
                "capacity",
                "tampered",
                "stale",
                "not_ready",
                "unresolved",
                "reserved",
                "permission",
                "not_found",
                "clock",
            }
            else "invalid"
        )
        super().__init__("Approval operation refused: " + self.code)


@dataclass(frozen=True, slots=True)
class ToolIdentity:
    """Trusted local metadata only; P5 still must prove actual executor/Host identity."""

    name: str
    schema_hash: str
    revision: str
    label: str


@dataclass(frozen=True, slots=True)
class Rule:
    mode: PolicyMode
    revision: int


@dataclass(frozen=True, slots=True)
class FreezeContext:
    run_id: int
    route: Route
    mode: str
    native_session_id: str
    native_anchor_id: str
    tool_name: str
    tool_call_id: str
    tool_schema_hash: str
    executor_revision: str
    policy_revision: int
    requested_at: str
    expires_at: str
    request_nonce: str


@dataclass(frozen=True, slots=True)
class FrozenCall:
    envelope: str = field(repr=False)
    digest: str


@dataclass(frozen=True, slots=True)
class ApprovalActor:
    owner: str = field(repr=False)
    principal: Principal = field(repr=False)
    route: Route


@dataclass(frozen=True, slots=True)
class ApprovalRow:
    run_id: int
    status: str
    version: int
    tool_name: str
    expires_at: str
    ready: bool
    code: str | None = field(default=None, repr=False)
    summary: str | None = field(default=None, repr=False)
    label: str | None = None


@dataclass(frozen=True, slots=True)
class DeadlineAction:
    run_id: int
    action: Literal["remind", "expired"]
    version: int
