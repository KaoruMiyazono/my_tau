import asyncio
from collections.abc import Sequence
from pathlib import Path
from typing import Literal

import pytest

from pi_event_helpers import assistant_done, assistant_error, assistant_start, tool_call_end
from tau_agent.events import AgentEvent, ToolExecutionStartEvent
from tau_agent.messages import AssistantMessage, TextContent, ThinkingContent, ToolCall
from tau_agent.provider_events import AssistantMessageEvent
from tau_agent.session import (
    CustomEntry,
    InMemorySessionStorage,
    JsonlSessionStorage,
    MessageEntry,
    SessionEntry,
    entry_to_json_line,
)
from tau_ai import FakeProvider
from tau_personal import (
    AgentRequest,
    ConversationWorker,
    OutcomeStatus,
    PersonalAgent,
    PersonalAgentConfig,
    PersonalSessionStore,
    RequestIdentity,
    RequestLedgerError,
    RequestOutcome,
    RequestTicket,
    WorkerEvent,
)


def _reply(text: str) -> list[AssistantMessageEvent]:
    return [assistant_start(), assistant_done(AssistantMessage(content=text))]


def _tool() -> list[AssistantMessageEvent]:
    call = ToolCall(id="read", name="read", arguments={"path": "unused"})
    return [
        assistant_start(),
        tool_call_end(call),
        assistant_done(AssistantMessage(content=[call])),
    ]


def _request(
    message_id: str, text: str = "learn Tau", *, kind: Literal["prompt", "cancel"] = "prompt"
) -> AgentRequest:
    return AgentRequest(
        RequestIdentity("telegram:fake-bot", "chat", message_id),
        text if kind == "prompt" else "",
        kind=kind,
    )


async def _worker(
    tmp_path: Path,
    provider: FakeProvider,
    *,
    session_storage: InMemorySessionStorage | None = None,
    receipts: InMemorySessionStorage | None = None,
    max_pending: int = 8,
    timeout: float = 180,
    context_limit: int = 200_000,
) -> tuple[PersonalAgent, ConversationWorker]:
    agent = await PersonalAgent.load(
        PersonalAgentConfig(
            model="fake", cwd=tmp_path, run_timeout_seconds=timeout, max_context_chars=context_limit
        ),
        provider=provider,
        storage=session_storage if session_storage is not None else InMemorySessionStorage(),
    )
    worker = await ConversationWorker.load(
        agent,
        conversation_key="chat",
        receipt_storage=receipts if receipts is not None else InMemorySessionStorage(),
        max_pending=max_pending,
    )
    return agent, worker


async def _wait(ticket: RequestTicket | None) -> RequestOutcome:
    assert ticket is not None
    return await asyncio.wait_for(ticket.wait(), timeout=5)


@pytest.mark.anyio
async def test_fifo_and_bounded_queue(tmp_path: Path) -> None:
    provider = FakeProvider([_tool(), _reply("first"), _reply("second"), _reply("third")])
    agent, worker = await _worker(tmp_path, provider, max_pending=2)
    started, release = asyncio.Event(), asyncio.Event()

    async def block(event: AgentEvent) -> None:
        if isinstance(event, ToolExecutionStartEvent):
            started.set()
            await release.wait()

    agent.subscribe(block)
    async with worker:
        first = await worker.submit(_request("1", "one"))
        await asyncio.wait_for(started.wait(), timeout=5)
        second = await worker.submit(_request("2", "two"))
        third = await worker.submit(_request("3", "three"))
        assert worker.pending_count == 2
        rejected = await worker.submit(_request("4", "four"))
        assert rejected.status == "full"
        assert rejected.ticket is None
        duplicate = await worker.submit(_request("2", "two"))
        assert duplicate.status == "duplicate"
        assert duplicate.ticket is second.ticket
        release.set()
        assert (await _wait(first.ticket)).status == OutcomeStatus.SUCCEEDED
        assert (await _wait(second.ticket)).reply == "second"
        assert (await _wait(third.ticket)).reply == "third"
        assert len(provider.calls) == 4
        assert [message.text for message in agent.messages if message.role == "user"] == [
            "one",
            "two",
            "three",
        ]
        retry = await worker.submit(_request("4", "four"))
        assert retry.status == "accepted"  # full rejection did not consume its ID
        await _wait(retry.ticket)
        assert worker.is_running


