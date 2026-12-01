import asyncio
from collections.abc import Sequence
from pathlib import Path

import pytest

from pi_event_helpers import assistant_done, assistant_start, text_delta, tool_call_end
from tau_agent.events import (
    AgentEvent,
    MessageEndEvent,
    MessageUpdateEvent,
    ToolExecutionStartEvent,
)
from tau_agent.messages import (
    AgentMessage,
    AssistantMessage,
    ToolCall,
    ToolResultMessage,
    UserMessage,
)
from tau_agent.provider_events import AssistantMessageEvent
from tau_agent.session import (
    CustomEntry,
    InMemorySessionStorage,
    JsonlSessionStorage,
    MessageEntry,
    SessionEntry,
    SessionState,
    entry_to_json_line,
)
from tau_ai import FakeProvider
from tau_personal import (
    ContextLimitError,
    PersonalAgent,
    PersonalAgentConfig,
    PersonalSessionStore,
    SessionPersistenceError,
)


def _reply(text: str) -> list[AssistantMessageEvent]:
    return [assistant_start(), assistant_done(AssistantMessage(content=text))]


def _tool_stream(call: ToolCall) -> list[AssistantMessageEvent]:
    return [
        assistant_start(),
        tool_call_end(call),
        assistant_done(AssistantMessage(content=[call])),
    ]


def _messages(entries: list[SessionEntry]) -> list[AgentMessage]:
    return [entry.message for entry in entries if isinstance(entry, MessageEntry)]


class FaultStorage(InMemorySessionStorage):
    def __init__(self) -> None:
        super().__init__()
        self.failures = 0
        self.after_commit = False
        self.fail_role: str | None = "user"
        self.attempted_ids: list[str] = []

    async def append_batch(self, entries: Sequence[SessionEntry]) -> None:
        batch = list(entries)
        target = any(
            isinstance(entry, MessageEntry)
            and (self.fail_role is None or entry.message.role == self.fail_role)
            for entry in batch
        )
        if target:
            self.attempted_ids.extend(entry.id for entry in batch)
        if target and self.failures:
            self.failures -= 1
            if self.after_commit:
                await super().append_batch(batch)
            raise OSError("injected storage failure")
        await super().append_batch(batch)


@pytest.mark.anyio
async def test_jsonl_round_trip_restarts_without_running_provider(tmp_path: Path) -> None:
    path = tmp_path / "session.jsonl"
    config = PersonalAgentConfig(model="fake", cwd=tmp_path)
    provider = FakeProvider([_reply("read Harness first")])
    agent = await PersonalAgent.load(config, provider=provider, storage=JsonlSessionStorage(path))
    await agent.run("how should I learn Tau?")
    original = path.read_bytes()
    entries = await JsonlSessionStorage(path).read_all()
    assert _messages(entries) == list(agent.messages)
    assert SessionState.from_entries(entries).messages == agent.messages
    assert all(
        entry.parent_id == entries[index - 1].id for index, entry in enumerate(entries) if index
    )

    restored_provider = FakeProvider([_reply("then read the loop")])
    restored = await PersonalAgent.load(
        config, provider=restored_provider, storage=JsonlSessionStorage(path)
    )
    assert not restored_provider.calls
    assert restored.messages == agent.messages
    assert restored.session_id == agent.session_id
    assert path.read_bytes() == original

    await restored.run("what next?")
    assert [message.text for message in restored_provider.calls[0][2]] == [
        "how should I learn Tau?",
        "read Harness first",
        "what next?",
    ]
    assert path.read_bytes().startswith(original)
    assert (
        len({entry.id for entry in await JsonlSessionStorage(path).read_all()}) == len(entries) + 2
    )


