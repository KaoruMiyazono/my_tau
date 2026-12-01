"""Ordered, event-driven session persistence using Tau's canonical entries."""

from __future__ import annotations

from os import SEEK_END
from pathlib import Path

from tau_agent.events import AgentEvent, MessageEndEvent
from tau_agent.messages import AgentMessage, AssistantMessage, ToolResultMessage
from tau_agent.session import (
    CustomEntry,
    JsonlSessionStorage,
    MessageEntry,
    ModelChangeEntry,
    SessionEntry,
    SessionInfoEntry,
    SessionState,
    SessionStorage,
)
from tau_agent.tool_history import repair_tool_history


class SessionPersistenceError(RuntimeError):
    """History could not be reliably read or saved; never implies a new session."""


async def read_complete_history(storage: SessionStorage) -> list[SessionEntry]:
    """Reject an unterminated final row before Tau's batch concatenates bytes."""
    entries = await storage.read_all()
    if entries and isinstance(storage, JsonlSessionStorage):
        with storage.path.open("rb") as file:
            file.seek(-1, SEEK_END)
            if file.read(1) != b"\n":
                raise SessionPersistenceError("Session history has an unterminated final row")
    return entries


class SessionJournal:
    """One single-writer linear history, not a coding-session replacement.

    Pending entries keep their IDs across retries. An append_batch() can become
    visible before raising, so every flush first reconciles the exact durable
    prefix. Batches preserve existing history bytes, though JsonlSessionStorage
    implements atomic batches with file replacement rather than physical append.
    """

    def __init__(self, storage: SessionStorage, entries: list[SessionEntry], *, cwd: Path) -> None:
        self._storage = storage
        self._entries = [entry.model_copy(deep=True) for entry in entries]
        self._pending: list[SessionEntry] = []
        self._cwd = cwd
        # Retain original event objects until the next run to prevent id reuse.
        self._seen: dict[int, AgentMessage] = {}
        self._turn_results: dict[str, ToolResultMessage] = {}
        self.error: SessionPersistenceError | None = None

    @classmethod
    async def load(
        cls,
        storage: SessionStorage,
        *,
        cwd: Path,
        model: str,
        session_id: str | None = None,
    ) -> SessionJournal:
        try:
            entries = await read_complete_history(storage)
        except Exception as exc:
            raise SessionPersistenceError(
                "Cannot read session history; preserve it for inspection"
            ) from exc
        journal = cls(storage, entries, cwd=cwd)
        if not entries:
            info = SessionInfoEntry(cwd=str(cwd))
            if session_id is not None:
                info.id = session_id
            journal._queue(info)
            journal._queue(CustomEntry(namespace="tau.personal", data={"version": 1}))
            journal._queue(ModelChangeEntry(model=model))
            await journal.flush()
        journal._validate(session_id=session_id)
        await journal.prepare(model=model)
        return journal

    @property
    def session_id(self) -> str:
        return self._entries[0].id

    @property
    def messages(self) -> tuple[AgentMessage, ...]:
        state = SessionState.from_entries(self._entries)
        # The live Harness and callers must not mutate the durable snapshots.
        return tuple(message.model_copy(deep=True) for message in state.messages)

    async def prepare(self, *, model: str) -> None:
        """Resolve old writes and crash-tail repairs before admitting new input."""
        await self.flush()
        self._validate()
        messages = self.messages
        repair = repair_tool_history(messages)
        if repair.changed:
            if repair.messages[: len(messages)] != messages:
                raise self._reject(
                    "Unsupported non-tail tool history damage; preserve history for inspection"
                )
            for message in repair.messages[len(messages) :]:
                self._queue(MessageEntry(message=message))
        state = SessionState.from_entries(self._entries)
        if state.model != model:
            self._queue(ModelChangeEntry(model=model))
        await self.flush()
        self._seen.clear()
        self._turn_results.clear()

    async def on_event(self, event: AgentEvent) -> None:
        if not isinstance(event, MessageEndEvent):
            return
        message = event.message
        if id(message) in self._seen:
            await self.flush()
            return
        self._seen[id(message)] = message
        if isinstance(message, AssistantMessage):
            self._turn_results.clear()
        elif isinstance(message, ToolResultMessage):
            if message.tool_call_id in self._turn_results:
                # Cancellation can synthesize a repair after a real result's
                # write committed but before the loop appended it in memory.
                # Keep that original result, not a conflicting second result.
                await self.flush()
                return
            self._turn_results[message.tool_call_id] = message
        self._queue(MessageEntry(message=message.model_copy(deep=True)))
        await self.flush()

    async def flush(self) -> None:
        """Append pending entries once, detecting partial commits or other writers."""
        try:
            durable = await read_complete_history(self._storage)
            committed_count = len(self._entries)
            if durable[:committed_count] != self._entries or len(durable) < committed_count:
                raise self._reject("Session history changed outside this owner")
            extra = durable[committed_count:]
            if len(extra) > len(self._pending) or extra != self._pending[: len(extra)]:
                raise self._reject("Session history has an unexpected writer or entry")
            self._entries.extend(entry.model_copy(deep=True) for entry in extra)
            del self._pending[: len(extra)]
            if self._pending:
                batch = tuple(self._pending)
                await self._storage.append_batch(batch)
                self._entries.extend(entry.model_copy(deep=True) for entry in batch)
                self._pending.clear()
        except SessionPersistenceError as exc:
            self.error = exc
            raise
        except Exception as exc:
            error = self._reject("Session persistence failed; pending writes must be reconciled")
            raise error from exc
        self.error = None

    def _queue(self, entry: SessionEntry) -> None:
        previous = (
            self._pending[-1] if self._pending else self._entries[-1] if self._entries else None
        )
        entry.parent_id = previous.id if previous is not None else None
        self._pending.append(entry)

    def _validate(self, *, session_id: str | None = None) -> None:
        entries = self._entries
        if len(entries) < 3 or not isinstance(entries[0], SessionInfoEntry):
            raise self._reject("Not a personal-agent session")
        info = entries[0]
        if info.cwd != str(self._cwd):
            raise self._reject("Session workspace differs from the configured workspace")
        if session_id is not None and info.id != session_id:
            raise self._reject("Session identity does not match its route")
        marker = entries[1]
        if (
            not isinstance(marker, CustomEntry)
            or marker.namespace != "tau.personal"
            or type(marker.data.get("version")) is not int
            or marker.data != {"version": 1}
        ):
            raise self._reject("Unsupported personal-agent session version")
        previous_id: str | None = None
        seen: set[str] = set()
        for index, entry in enumerate(entries):
            if entry.id in seen or entry.parent_id != previous_id:
                raise self._reject("Session must be a linear history with unique entry IDs")
            if index >= 2 and not isinstance(entry, MessageEntry | ModelChangeEntry):
                raise self._reject("Unsupported personal-agent session entry")
            seen.add(entry.id)
            previous_id = entry.id

    def _reject(self, message: str) -> SessionPersistenceError:
        error = SessionPersistenceError(message)
        self.error = error
        return error