@pytest.mark.anyio
async def test_cancel_bypasses_full_queue_and_duplicate_control_cannot_cancel_next_job(
    tmp_path: Path,
) -> None:
    provider = FakeProvider([_tool(), _tool(), _reply("second")])
    agent, worker = await _worker(tmp_path, provider, max_pending=1)
    starts: asyncio.Queue[None] = asyncio.Queue()
    release = asyncio.Event()

    async def block(event: AgentEvent) -> None:
        if isinstance(event, ToolExecutionStartEvent):
            starts.put_nowait(None)
            await release.wait()

    agent.subscribe(block)
    async with worker:
        first = await worker.submit(_request("1"))
        await asyncio.wait_for(starts.get(), timeout=5)
        second = await worker.submit(_request("2"))
        control = await worker.submit(_request("cancel-1", kind="cancel"))
        assert control.status == "accepted"
        assert (await _wait(control.ticket)).status == OutcomeStatus.CANCEL_REQUESTED
        assert (await _wait(first.ticket)).status == OutcomeStatus.CANCELLED
        await asyncio.wait_for(starts.get(), timeout=5)
        duplicate = await worker.submit(_request("cancel-1", kind="cancel"))
        assert duplicate.status == "duplicate"
        assert duplicate.ticket is control.ticket
        assert second.ticket is not None and not second.ticket.done
        release.set()
        assert (await _wait(second.ticket)).status == OutcomeStatus.SUCCEEDED
        assert worker.failure is None


class BrokenHistory(InMemorySessionStorage):
    fail = False

    async def append_batch(self, entries: Sequence[SessionEntry]) -> None:
        if self.fail and any(isinstance(entry, MessageEntry) for entry in entries):
            raise OSError("fake session disk unavailable")
        await super().append_batch(entries)


@pytest.mark.anyio
async def test_session_flush_errors_do_not_kill_worker_or_call_model_until_recovered(
    tmp_path: Path,
) -> None:
    history = BrokenHistory()
    provider = FakeProvider([_reply("recovered")])
    agent, worker = await _worker(tmp_path, provider, session_storage=history)
    history.fail = True
    async with worker:
        failed = await worker.submit(_request("1", "first"))
        assert (await _wait(failed.ticket)).status == OutcomeStatus.STORAGE_ERROR
        assert worker.is_running
        assert worker.failure is None
        assert worker.last_request_error is not None
        assert agent.persistence_error is not None
        assert not provider.calls
        blocked = await worker.submit(_request("2", "blocked"))
        assert (await _wait(blocked.ticket)).status == OutcomeStatus.STORAGE_ERROR
        assert worker.is_running and not provider.calls
        history.fail = False
        duplicate = await worker.submit(_request("1", "first"))
        assert duplicate.status == "duplicate"
        assert (await _wait(duplicate.ticket)).status == OutcomeStatus.STORAGE_ERROR
        recovered = await worker.submit(_request("3", "next"))
        assert (await _wait(recovered.ticket)).status == OutcomeStatus.SUCCEEDED
        assert [message.text for message in provider.calls[0][2]] == ["first", "next"]
        assert worker.is_running and worker.failure is None


@pytest.mark.anyio
async def test_provider_failure_and_unexpected_request_exception_are_isolated(
    tmp_path: Path,
) -> None:
    provider = FakeProvider(
        [
            [assistant_start(), assistant_error("fake provider error")],
            _reply("failed sink"),
            _reply("ok"),
        ]
    )
    agent, worker = await _worker(tmp_path, provider)
    async with worker:
        first = await worker.submit(_request("1"))
        outcome = await _wait(first.ticket)
        assert outcome.status == OutcomeStatus.MODEL_ERROR
        assert outcome.reply is None

        def fail(event: AgentEvent) -> None:
            if event.type == "message_end" and event.message.role == "assistant":
                raise RuntimeError("fake frontend failure")

        unsubscribe = agent.subscribe(fail)
        second = await worker.submit(_request("2"))
        assert (await _wait(second.ticket)).status == OutcomeStatus.FAILED
        assert worker.is_running
        unsubscribe()
        third = await worker.submit(_request("3"))
        assert (await _wait(third.ticket)).reply == "ok"
        assert worker.failure is None