@pytest.mark.anyio
async def test_storage_precedes_frontend_and_does_not_persist_token_updates(tmp_path: Path) -> None:
    storage = InMemorySessionStorage()
    provider = FakeProvider(
        [
            [
                assistant_start(),
                text_delta("hello"),
                assistant_done(AssistantMessage(content="hello")),
            ]
        ]
    )
    agent = await PersonalAgent.load(
        PersonalAgentConfig(model="fake", cwd=tmp_path), provider=provider, storage=storage
    )
    seen: list[str] = []

    async def frontend(event: AgentEvent) -> None:
        if isinstance(event, MessageEndEvent):
            assert event.message in _messages(await storage.read_all())
            seen.append(event.message.role)

    agent.subscribe(frontend)
    await agent.run("hi")
    assert seen == ["user", "assistant"]
    assert len(_messages(await storage.read_all())) == 2


@pytest.mark.anyio
@pytest.mark.parametrize("cancel_from", ["agent", "caller", "timeout"])
async def test_cancel_repairs_are_persisted_and_resume_never_reruns_tool(
    tmp_path: Path, cancel_from: str
) -> None:
    path = tmp_path / "session.jsonl"
    call = ToolCall(
        id="old-write", name="write", arguments={"path": "must-not-exist", "content": "x"}
    )
    config = PersonalAgentConfig(
        model="fake", cwd=tmp_path, run_timeout_seconds=0.1 if cancel_from == "timeout" else 180
    )
    agent = await PersonalAgent.load(
        config, provider=FakeProvider([_tool_stream(call)]), storage=JsonlSessionStorage(path)
    )
    started = asyncio.Event()

    async def pause(event: AgentEvent) -> None:
        if isinstance(event, ToolExecutionStartEvent):
            started.set()
            await asyncio.Event().wait()

    agent.subscribe(pause)
    task = asyncio.create_task(agent.run("write"))
    await asyncio.wait_for(started.wait(), timeout=5)
    if cancel_from == "agent":
        agent.cancel()
    elif cancel_from == "caller":
        task.cancel()
    with pytest.raises(TimeoutError if cancel_from == "timeout" else asyncio.CancelledError):
        await asyncio.wait_for(task, timeout=5)

    messages = _messages(await JsonlSessionStorage(path).read_all())
    assert [message.role for message in messages] == ["user", "assistant", "toolResult"]
    assert isinstance(messages[-1], ToolResultMessage)
    assert messages[-1].is_error
    assert not (tmp_path / "must-not-exist").exists()
    provider = FakeProvider([_reply("recovered")])
    restored = await PersonalAgent.load(
        config, provider=provider, storage=JsonlSessionStorage(path)
    )
    assert not provider.calls
    await restored.run("continue reading")
    assert not (tmp_path / "must-not-exist").exists()
    assert len(provider.calls) == 1
    assert restored.messages[:3] == tuple(messages)


@pytest.mark.anyio
async def test_partial_assistant_output_is_not_a_completed_persisted_message(
    tmp_path: Path,
) -> None:
    storage = InMemorySessionStorage()
    provider = FakeProvider([[assistant_start(), text_delta("unfinished")]])
    agent = await PersonalAgent.load(
        PersonalAgentConfig(model="fake", cwd=tmp_path), provider=provider, storage=storage
    )
    started = asyncio.Event()

    async def block(event: AgentEvent) -> None:
        if isinstance(event, MessageUpdateEvent):
            started.set()
            await asyncio.Event().wait()

    agent.subscribe(block)
    task = asyncio.create_task(agent.run("question"))
    await asyncio.wait_for(started.wait(), timeout=5)
    agent.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert [message.role for message in _messages(await storage.read_all())] == ["user"]
    assert [message.role for message in agent.messages] == ["user"]


