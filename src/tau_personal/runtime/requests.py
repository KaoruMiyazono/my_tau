"""Request identity, outcomes and a single-writer durable deduplication log."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from enum import StrEnum
from typing import Literal
from uuid import UUID

from tau_agent.session import CustomEntry, JsonlSessionStorage, SessionEntry, SessionStorage
from tau_agent.types import JSONValue
from tau_personal.persistence.session import SessionPersistenceError, read_complete_history
from tau_personal.runtime.diagnostics import RequestDiagnostic


def _digest(parts: list[str]) -> str:
    return hashlib.sha256(json.dumps(parts, ensure_ascii=False).encode()).hexdigest()


@dataclass(frozen=True, slots=True)
class RequestIdentity:
    platform: str
    conversation_key: str
    message_id: str

    def __post_init__(self) -> None:
        for value, limit in [
            (self.platform, 64),
            (self.conversation_key, 200),
            (self.message_id, 128),
        ]:
            if not isinstance(value, str) or not value.strip() or len(value) > limit:
                raise ValueError("Request identity fields must be nonempty bounded strings")

    @property
    def token(self) -> str:
        return _digest([self.platform, self.conversation_key, self.message_id])

    def to_data(self) -> dict[str, JSONValue]:
        return {
            "platform": self.platform,
            "conversation_key": self.conversation_key,
            "message_id": self.message_id,
        }


@dataclass(frozen=True, slots=True)
class AgentRequest:
    identity: RequestIdentity
    text: str
    kind: Literal["prompt", "cancel", "compact"] = "prompt"

    def __post_init__(self) -> None:
        if self.kind not in {"prompt", "cancel", "compact"} or not isinstance(self.text, str):
            raise ValueError("Unsupported request kind or text")
        if self.kind in {"cancel", "compact"} and self.text:
            raise ValueError("Control requests have no prompt text")

    @property
    def digest(self) -> str:
        return _digest([self.kind, self.text])


class OutcomeStatus(StrEnum):
    SUCCEEDED = "succeeded"
    MODEL_ERROR = "model_error"
    COMPACTION_REJECTED = "compaction_rejected"
    STORAGE_ERROR = "storage_error"
    CONTEXT_LIMIT = "context_limit"
    TIMEOUT = "timeout"
    CANCELLED = "cancelled"
    FAILED = "failed"
    NOT_RUN = "not_run"
    INTERRUPTED = "interrupted"
    CANCEL_REQUESTED = "cancel_requested"
    IDLE = "idle"


@dataclass(frozen=True, slots=True)
class RequestOutcome:
    identity: RequestIdentity
    session_id: str
    status: OutcomeStatus
    # In-process completions carry replies; compaction refusals use fixed safe text.
    # The dedup log never duplicates text, reasoning, provider errors or credentials.
    reply: str | None = None
    # In-process metadata; existing ledger schema remains status-only.
    diagnostic: RequestDiagnostic | None = None

#  _Claim 是 RequestLedger 内部用来表示“一条请求的登记状态”的小数据对象。它不是请求任务本身，也不是返回给调用者的 Ticket。
@dataclass(slots=True)
class _Claim:
    identity: RequestIdentity
    kind: str
    digest: str
    session_id: str
    target: str | None
    started: bool = False
    status: OutcomeStatus | None = None


class RequestLedgerError(SessionPersistenceError):
    """Admission/settlement cannot be trusted; the worker must fail closed."""


class RequestLedger:
    """Append-only accepted/started/finished records, not an executable queue.

    Keys are retained for the lifetime of the log. On restart, unstarted claims
    become NOT_RUN and started claims become INTERRUPTED. Neither is replayed.
    """

    def __init__(self, storage: SessionStorage, conversation_key: str) -> None:
        self._storage = storage
        self.conversation_key = conversation_key
        self._entries: list[SessionEntry] = []
        self.claims: dict[str, _Claim] = {}

    @classmethod
    async def load(cls, storage: SessionStorage, conversation_key: str) -> RequestLedger:
        ledger = cls(storage, conversation_key)
        try:
            if isinstance(storage, JsonlSessionStorage):
                storage.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            entries = await read_complete_history(storage)
            if isinstance(storage, JsonlSessionStorage) and storage.path.exists() and not entries:
                raise RequestLedgerError(
                    "Existing request history is empty; preserve it for inspection"
                )
            if entries:
                ledger._replay(entries)
                ledger._entries = [entry.model_copy(deep=True) for entry in entries]
            else:
                await ledger._append({"version": 1, "conversation_key": conversation_key})
            for claim in ledger.claims.values():
                if claim.status is None:
                    status = (
                        OutcomeStatus.INTERRUPTED
                        if claim.started or claim.kind == "cancel"
                        else OutcomeStatus.NOT_RUN
                    )
                    await ledger.finish(claim.identity, status)
        except Exception as exc:
            raise RequestLedgerError(
                "Cannot load request history; no requests may execute"
            ) from exc
        return ledger

    async def accept(
        self, request: AgentRequest, session_id: str, target: str | None = None
    ) -> _Claim:
        if request.identity.token in self.claims:
            raise RequestLedgerError("Request already claimed")
        await self._append(
            {
                "phase": "accepted",
                "request": request.identity.to_data(),
                "kind": request.kind,
                "digest": request.digest,
                "session_id": session_id,
                "target": target,
            }
        )
        claim = _Claim(request.identity, request.kind, request.digest, session_id, target)
        self.claims[request.identity.token] = claim
        return claim

    async def start(self, identity: RequestIdentity) -> None:
        claim = self.claims[identity.token]
        if claim.kind not in {"prompt", "compact"} or claim.started or claim.status is not None:
            raise RequestLedgerError("Invalid request start transition")
        await self._append({"phase": "started", "request": identity.to_data()})
        claim.started = True

    async def finish(self, identity: RequestIdentity, status: OutcomeStatus) -> None:
        claim = self.claims[identity.token]
        self._validate_finish(claim, status)
        await self._append(
            {"phase": "finished", "request": identity.to_data(), "status": status.value}
        )
        claim.status = status

    async def _append(self, data: dict[str, JSONValue]) -> None:
        entry = CustomEntry(
            parent_id=self._entries[-1].id if self._entries else None,
            namespace="tau.personal.requests",
            data=data,
        )
        try:
            if await read_complete_history(self._storage) != self._entries:
                raise RequestLedgerError("Request history changed outside this owner")
            try:
                await self._storage.append_batch((entry,))
            except Exception:
                # Resolve an ACK lost after commit using this exact stable ID.
                # A missing or unknown row is not permission to execute anyway.
                if await read_complete_history(self._storage) != [*self._entries, entry]:
                    raise
            self._entries.append(entry.model_copy(deep=True))
        except Exception as exc:
            raise RequestLedgerError("Request history write was not confirmed") from exc

    def _replay(self, entries: list[SessionEntry]) -> None:
        previous: str | None = None
        seen: set[str] = set()
        for index, entry in enumerate(entries):
            if (
                not isinstance(entry, CustomEntry)
                or entry.namespace != "tau.personal.requests"
                or entry.parent_id != previous
                or entry.id in seen
            ):
                raise RequestLedgerError("Invalid request log structure")
            seen.add(entry.id)
            previous = entry.id
            data = entry.data
            if index == 0:
                if type(data.get("version")) is not int or data != {
                    "version": 1,
                    "conversation_key": self.conversation_key,
                }:
                    raise RequestLedgerError("Wrong conversation or request log version")
                continue
            identity = self._identity(data.get("request"))
            if identity.conversation_key != self.conversation_key:
                raise RequestLedgerError("Request belongs to another conversation")
            phase = data.get("phase")
            if phase == "accepted":
                if (
                    set(data) != {"phase", "request", "kind", "digest", "session_id", "target"}
                    or identity.token in self.claims
                ):
                    raise RequestLedgerError("Invalid admission record")
                kind, digest, session_id, target = (
                    data["kind"],
                    data["digest"],
                    data["session_id"],
                    data["target"],
                )
                if (
                    kind not in {"prompt", "cancel", "compact"}
                    or not isinstance(kind, str)
                    or not self._hash(digest)
                    or not isinstance(digest, str)
                ):
                    raise RequestLedgerError("Invalid request kind or digest")
                if not isinstance(session_id, str) or UUID(session_id).hex != session_id:
                    raise RequestLedgerError("Invalid request session ID")
                if target is not None and (not isinstance(target, str) or not self._hash(target)):
                    raise RequestLedgerError("Invalid cancellation target")
                if kind != "cancel" and target is not None:
                    raise RequestLedgerError("Prompts cannot carry a cancellation target")
                self.claims[identity.token] = _Claim(identity, kind, digest, session_id, target)
            elif phase == "started":
                claim = self.claims.get(identity.token)
                if (
                    set(data) != {"phase", "request"}
                    or claim is None
                    or claim.kind not in {"prompt", "compact"}
                    or claim.started
                    or claim.status is not None
                ):
                    raise RequestLedgerError("Invalid started record")
                claim.started = True
            elif phase == "finished":
                claim = self.claims.get(identity.token)
                if (
                    set(data) != {"phase", "request", "status"}
                    or claim is None
                    or not isinstance(data["status"], str)
                ):
                    raise RequestLedgerError("Invalid finished record")
                status = OutcomeStatus(data["status"])
                self._validate_finish(claim, status)
                claim.status = status
            else:
                raise RequestLedgerError("Unknown request phase")

    @staticmethod
    def _validate_finish(claim: _Claim, status: OutcomeStatus) -> None:
        if claim.status is not None:
            raise RequestLedgerError("Request already finished")
        controls = {OutcomeStatus.CANCEL_REQUESTED, OutcomeStatus.IDLE}
        recovery = {OutcomeStatus.INTERRUPTED, OutcomeStatus.NOT_RUN}
        if status == OutcomeStatus.COMPACTION_REJECTED and claim.kind != "compact":
            raise RequestLedgerError("Only compact requests may carry a compaction refusal")
        if claim.kind == "cancel" and status not in controls | recovery:
            raise RequestLedgerError("Invalid control outcome")
        if claim.kind in {"prompt", "compact"} and (
            status in controls or not claim.started and status not in recovery
        ):
            raise RequestLedgerError("Invalid prompt outcome")

    @staticmethod
    def _identity(data: JSONValue) -> RequestIdentity:
        if not isinstance(data, dict) or set(data) != {
            "platform",
            "conversation_key",
            "message_id",
        }:
            raise RequestLedgerError("Invalid request identity")
        platform, conversation, message_id = (
            data["platform"],
            data["conversation_key"],
            data["message_id"],
        )
        if (
            not isinstance(platform, str)
            or not isinstance(conversation, str)
            or not isinstance(message_id, str)
        ):
            raise RequestLedgerError("Invalid request identity fields")
        return RequestIdentity(platform, conversation, message_id)

    @staticmethod
    def _hash(value: JSONValue) -> bool:
        return (
            isinstance(value, str)
            and len(value) == 64
            and all(char in "0123456789abcdef" for char in value)
        )