@pytest.mark.anyio
async def test_timeout_and_context_limit_are_explicit_outcomes(tmp_path: Path) -> None:
    agent, worker = await _worker(
        tmp_path, FakeProvider([_tool(), _reply("after timeout")]), timeout=0.05
    )

    async def hang(event: AgentEvent) -> None:
        if isinstance(event, ToolExecutionStartEvent):
            await asyncio.Event().wait()

    agent.subscribe(hang)
    async with worker:
        first = await worker.submit(_request("1"))
        assert (await _wait(first.ticket)).status == OutcomeStatus.TIMEOUT
        second = await worker.submit(_request("2"))
        assert (await _wait(second.ticket)).status == OutcomeStatus.SUCCEEDED
        assert worker.is_running

    _, limited = await _worker(tmp_path, FakeProvider([_reply("x" * 1000)]), context_limit=600)
    async with limited:
        first = await limited.submit(_request("1"))
        assert (await _wait(first.ticket)).status == OutcomeStatus.CONTEXT_LIMIT
        second = await limited.submit(_request("2"))
        assert (await _wait(second.ticket)).status == OutcomeStatus.CONTEXT_LIMIT
        assert limited.is_running


@pytest.mark.anyio
async def test_waiter_cancellation_does_not_cancel_request_and_observer_failure_isolated(
    tmp_path: Path,
) -> None:
    agent, worker = await _worker(tmp_path, FakeProvider([_tool(), _reply("done")]))
    started, release = asyncio.Event(), asyncio.Event()

    async def block(event: AgentEvent) -> None:
        if isinstance(event, ToolExecutionStartEvent):
            started.set()
            await release.wait()

    agent.subscribe(block)
    events: list[WorkerEvent] = []
    worker.subscribe(events.append)

    def broken_observer(event: WorkerEvent) -> None:
        raise OSError("notification failed")

    worker.subscribe(broken_observer)
    async with worker:
        submitted = await worker.submit(_request("1"))
        await asyncio.wait_for(started.wait(), timeout=5)
        assert submitted.ticket is not None
        waiter = asyncio.create_task(submitted.ticket.wait())
        await asyncio.sleep(0)  # enter shield() before cancelling the waiting client
        waiter.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiter
        assert not submitted.ticket.done
        release.set()
        assert (await _wait(submitted.ticket)).reply == "done"
        assert worker.is_running and worker.failure is None
        assert worker.last_observer_error is not None
        assert [event.phase for event in events if event.identity is not None] == [
            "queued",
            "started",
            "finished",
        ]


@pytest.mark.anyio
async def test_shutdown_cancels_active_drops_pending_and_joins_cleanup(tmp_path: Path) -> None:
    agent, worker = await _worker(tmp_path, FakeProvider([_tool()]))
    started, cleaning, release = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def block(event: AgentEvent) -> None:
        if isinstance(event, ToolExecutionStartEvent):
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                cleaning.set()
                await release.wait()

    agent.subscribe(block)
    worker.start()
    first = await worker.submit(_request("1"))
    await asyncio.wait_for(started.wait(), timeout=5)
    second = await worker.submit(_request("2"))
    closer = asyncio.create_task(worker.aclose())
    await asyncio.wait_for(cleaning.wait(), timeout=5)
    closer.cancel()
    await asyncio.sleep(0)
    assert not closer.done()
    assert (await worker.submit(_request("3"))).status == "closed"
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(closer, timeout=5)
    await worker.aclose()
    assert (await _wait(first.ticket)).status == OutcomeStatus.CANCELLED
    assert (await _wait(second.ticket)).status == OutcomeStatus.NOT_RUN
    assert not agent.is_running and not worker.is_running


@pytest.mark.anyio
async def test_closing_active_request_with_empty_queue_does_not_lose_shutdown_wakeup(
    tmp_path: Path,
) -> None:
    agent, worker = await _worker(tmp_path, FakeProvider([_tool()]))
    started = asyncio.Event()

    async def block(event: AgentEvent) -> None:
        if isinstance(event, ToolExecutionStartEvent):
            started.set()
            await asyncio.Event().wait()

    agent.subscribe(block)
    worker.start()
    submitted = await worker.submit(_request("1"))
    await asyncio.wait_for(started.wait(), timeout=5)
    assert worker.pending_count == 0
    closing = asyncio.create_task(worker.aclose())
    done, _ = await asyncio.wait({closing}, timeout=2)
    if not done:
        worker._wake.set()  # unblock cleanup if this regression returns
    await asyncio.wait_for(closing, timeout=5)
    assert done, "empty-queue shutdown lost its wakeup"
    assert (await _wait(submitted.ticket)).status == OutcomeStatus.CANCELLED
    assert not agent.is_running