@pytest.mark.anyio
async def test_load_repairs_crash_tail_by_appending_without_executing_tools(tmp_path: Path) -> None:
    path = tmp_path / "session.jsonl"
    storage = JsonlSessionStorage(path)
    config = PersonalAgentConfig(model="fake", cwd=tmp_path)
    await PersonalAgent.load(config, provider=FakeProvider([]), storage=storage)
    entries = await storage.read_all()
    call = ToolCall(id="crashed", name="write", arguments={"path": "unsafe", "content": "x"})
    await storage.append(
        MessageEntry(parent_id=entries[-1].id, message=AssistantMessage(content=[call]))
    )
    before = path.read_bytes()
    provider = FakeProvider([])

    restored = await PersonalAgent.load(
        config, provider=provider, storage=JsonlSessionStorage(path)
    )

    assert not provider.calls
    assert not (tmp_path / "unsafe").exists()
    assert path.read_bytes().startswith(before)
    assert isinstance(restored.messages[-1], ToolResultMessage)
    assert restored.messages[-1].is_error
    after = path.read_bytes()
    again = await PersonalAgent.load(config, provider=provider, storage=JsonlSessionStorage(path))
    assert path.read_bytes() == after
    assert again.messages == restored.messages


@pytest.mark.anyio
@pytest.mark.parametrize("after_commit", [False, True])
@pytest.mark.parametrize("role", ["user", "assistant", "toolResult"])
async def test_retry_uses_stable_entry_id_before_and_after_commit(
    tmp_path: Path, after_commit: bool, role: str
) -> None:
    storage = FaultStorage()
    call = ToolCall(id="read-1", name="read", arguments={"path": "note.txt"})
    (tmp_path / "note.txt").write_text("hello")
    provider = FakeProvider([_tool_stream(call), _reply("done"), _reply("next")])
    config = PersonalAgentConfig(model="fake", cwd=tmp_path)
    agent = await PersonalAgent.load(config, provider=provider, storage=storage)
    storage.fail_role = role
    storage.after_commit = after_commit
    storage.failures = 1

    with pytest.raises(SessionPersistenceError):
        await agent.run("read")

    entries = await storage.read_all()
    assert len({entry.id for entry in entries}) == len(entries)
    attempted = storage.attempted_ids[0]
    assert sum(entry.id == attempted for entry in entries) == 1
    assert agent.persistence_error is None  # cleanup reconciled the failed append
    assert not agent.is_running
    await agent.run("continue")
    entries = await storage.read_all()
    assert len({entry.id for entry in entries}) == len(entries)
    assert sum(message.text == "read" for message in _messages(entries)) == 1
    assert _messages(entries) == list(agent.messages)


@pytest.mark.anyio
async def test_persistent_failure_blocks_provider_and_later_flushes_before_next_input(
    tmp_path: Path,
) -> None:
    storage = FaultStorage()
    provider = FakeProvider([_reply("recovered")])
    agent = await PersonalAgent.load(
        PersonalAgentConfig(model="fake", cwd=tmp_path), provider=provider, storage=storage
    )
    storage.failures = 10
    delivered: list[AgentEvent] = []
    agent.subscribe(delivered.append)
    with pytest.raises(SessionPersistenceError):
        await agent.run("first")
    assert agent.persistence_error is not None
    assert not provider.calls
    assert not any(isinstance(event, MessageEndEvent) for event in delivered)
    with pytest.raises(SessionPersistenceError):
        await agent.run("blocked")
    assert not provider.calls
    storage.failures = 0
    await agent.run("next")
    assert agent.persistence_error is None
    assert [message.text for message in provider.calls[0][2]] == ["first", "next"]


@pytest.mark.anyio
async def test_cleanup_write_failure_does_not_mask_cancellation_and_is_exposed(
    tmp_path: Path,
) -> None:
    storage = FaultStorage()
    config = PersonalAgentConfig(model="fake", cwd=tmp_path)
    call = ToolCall(id="read-1", name="read", arguments={"path": "missing"})
    provider = FakeProvider([_tool_stream(call), _reply("next")])
    agent = await PersonalAgent.load(config, provider=provider, storage=storage)
    started = asyncio.Event()

    async def block(event: AgentEvent) -> None:
        if isinstance(event, ToolExecutionStartEvent):
            started.set()
            await asyncio.Event().wait()

    agent.subscribe(block)
    storage.fail_role = "toolResult"
    storage.failures = 10
    task = asyncio.create_task(agent.run("read"))
    await asyncio.wait_for(started.wait(), timeout=5)
    agent.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert agent.persistence_error is not None
    assert not agent.is_running
    storage.failures = 0
    await agent.run("next")
    results = [
        message
        for message in _messages(await storage.read_all())
        if isinstance(message, ToolResultMessage)
    ]
    assert len(results) == 1
    assert results[0].is_error


