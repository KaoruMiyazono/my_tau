"""Ordered, event-driven session persistence using Tau's canonical entries."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from os import SEEK_END
from pathlib import Path
from typing import Literal, cast

from tau_agent.events import AgentEvent, MessageEndEvent
from tau_agent.messages import AgentMessage, AssistantMessage, ToolResultMessage, Usage
from tau_agent.session import (
    CompactionEntry,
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
from tau_agent.types import JSONValue
from tau_personal.persistence.projection import (
    CompactionPlan,
    compaction_batch,
    history_messages,
    plan_compaction,
    projected_messages,
    validate_compaction,
)
from tau_personal.persistence.summary import (
    SUMMARY_NAMESPACE,
    SummaryFinish,
    SummaryStartRecord,
    summary_attempts,
)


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
        self._publishing = False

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
        return projected_messages(self._entries)

    @property
    def history_messages(self) -> tuple[AgentMessage, ...]:
        """All committed original messages, including those outside model context."""
        return history_messages(self._entries)

    @property
    def context_entry_ids(self) -> tuple[str, ...]:
        return SessionState.from_entries(self._entries).context_entry_ids

    @property
    def compaction_count(self) -> int:
        return sum(isinstance(entry, CompactionEntry) for entry in self._entries)

    @property
    def accounting_messages(self) -> tuple[AgentMessage, ...]:
        result: list[AgentMessage] = []
        for entry in self._entries:
            if isinstance(entry, MessageEntry):
                result.append(entry.message.model_copy(deep=True))
            elif (
                isinstance(entry, CustomEntry)
                and entry.namespace == SUMMARY_NAMESPACE
                and entry.data.get("phase") == "finished"
            ):
                result.append(SummaryFinish.model_validate(entry.data).accounting_message())
        return tuple(result)

    @property
    def summary_count(self) -> int:
        return len(summary_attempts(self._entries))

    async def start_summary(self, start: SummaryStartRecord) -> str:
        if self._pending or self.error is not None or self._publishing:
            raise SessionPersistenceError("Summary accounting is unavailable")
        if start.source_head_id != self._entries[-1].id:
            raise ValueError("Summary checkpoint is stale")
        entry = CustomEntry(
            parent_id=self._entries[-1].id,
            namespace=SUMMARY_NAMESPACE,
            data=cast(dict[str, JSONValue], start.model_dump(mode="json")),
        )
        summary_attempts([*self._entries, entry], validate_sources=True)
        self._queue(entry)
        await self.flush()
        return entry.id

    async def finish_summary(self, finish: SummaryFinish) -> None:
        attempt = summary_attempts(self._entries).get(finish.attempt_id)
        if attempt is None or attempt.finish is not None:
            raise SessionPersistenceError("Summary attempt cannot be settled twice")
        self._queue(
            CustomEntry(
                namespace=SUMMARY_NAMESPACE,
                data=cast(dict[str, JSONValue], finish.model_dump(mode="json")),
            )
        )
        await self.flush()

    def plan_compaction(
        self,
        first_kept_entry_id: str,
        *,
        policy_version: Literal[1, 2] = 1,
    ) -> CompactionPlan:
        if self._pending or self.error is not None or self._publishing:
            raise SessionPersistenceError("Resolve pending session writes before planning")
        return plan_compaction(self._entries, first_kept_entry_id, policy_version=policy_version)

    async def publish_compaction(
        self,
        plan: CompactionPlan,
        summary: str,
        *,
        tokens_before: int,
        validate_projection: Callable[[tuple[AgentMessage, ...]], None],
        attempt_id: str | None = None,
        usage: Usage | None = None,
    ) -> CompactionEntry:
        """Publish one atomic checkpoint, reconciling cancellation/lost ACKs once.

        A failed uncommitted publication is never queued for a future run. If
        cancellation races with a confirmed commit, adopt it before propagating
        cancellation. Partial/unknown writes block execution, not repair/replay.
        """
        if self._pending or self.error is not None or self._publishing:
            raise SessionPersistenceError("Session is unavailable for compaction")
        batch = compaction_batch(
            self._entries,
            plan,
            summary,
            tokens_before=tokens_before,
            attempt_id=attempt_id,
            usage=usage,
        )
        validate_projection(projected_messages([*self._entries, *batch]))
        self._publishing = True
        try:
            if await read_complete_history(self._storage) != self._entries:
                raise self._reject("Session changed before compaction publication")
            write_error: Exception | asyncio.CancelledError | None = None
            try:
                await self._storage.append_batch(batch)
            except (Exception, asyncio.CancelledError) as exc:
                write_error = exc
            # Even repeated caller cancellation must wait for commit resolution.
            reading = asyncio.create_task(read_complete_history(self._storage))
            cancelled = isinstance(write_error, asyncio.CancelledError)
            while not reading.done():
                try:
                    await asyncio.shield(reading)
                except asyncio.CancelledError:
                    cancelled = True
            durable = reading.result()
            expected = [*self._entries, *batch]
            committed = durable == expected
            if committed:
                self._entries = [entry.model_copy(deep=True) for entry in expected]
                self.error = None
            elif durable != self._entries:
                raise self._reject("Compaction commit is partial or changed outside this owner")
            if cancelled:
                raise asyncio.CancelledError
            if not committed:
                raise self._reject(
                    "Compaction was not committed; restore before retrying"
                ) from write_error
            return batch[0].model_copy(deep=True)
        except Exception as exc:
            if isinstance(exc, SessionPersistenceError):
                self.error = exc
                raise
            raise self._reject("Cannot confirm compaction publication; preserve history") from exc
        finally:
            self._publishing = False

    async def prepare(self, *, model: str) -> None:
        """Resolve old writes and crash-tail repairs before admitting new input."""
        await self.flush()
        self._validate()
        for attempt_id, attempt in summary_attempts(self._entries).items():
            if attempt.finish is None:
                await self.finish_summary(
                    SummaryFinish(attempt_id=attempt_id, status="interrupted")
                )
        messages = self.history_messages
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
        if self._publishing:
            raise SessionPersistenceError("Compaction owns the session writer")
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
        if self._publishing:
            raise SessionPersistenceError("Compaction owns the session writer")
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
            if index >= 2:
                if isinstance(entry, CompactionEntry):
                    try:
                        if index + 1 >= len(entries):
                            raise ValueError("Missing compaction checkpoint receipt")
                        validate_compaction(entries[:index], entry, entries[index + 1])
                        # Hidden original tool damage cannot be masked by a summary.
                        if repair_tool_history(history_messages(entries[:index])).changed:
                            raise ValueError("Compaction covers unsettled original tool history")
                    except ValueError as exc:
                        raise self._reject("Invalid personal compaction checkpoint") from exc
                elif isinstance(entry, CustomEntry):
                    if entry.namespace != SUMMARY_NAMESPACE and not isinstance(
                        entries[index - 1], CompactionEntry
                    ):
                        raise self._reject("Unpaired compaction checkpoint receipt")
                elif not isinstance(entry, MessageEntry | ModelChangeEntry):
                    raise self._reject("Unsupported personal-agent session entry")
            seen.add(entry.id)
            previous_id = entry.id
        try:
            summary_attempts(entries, validate_sources=True)
        except ValueError as exc:
            raise self._reject("Invalid summary accounting history") from exc

    def _reject(self, message: str) -> SessionPersistenceError:
        error = SessionPersistenceError(message)
        self.error = error
        return error