@pytest.mark.anyio
async def test_completed_duplicate_survives_worker_restart_without_model_or_tool_execution(
    tmp_path: Path,
) -> None:
    history, receipts = InMemorySessionStorage(), InMemorySessionStorage()
    provider = FakeProvider([_reply("done")])
    agent, worker = await _worker(tmp_path, provider, session_storage=history, receipts=receipts)
    async with worker:
        first = await worker.submit(_request("1"))
        assert (await _wait(first.ticket)).reply == "done"
    new_provider = FakeProvider([])
    _, restarted = await _worker(tmp_path, new_provider, session_storage=history, receipts=receipts)
    async with restarted:
        duplicate = await restarted.submit(_request("1"))
        assert duplicate.status == "duplicate"
        outcome = await _wait(duplicate.ticket)
        assert outcome.status == OutcomeStatus.SUCCEEDED
        assert outcome.reply is None  # no automatic redelivery from a request ledger
        assert not new_provider.calls
        conflict = await restarted.submit(_request("1", "changed body"))
        assert conflict.status == "conflict"
        assert not new_provider.calls


@pytest.mark.anyio
async def test_unfinished_claims_are_not_automatically_resumed(tmp_path: Path) -> None:
    history, receipts = InMemorySessionStorage(), InMemorySessionStorage()
    agent, worker = await _worker(
        tmp_path, FakeProvider([_tool()]), session_storage=history, receipts=receipts
    )
    started = asyncio.Event()

    async def block(event: AgentEvent) -> None:
        if isinstance(event, ToolExecutionStartEvent):
            started.set()
            await asyncio.Event().wait()

    agent.subscribe(block)
    worker.start()
    first = await worker.submit(_request("1"))
    await asyncio.wait_for(started.wait(), timeout=5)
    second = await worker.submit(_request("2"))
    crash_snapshot = [entry.model_copy(deep=True) for entry in await receipts.read_all()]
    await worker.aclose()
    new_provider = FakeProvider([])
    _, restarted = await _worker(
        tmp_path,
        new_provider,
        session_storage=history,
        receipts=InMemorySessionStorage(crash_snapshot),
    )
    async with restarted:
        old_running = await restarted.submit(_request("1"))
        old_queued = await restarted.submit(_request("2"))
        assert old_running.status == old_queued.status == "duplicate"
        assert (await _wait(old_running.ticket)).status == OutcomeStatus.INTERRUPTED
        assert (await _wait(old_queued.ticket)).status == OutcomeStatus.NOT_RUN
        assert not new_provider.calls
    assert first.ticket is not None and second.ticket is not None


@pytest.mark.anyio
async def test_identity_scope_invalid_input_and_safe_reply_projection(tmp_path: Path) -> None:
    message = AssistantMessage(
        content=[ThinkingContent(thinking="not for Telegram"), TextContent(text="visible")]
    )
    provider = FakeProvider(
        [[assistant_start(), assistant_done(message)], _reply("other platform")]
    )
    _, worker = await _worker(tmp_path, provider)
    async with worker:
        invalid = await worker.submit(_request("bad", "   "))
        assert invalid.status == "invalid"
        wrong_chat = await worker.submit(
            AgentRequest(RequestIdentity("telegram:fake-bot", "other", "1"), "hi")
        )
        assert wrong_chat.status == "invalid"
        idle = await worker.submit(_request("idle", kind="cancel"))
        assert (await _wait(idle.ticket)).status == OutcomeStatus.IDLE
        first = await worker.submit(_request("1"))
        assert (await _wait(first.ticket)).reply == "visible"
        other = await worker.submit(
            AgentRequest(RequestIdentity("other-bot", "chat", "1"), "hello")
        )
        assert other.status == "accepted"
        assert (await _wait(other.ticket)).reply == "other platform"
        assert len(provider.calls) == 2


class BrokenReceipts(InMemorySessionStorage):
    fail_phase: str | None = None
    after_commit = False

    async def append_batch(self, entries: Sequence[SessionEntry]) -> None:
        target = any(
            isinstance(entry, CustomEntry) and entry.data.get("phase") == self.fail_phase
            for entry in entries
        )
        if target and self.fail_phase is not None:
            if self.after_commit:
                await super().append_batch(entries)
            raise OSError("fake receipt disk failure")
        await super().append_batch(entries)