@pytest.mark.anyio
async def test_cancel_after_tool_result_commit_does_not_append_conflicting_synthetic_result(
    tmp_path: Path,
) -> None:
    storage = FaultStorage()
    config = PersonalAgentConfig(model="fake", cwd=tmp_path)
    call = ToolCall(id="write-1", name="write", arguments={"path": "note", "content": "once"})
    agent = await PersonalAgent.load(
        config, provider=FakeProvider([_tool_stream(call)]), storage=storage
    )
    committed = asyncio.Event()
    original = storage.append_batch

    async def pause_after_commit(entries: Sequence[SessionEntry]) -> None:
        await original(entries)
        if any(
            isinstance(entry, MessageEntry) and isinstance(entry.message, ToolResultMessage)
            for entry in entries
        ):
            committed.set()
            await asyncio.Event().wait()

    storage.append_batch = pause_after_commit  # type: ignore[method-assign]
    task = asyncio.create_task(agent.run("write once"))
    await asyncio.wait_for(committed.wait(), timeout=5)
    agent.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    results = [
        message
        for message in _messages(await storage.read_all())
        if isinstance(message, ToolResultMessage)
    ]
    assert len(results) == 1
    assert not results[0].is_error
    assert agent.persistence_error is None
    assert (tmp_path / "note").read_text() == "once"


@pytest.mark.anyio
@pytest.mark.parametrize(
    "kind", ["truncated", "unterminated", "duplicate-id", "broken-parent", "interior-tool-gap"]
)
async def test_corrupt_history_is_rejected_without_rewriting(tmp_path: Path, kind: str) -> None:
    path = tmp_path / "session.jsonl"
    storage = JsonlSessionStorage(path)
    config = PersonalAgentConfig(model="fake", cwd=tmp_path)
    await PersonalAgent.load(config, provider=FakeProvider([]), storage=storage)
    entries = await storage.read_all()
    if kind == "truncated":
        with path.open("a") as file:
            file.write('{"type":"message"')
    elif kind == "unterminated":
        path.write_bytes(path.read_bytes().removesuffix(b"\n"))
    else:
        entry = MessageEntry(parent_id=entries[-1].id, message=UserMessage(content="tail"))
        if kind == "duplicate-id":
            entry.id = entries[0].id
        elif kind == "broken-parent":
            entry.parent_id = "missing"
        elif kind == "interior-tool-gap":
            call = ToolCall(id="gap", name="read", arguments={"path": "x"})
            entry.message = AssistantMessage(content=[call])
        await storage.append(entry)
        if kind == "interior-tool-gap":
            await storage.append(
                MessageEntry(parent_id=entry.id, message=UserMessage(content="after gap"))
            )
    before = path.read_bytes()
    provider = FakeProvider([])
    with pytest.raises(SessionPersistenceError):
        await PersonalAgent.load(config, provider=provider, storage=JsonlSessionStorage(path))
    assert path.read_bytes() == before
    assert not provider.calls


@pytest.mark.anyio
async def test_workspace_mismatch_rejected_and_explicit_model_change_recorded(
    tmp_path: Path,
) -> None:
    path = tmp_path / "session.jsonl"
    config = PersonalAgentConfig(model="fake", cwd=tmp_path)
    await PersonalAgent.load(config, provider=FakeProvider([]), storage=JsonlSessionStorage(path))
    before = path.read_bytes()
    other = tmp_path / "other"
    other.mkdir()
    with pytest.raises(SessionPersistenceError, match="workspace"):
        await PersonalAgent.load(
            PersonalAgentConfig(model="fake", cwd=other),
            provider=FakeProvider([]),
            storage=JsonlSessionStorage(path),
        )
    assert path.read_bytes() == before
    await PersonalAgent.load(
        PersonalAgentConfig(model="explicit-new-model", cwd=tmp_path),
        provider=FakeProvider([]),
        storage=JsonlSessionStorage(path),
    )
    assert path.read_bytes().startswith(before)
    assert (
        SessionState.from_entries(await JsonlSessionStorage(path).read_all()).model
        == "explicit-new-model"
    )


@pytest.mark.anyio
async def test_context_guard_preserves_history_and_refuses_new_prompt(tmp_path: Path) -> None:
    storage = InMemorySessionStorage()
    config = PersonalAgentConfig(model="fake", cwd=tmp_path, max_context_chars=600)
    provider = FakeProvider([_reply("x" * 1000)])
    agent = await PersonalAgent.load(config, provider=provider, storage=storage)
    with pytest.raises(ContextLimitError, match="new session"):
        await agent.run("hello")
    entries = await storage.read_all()
    assert _messages(entries)[-1].text == "x" * 1000
    with pytest.raises(ContextLimitError):
        await agent.run("must not be appended")
    assert len(provider.calls) == 1
    assert await storage.read_all() == entries


@pytest.mark.anyio
async def test_context_guard_stops_between_tool_execution_and_next_model_call(
    tmp_path: Path,
) -> None:
    (tmp_path / "large").write_text("x" * 2000)
    call = ToolCall(id="large", name="read", arguments={"path": "large"})
    provider = FakeProvider([_tool_stream(call), _reply("should not run")])
    storage = InMemorySessionStorage()
    agent = await PersonalAgent.load(
        PersonalAgentConfig(model="fake", cwd=tmp_path, max_context_chars=600),
        provider=provider,
        storage=storage,
    )
    with pytest.raises(ContextLimitError):
        await agent.run("read")
    assert len(provider.calls) == 1
    assert isinstance(_messages(await storage.read_all())[-1], ToolResultMessage)


@pytest.mark.anyio
async def test_store_routes_are_durable_isolated_and_new_keeps_old_history(tmp_path: Path) -> None:
    root = tmp_path / "personal"
    config = PersonalAgentConfig(model="fake", cwd=tmp_path)
    store = PersonalSessionStore(root)
    provider = FakeProvider([_reply("A"), _reply("B")])
    first = await store.open("telegram:A", config=config, provider=provider)
    await first.run("first")
    assert await store.open("telegram:A", config=config, provider=provider) is first
    second = await store.open("telegram:B", config=config, provider=provider)
    await second.run("second")
    assert first.session_id != second.session_id
    assert [message.text for message in second.messages] == ["second", "B"]
    first_path = root / "sessions" / f"{first.session_id}.jsonl"
    old_history = first_path.read_bytes()

    restarted_provider = FakeProvider([])
    restarted = PersonalSessionStore(root)
    restored = await restarted.open("telegram:A", config=config, provider=restarted_provider)
    assert restored.messages == first.messages
    assert not restarted_provider.calls
    fresh = await restarted.new("telegram:A", config=config, provider=restarted_provider)
    assert not fresh.messages
    assert fresh.session_id != first.session_id
    assert first_path.read_bytes() == old_history
    latest = await PersonalSessionStore(root).open(
        "telegram:A", config=config, provider=FakeProvider([])
    )
    assert latest.session_id == fresh.session_id
    assert not latest.messages