@pytest.mark.anyio
@pytest.mark.parametrize("phase", ["accepted", "started", "finished"])
@pytest.mark.parametrize("after_commit", [False, True])
async def test_admission_and_settlement_failures_are_visible_and_never_replay_tools(
    tmp_path: Path, phase: str, after_commit: bool
) -> None:
    receipts = BrokenReceipts()
    history = InMemorySessionStorage()
    provider = FakeProvider([_reply("done")])
    _, worker = await _worker(tmp_path, provider, session_storage=history, receipts=receipts)
    receipts.fail_phase, receipts.after_commit = phase, after_commit
    worker.start()
    submitted = await worker.submit(_request("1"))
    if after_commit:
        assert submitted.status == "accepted"
        assert (await _wait(submitted.ticket)).status == OutcomeStatus.SUCCEEDED
        assert len(provider.calls) == 1
        assert worker.is_running and worker.failure is None
        assert (await worker.submit(_request("1"))).status == "duplicate"
    else:
        if phase == "accepted":
            assert submitted.status == "unavailable" and submitted.ticket is None
        else:
            expected = OutcomeStatus.INTERRUPTED if phase == "finished" else OutcomeStatus.NOT_RUN
            assert (await _wait(submitted.ticket)).status == expected
        await asyncio.wait_for(worker.wait_stopped(), timeout=5)
        assert not worker.is_running
        assert isinstance(worker.failure, RequestLedgerError)
        assert worker.active_identity is None
        assert (await worker.submit(_request("new"))).status == "unavailable"
        assert len(provider.calls) == (1 if phase == "finished" else 0)
    await worker.aclose()
    rows = await receipts.read_all()
    assert len({entry.id for entry in rows}) == len(rows)
    if not after_commit and phase == "finished":
        receipts.fail_phase = None
        new_provider = FakeProvider([])
        _, restarted = await _worker(
            tmp_path, new_provider, session_storage=history, receipts=receipts
        )
        async with restarted:
            duplicate = await restarted.submit(_request("1"))
            assert duplicate.status == "duplicate"
            assert (await _wait(duplicate.ticket)).status == OutcomeStatus.INTERRUPTED
            assert not new_provider.calls


@pytest.mark.anyio
@pytest.mark.parametrize("after_commit", [False, True])
async def test_cancelled_admission_is_failed_closed_not_an_unowned_background_request(
    tmp_path: Path, after_commit: bool
) -> None:
    receipts = InMemorySessionStorage()
    provider = FakeProvider([])
    _, worker = await _worker(tmp_path, provider, receipts=receipts)
    entered = asyncio.Event()
    original = receipts.append_batch

    async def blocked(entries: Sequence[SessionEntry]) -> None:
        if any(
            isinstance(entry, CustomEntry) and entry.data.get("phase") == "accepted"
            for entry in entries
        ):
            if after_commit:
                await original(entries)
            entered.set()
            await asyncio.Event().wait()
        await original(entries)

    receipts.append_batch = blocked  # type: ignore[method-assign]
    worker.start()
    submitting = asyncio.create_task(worker.submit(_request("1")))
    await asyncio.wait_for(entered.wait(), timeout=5)
    submitting.cancel()
    with pytest.raises(asyncio.CancelledError):
        await submitting
    await asyncio.wait_for(worker.wait_stopped(), timeout=5)
    assert worker.failure is not None
    assert not provider.calls
    assert (await worker.submit(_request("2"))).status == "unavailable"
    await worker.aclose()
    receipts.append_batch = original  # type: ignore[method-assign]
    _, restarted = await _worker(tmp_path, FakeProvider([_reply("new")]), receipts=receipts)
    async with restarted:
        replay = await restarted.submit(_request("1"))
        assert replay.status == ("duplicate" if after_commit else "accepted")
        assert (await _wait(replay.ticket)).status == (
            OutcomeStatus.NOT_RUN if after_commit else OutcomeStatus.SUCCEEDED
        )


@pytest.mark.anyio
async def test_background_worker_exception_is_supervised_and_pending_tickets_resolved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, worker = await _worker(tmp_path, FakeProvider([]))

    async def crashed() -> None:
        raise RuntimeError("fake unexpected worker crash")

    monkeypatch.setattr(worker, "_serve", crashed)
    worker.start()
    submitted = await worker.submit(_request("1"))
    await asyncio.wait_for(worker.wait_stopped(), timeout=5)
    assert isinstance(worker.failure, RuntimeError)
    assert "fake unexpected worker crash" in str(worker.failure)
    assert (await _wait(submitted.ticket)).status == OutcomeStatus.NOT_RUN
    assert (await worker.submit(_request("2"))).status == "unavailable"
    await worker.aclose()