@pytest.mark.anyio
async def test_new_rejected_while_current_session_is_running(tmp_path: Path) -> None:
    store = PersonalSessionStore(tmp_path / "personal")
    config = PersonalAgentConfig(model="fake", cwd=tmp_path)
    provider = FakeProvider([_reply("unused")])
    agent = await store.open("chat", config=config, provider=provider)
    started = asyncio.Event()

    async def block(event: AgentEvent) -> None:
        started.set()
        await asyncio.Event().wait()

    agent.subscribe(block)
    task = asyncio.create_task(agent.run("first"))
    await asyncio.wait_for(started.wait(), timeout=5)
    with pytest.raises(RuntimeError, match="running"):
        await store.new("chat", config=config, provider=provider)
    agent.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert await store.open("chat", config=config, provider=provider) is agent


@pytest.mark.anyio
async def test_default_store_root_does_not_touch_tau_sessions(tmp_path: Path) -> None:
    store = PersonalSessionStore()
    assert store.root == tmp_path / ".tau-personal"
    await store.open(
        "chat", config=PersonalAgentConfig(model="fake", cwd=tmp_path), provider=FakeProvider([])
    )
    assert not (tmp_path / ".tau").exists()


@pytest.mark.anyio
@pytest.mark.parametrize("kind", ["invalid-json", "unterminated"])
async def test_damaged_route_log_is_not_silently_replaced(tmp_path: Path, kind: str) -> None:
    root = tmp_path / "personal"
    store = PersonalSessionStore(root)
    config = PersonalAgentConfig(model="fake", cwd=tmp_path)
    await store.open("chat", config=config, provider=FakeProvider([]))
    route = root / "routes.jsonl"
    if kind == "invalid-json":
        with route.open("a") as file:
            file.write("broken route")
    else:
        route.write_bytes(route.read_bytes().removesuffix(b"\n"))
    before = route.read_bytes()
    with pytest.raises(SessionPersistenceError):
        await PersonalSessionStore(root).open("chat", config=config, provider=FakeProvider([]))
    assert route.read_bytes() == before


@pytest.mark.anyio
async def test_partial_write_damage_blocks_further_appends_without_truncation(
    tmp_path: Path,
) -> None:
    path = tmp_path / "session.jsonl"
    storage = JsonlSessionStorage(path)
    config = PersonalAgentConfig(model="fake", cwd=tmp_path)
    provider = FakeProvider([_reply("must not run")])
    agent = await PersonalAgent.load(config, provider=provider, storage=storage)
    original_append = storage.append_batch

    async def torn_write(entries: Sequence[SessionEntry]) -> None:
        if any(isinstance(entry, MessageEntry) for entry in entries):
            with path.open("ab") as file:
                file.write(entry_to_json_line(entries[0]).encode()[:12])
            raise OSError("simulated torn write")
        await original_append(entries)

    storage.append_batch = torn_write  # type: ignore[method-assign]
    with pytest.raises(SessionPersistenceError):
        await agent.run("first")
    damaged = path.read_bytes()
    with pytest.raises(SessionPersistenceError):
        await agent.run("blocked")
    assert path.read_bytes() == damaged
    assert not provider.calls
    assert agent.persistence_error is not None


@pytest.mark.anyio
async def test_external_history_change_stops_stale_owner_before_provider(tmp_path: Path) -> None:
    path = tmp_path / "session.jsonl"
    config = PersonalAgentConfig(model="fake", cwd=tmp_path)
    provider = FakeProvider([])
    agent = await PersonalAgent.load(config, provider=provider, storage=JsonlSessionStorage(path))
    outside = JsonlSessionStorage(path)
    entries = await outside.read_all()
    await outside.append(
        MessageEntry(parent_id=entries[-1].id, message=UserMessage(content="outside"))
    )
    before = path.read_bytes()
    with pytest.raises(SessionPersistenceError):
        await agent.run("stale owner")
    assert not provider.calls
    assert path.read_bytes() == before


@pytest.mark.anyio
@pytest.mark.parametrize("after_commit", [False, True])
async def test_failed_tool_result_persistence_does_not_replay_completed_side_effect(
    tmp_path: Path, after_commit: bool
) -> None:
    storage = FaultStorage()
    call = ToolCall(id="effect", name="bash", arguments={"command": "printf x >> counter"})
    provider = FakeProvider([_tool_stream(call)])
    config = PersonalAgentConfig(model="fake", cwd=tmp_path)
    agent = await PersonalAgent.load(config, provider=provider, storage=storage)
    storage.fail_role = "toolResult"
    storage.failures = 1
    storage.after_commit = after_commit
    with pytest.raises(SessionPersistenceError):
        await agent.run("append once")
    assert (tmp_path / "counter").read_text() == "x"
    restored_provider = FakeProvider([_reply("next")])
    restored = await PersonalAgent.load(config, provider=restored_provider, storage=storage)
    assert not restored_provider.calls
    await restored.run("do not repeat it")
    assert (tmp_path / "counter").read_text() == "x"
    assert len(restored_provider.calls) == 1


@pytest.mark.anyio
async def test_frontend_failure_keeps_completed_message_in_durable_context(tmp_path: Path) -> None:
    storage = InMemorySessionStorage()
    provider = FakeProvider([_reply("saved"), _reply("next")])
    agent = await PersonalAgent.load(
        PersonalAgentConfig(model="fake", cwd=tmp_path), provider=provider, storage=storage
    )

    def broken_frontend(event: AgentEvent) -> None:
        if isinstance(event, MessageEndEvent) and isinstance(event.message, AssistantMessage):
            raise OSError("send failed")

    unsubscribe = agent.subscribe(broken_frontend)
    with pytest.raises(OSError, match="send failed"):
        await agent.run("question")
    assert [message.text for message in agent.messages] == ["question", "saved"]
    assert _messages(await storage.read_all()) == list(agent.messages)
    unsubscribe()
    await agent.run("next question")
    assert [message.text for message in provider.calls[1][2]] == [
        "question",
        "saved",
        "next question",
    ]


@pytest.mark.anyio
@pytest.mark.parametrize("after_commit", [False, True])
async def test_route_publication_failure_reopens_actual_mapping_and_keeps_old_log(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, after_commit: bool
) -> None:
    root = tmp_path / "personal"
    config = PersonalAgentConfig(model="fake", cwd=tmp_path)
    provider = FakeProvider([_reply("old reply")])
    store = PersonalSessionStore(root)
    old = await store.open("chat", config=config, provider=provider)
    await old.run("old question")
    old_path = root / "sessions" / f"{old.session_id}.jsonl"
    old_bytes = old_path.read_bytes()
    route_bytes = (root / "routes.jsonl").read_bytes()
    append_batch = JsonlSessionStorage.append_batch
    fail = True

    async def fault(self: JsonlSessionStorage, entries: Sequence[SessionEntry]) -> None:
        if self.path.name == "routes.jsonl" and fail:
            if after_commit:
                await append_batch(self, entries)
            raise OSError("route publication failed")
        await append_batch(self, entries)

    monkeypatch.setattr(JsonlSessionStorage, "append_batch", fault)
    with pytest.raises(SessionPersistenceError, match="publication"):
        await store.new("chat", config=config, provider=provider)
    fail = False
    actual = await store.open("chat", config=config, provider=provider)
    assert old_path.read_bytes() == old_bytes
    assert len(list((root / "sessions").glob("*.jsonl"))) == 2
    if after_commit:
        assert actual.session_id != old.session_id
        assert not actual.messages
    else:
        assert actual is old
        assert (root / "routes.jsonl").read_bytes() == route_bytes
    assert len(provider.calls) == 1


@pytest.mark.anyio
async def test_concurrent_open_uses_one_agent_and_route(tmp_path: Path) -> None:
    root = tmp_path / "personal"
    store = PersonalSessionStore(root)
    config = PersonalAgentConfig(model="fake", cwd=tmp_path)
    provider = FakeProvider([])
    agents = await asyncio.gather(
        *[store.open("chat", config=config, provider=provider) for _ in range(8)]
    )
    assert all(agent is agents[0] for agent in agents)
    assert len(await JsonlSessionStorage(root / "routes.jsonl").read_all()) == 1
    assert len(list((root / "sessions").glob("*.jsonl"))) == 1
    assert not provider.calls