@pytest.mark.anyio
async def test_external_worker_cancellation_is_not_mistaken_for_user_cancel(tmp_path: Path) -> None:
    agent, worker = await _worker(tmp_path, FakeProvider([_tool()]))
    started = asyncio.Event()

    async def block(event: AgentEvent) -> None:
        if isinstance(event, ToolExecutionStartEvent):
            started.set()
            await asyncio.Event().wait()

    agent.subscribe(block)
    worker.start()
    submitted = await worker.submit(_request("1"))
    await asyncio.wait_for(started.wait(), timeout=5)
    # Simulate supervisor/event-loop cancellation, not the public cancel command.
    assert worker._runner is not None
    worker._runner.cancel()
    await asyncio.wait_for(worker.wait_stopped(), timeout=5)
    assert isinstance(worker.failure, asyncio.CancelledError)
    assert (await _wait(submitted.ticket)).status == OutcomeStatus.INTERRUPTED
    assert not agent.is_running
    await worker.aclose()


@pytest.mark.anyio
async def test_fake_delivery_failure_never_reexecutes_side_effect(tmp_path: Path) -> None:
    call = ToolCall(id="effect", name="bash", arguments={"command": "printf x >> counter"})
    provider = FakeProvider(
        [
            [
                assistant_start(),
                tool_call_end(call),
                assistant_done(AssistantMessage(content=[call])),
            ],
            _reply("ready to send"),
        ]
    )
    _, worker = await _worker(tmp_path, provider)
    async with worker:
        first = await worker.submit(_request("1", "append once"))
        assert (await _wait(first.ticket)).reply == "ready to send"
        with pytest.raises(OSError):
            raise OSError("fake Telegram send failure")
        duplicate = await worker.submit(_request("1", "append once"))
        assert duplicate.status == "duplicate"
        assert (await _wait(duplicate.ticket)).reply == "ready to send"
        assert (tmp_path / "counter").read_text() == "x"
        assert len(provider.calls) == 2


@pytest.mark.anyio
async def test_real_jsonl_dedup_survives_new_session_and_does_not_store_text(
    tmp_path: Path,
) -> None:
    store = PersonalSessionStore(tmp_path / "data")
    config = PersonalAgentConfig(model="fake", cwd=tmp_path)
    provider = FakeProvider([_reply("PRIVATE_REPLY")])
    agent = await store.open("chat", config=config, provider=provider)
    receipt_storage = store.request_storage("chat")
    worker = await ConversationWorker.load(
        agent, conversation_key="chat", receipt_storage=receipt_storage
    )
    async with worker:
        first = await worker.submit(_request("1", "PRIVATE_PROMPT"))
        assert (await _wait(first.ticket)).status == OutcomeStatus.SUCCEEDED
    text = "".join(entry_to_json_line(entry) for entry in await receipt_storage.read_all())
    assert receipt_storage.path.read_text() == text
    assert "PRIVATE_REPLY" not in text and "PRIVATE_PROMPT" not in text
    assert receipt_storage.path.parent == store.root / "requests"
    assert len(receipt_storage.path.stem) == 64
    fresh_provider = FakeProvider([])
    fresh = await store.new("chat", config=config, provider=fresh_provider)
    assert fresh.session_id != agent.session_id
    restarted = await ConversationWorker.load(
        fresh, conversation_key="chat", receipt_storage=store.request_storage("chat")
    )
    async with restarted:
        duplicate = await restarted.submit(_request("1", "PRIVATE_PROMPT"))
        outcome = await _wait(duplicate.ticket)
        assert duplicate.status == "duplicate"
        assert outcome.session_id == agent.session_id
        assert outcome.reply is None
        assert not fresh_provider.calls


@pytest.mark.anyio
@pytest.mark.parametrize(
    "damage", ["truncated", "unterminated", "empty", "wrong-conversation", "invalid-transition"]
)
async def test_bad_request_log_is_rejected_before_any_execution(
    tmp_path: Path, damage: str
) -> None:
    path = tmp_path / "requests.jsonl"
    storage = JsonlSessionStorage(path)
    agent = await PersonalAgent.load(
        PersonalAgentConfig(model="fake", cwd=tmp_path),
        provider=FakeProvider([]),
        storage=InMemorySessionStorage(),
    )
    worker = await ConversationWorker.load(agent, conversation_key="chat", receipt_storage=storage)
    await worker.aclose()
    if damage == "truncated":
        with path.open("a") as file:
            file.write('{"bad":')
    elif damage == "unterminated":
        path.write_bytes(path.read_bytes().removesuffix(b"\n"))
    elif damage == "empty":
        path.write_bytes(b"")
    elif damage == "invalid-transition":
        rows = await storage.read_all()
        await storage.append(
            CustomEntry(
                parent_id=rows[-1].id,
                namespace="tau.personal.requests",
                data={"phase": "started", "request": _request("missing").identity.to_data()},
            )
        )
    before = path.read_bytes()
    with pytest.raises(RequestLedgerError):
        await ConversationWorker.load(
            agent,
            conversation_key="other" if damage == "wrong-conversation" else "chat",
            receipt_storage=JsonlSessionStorage(path),
        )
    assert path.read_bytes() == before
    assert not agent.is_running


@pytest.mark.anyio
async def test_one_conversations_storage_failure_does_not_stop_another_worker(
    tmp_path: Path,
) -> None:
    bad = BrokenHistory()
    _, first = await _worker(tmp_path, FakeProvider([]), session_storage=bad)
    _, second = await _worker(tmp_path, FakeProvider([_reply("healthy")]))
    bad.fail = True
    async with first, second:
        failed = await first.submit(_request("1"))
        assert (await _wait(failed.ticket)).status == OutcomeStatus.STORAGE_ERROR
        healthy = await second.submit(_request("1"))
        assert (await _wait(healthy.ticket)).reply == "healthy"
        assert first.is_running and second.is_running


@pytest.mark.anyio
async def test_completed_reply_cache_is_bounded_but_old_ids_still_deduplicate(
    tmp_path: Path,
) -> None:
    provider = FakeProvider([_reply("ok") for _ in range(257)])
    _, worker = await _worker(tmp_path, provider)
    async with worker:
        for index in range(257):
            submitted = await worker.submit(_request(str(index)))
            assert (await _wait(submitted.ticket)).status == OutcomeStatus.SUCCEEDED
        oldest = await worker.submit(_request("0"))
        assert oldest.status == "duplicate"
        assert (await _wait(oldest.ticket)).reply is None
        assert len(provider.calls) == 257


@pytest.mark.anyio
async def test_closed_and_not_started_workers_do_not_accept_requests(tmp_path: Path) -> None:
    _, worker = await _worker(tmp_path, FakeProvider([]))
    assert (await worker.submit(_request("1"))).status == "closed"
    await worker.aclose()
    assert (await worker.submit(_request("1"))).status == "closed"
    with pytest.raises(RuntimeError):
        worker.start()


@pytest.mark.anyio
async def test_async_observer_is_rejected_without_creating_an_unawaited_coroutine(
    tmp_path: Path,
) -> None:
    _, worker = await _worker(tmp_path, FakeProvider([_reply("ok")]))

    async def observer(event: WorkerEvent) -> None:
        pass

    with pytest.raises(TypeError, match="synchronous"):
        worker.subscribe(observer)  # type: ignore[arg-type]
    # A sync wrapper returning a coroutine is also rejected, and closed without
    # producing an unawaited-coroutine warning or killing the worker.
    worker.subscribe(lambda event: observer(event))  # type: ignore[arg-type,return-value]
    async with worker:
        submitted = await worker.submit(_request("1"))
        assert (await _wait(submitted.ticket)).reply == "ok"
        assert isinstance(worker.last_observer_error, TypeError)


@pytest.mark.anyio
async def test_close_before_dequeue_never_runs_accepted_pending_request(tmp_path: Path) -> None:
    provider = FakeProvider([])
    _, worker = await _worker(tmp_path, provider)
    worker.start()
    submitted = await worker.submit(_request("1"))
    await worker.aclose()
    assert (await _wait(submitted.ticket)).status == OutcomeStatus.NOT_RUN
    assert not provider.calls