@pytest.mark.anyio
async def test_missing_routed_log_is_not_recreated_as_an_empty_session(tmp_path: Path) -> None:
    root = tmp_path / "personal"
    config = PersonalAgentConfig(model="fake", cwd=tmp_path)
    agent = await PersonalSessionStore(root).open("chat", config=config, provider=FakeProvider([]))
    path = root / "sessions" / f"{agent.session_id}.jsonl"
    path.unlink()
    routes_before = (root / "routes.jsonl").read_bytes()
    with pytest.raises(SessionPersistenceError, match="missing"):
        await PersonalSessionStore(root).open("chat", config=config, provider=FakeProvider([]))
    assert not path.exists()
    assert (root / "routes.jsonl").read_bytes() == routes_before


@pytest.mark.anyio
async def test_route_identity_cannot_be_used_as_a_filesystem_path(tmp_path: Path) -> None:
    root = tmp_path / "personal"
    config = PersonalAgentConfig(model="fake", cwd=tmp_path)
    await PersonalSessionStore(root).open("chat", config=config, provider=FakeProvider([]))
    routes = JsonlSessionStorage(root / "routes.jsonl")
    entries = await routes.read_all()
    await routes.append(
        CustomEntry(
            parent_id=entries[-1].id,
            namespace="tau.personal.routes",
            data={"conversation_key": "chat", "session_id": "../../outside"},
        )
    )
    before = (root / "routes.jsonl").read_bytes()
    with pytest.raises(SessionPersistenceError, match="identity"):
        await PersonalSessionStore(root).open("chat", config=config, provider=FakeProvider([]))
    assert (root / "routes.jsonl").read_bytes() == before


@pytest.mark.anyio
async def test_route_cannot_share_another_conversations_history(tmp_path: Path) -> None:
    root = tmp_path / "personal"
    config = PersonalAgentConfig(model="fake", cwd=tmp_path)
    first = await PersonalSessionStore(root).open("A", config=config, provider=FakeProvider([]))
    routes = JsonlSessionStorage(root / "routes.jsonl")
    entries = await routes.read_all()
    await routes.append(
        CustomEntry(
            parent_id=entries[-1].id,
            namespace="tau.personal.routes",
            data={"conversation_key": "B", "session_id": first.session_id},
        )
    )
    provider = FakeProvider([])
    with pytest.raises(SessionPersistenceError, match="another conversation"):
        await PersonalSessionStore(root).open("B", config=config, provider=provider)
    assert not provider.calls


@pytest.mark.anyio
async def test_invalid_context_budget_rejected_before_any_session_write(tmp_path: Path) -> None:
    path = tmp_path / "session.jsonl"
    with pytest.raises(ValueError, match="max_context_chars"):
        await PersonalAgent.load(
            PersonalAgentConfig(model="fake", cwd=tmp_path, max_context_chars=0),
            provider=FakeProvider([]),
            storage=JsonlSessionStorage(path),
        )
    assert not path.exists()


@pytest.mark.anyio
async def test_new_data_files_are_private(tmp_path: Path) -> None:
    import os
    import stat

    if os.name != "posix":
        pytest.skip("POSIX mode check")
    root = tmp_path / "personal"
    agent = await PersonalSessionStore(root).open(
        "chat", config=PersonalAgentConfig(model="fake", cwd=tmp_path), provider=FakeProvider([])
    )
    for path in [
        root,
        root / "sessions",
        root / "routes.jsonl",
        root / "sessions" / f"{agent.session_id}.jsonl",
    ]:
        assert stat.S_IMODE(path.stat().st_mode) & 0o077 == 0