@pytest.mark.anyio
async def test_unknown_admission_commit_does_not_execute_and_is_reserved_after_restart(
    tmp_path: Path,
) -> None:
    receipts = InMemorySessionStorage()
    provider = FakeProvider([])
    _, worker = await _worker(tmp_path, provider, receipts=receipts)
    original_append, original_read = receipts.append_batch, receipts.read_all
    fail_read = False

    async def lost_ack(entries: Sequence[SessionEntry]) -> None:
        nonlocal fail_read
        await original_append(entries)
        if any(
            isinstance(entry, CustomEntry) and entry.data.get("phase") == "accepted"
            for entry in entries
        ):
            fail_read = True
            raise OSError("lost admission ACK")

    async def unreadable() -> list[SessionEntry]:
        if fail_read:
            raise OSError("cannot confirm commit")
        return await original_read()

    receipts.append_batch = lost_ack  # type: ignore[method-assign]
    receipts.read_all = unreadable  # type: ignore[method-assign]
    worker.start()
    assert (await worker.submit(_request("1"))).status == "unavailable"
    await asyncio.wait_for(worker.wait_stopped(), timeout=5)
    assert not provider.calls
    assert isinstance(worker.failure, RequestLedgerError)
    await worker.aclose()
    receipts.append_batch = original_append  # type: ignore[method-assign]
    receipts.read_all = original_read  # type: ignore[method-assign]
    _, restarted = await _worker(tmp_path, FakeProvider([]), receipts=receipts)
    async with restarted:
        replay = await restarted.submit(_request("1"))
        assert replay.status == "duplicate"
        assert (await _wait(replay.ticket)).status == OutcomeStatus.NOT_RUN


@pytest.mark.anyio
async def test_unsettled_cancel_after_restart_never_targets_new_active_job(tmp_path: Path) -> None:
    history, receipts = InMemorySessionStorage(), InMemorySessionStorage()
    agent, worker = await _worker(
        tmp_path, FakeProvider([_tool()]), session_storage=history, receipts=receipts
    )
    started, settling = asyncio.Event(), asyncio.Event()

    async def block(event: AgentEvent) -> None:
        if isinstance(event, ToolExecutionStartEvent):
            started.set()
            await asyncio.Event().wait()

    agent.subscribe(block)
    original_append = receipts.append_batch

    async def block_control_finish(entries: Sequence[SessionEntry]) -> None:
        if any(
            isinstance(entry, CustomEntry)
            and entry.data.get("phase") == "finished"
            and entry.data.get("status") == "cancel_requested"
            for entry in entries
        ):
            settling.set()
            await asyncio.Event().wait()
        await original_append(entries)

    receipts.append_batch = block_control_finish  # type: ignore[method-assign]
    worker.start()
    first = await worker.submit(_request("1"))
    await asyncio.wait_for(started.wait(), timeout=5)
    control = asyncio.create_task(worker.submit(_request("cancel-1", kind="cancel")))
    await asyncio.wait_for(settling.wait(), timeout=5)
    snapshot = [entry.model_copy(deep=True) for entry in await receipts.read_all()]
    control.cancel()
    with pytest.raises(asyncio.CancelledError):
        await control
    await worker.aclose()
    assert (await _wait(first.ticket)).status == OutcomeStatus.INTERRUPTED

    fresh_agent, restarted = await _worker(
        tmp_path,
        FakeProvider([_tool(), _reply("new reply")]),
        session_storage=history,
        receipts=InMemorySessionStorage(snapshot),
    )
    new_started, release = asyncio.Event(), asyncio.Event()

    async def pause_new(event: AgentEvent) -> None:
        if isinstance(event, ToolExecutionStartEvent):
            new_started.set()
            await release.wait()

    fresh_agent.subscribe(pause_new)
    async with restarted:
        fresh = await restarted.submit(_request("2"))
        await asyncio.wait_for(new_started.wait(), timeout=5)
        duplicate = await restarted.submit(_request("cancel-1", kind="cancel"))
        assert duplicate.status == "duplicate"
        assert (await _wait(duplicate.ticket)).status == OutcomeStatus.INTERRUPTED
        assert fresh.ticket is not None and not fresh.ticket.done
        release.set()
        assert (await _wait(fresh.ticket)).reply == "new reply"


@pytest.mark.parametrize(
    "platform,conversation,message_id",
    [("", "chat", "1"), ("x" * 65, "chat", "1"), ("telegram", "", "1"), ("telegram", "chat", " ")],
)
def test_invalid_request_identity_is_rejected(
    platform: str, conversation: str, message_id: str
) -> None:
    with pytest.raises(ValueError):
        RequestIdentity(platform, conversation, message_id)
