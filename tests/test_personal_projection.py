"""C2.1: append-only checkpoints, safe projection and no summarizer/tool replay."""

import asyncio
import json
from collections.abc import Sequence
from dataclasses import replace
from pathlib import Path

import httpx
import pytest

from pi_event_helpers import assistant_done, assistant_start, tool_call_end
from tau_agent.messages import AssistantMessage, ToolCall, ToolResultMessage, Usage, UserMessage
from tau_agent.session import (
    CompactionEntry,
    InMemorySessionStorage,
    JsonlSessionStorage,
    MessageEntry,
    SessionEntry,
    entry_to_json_line,
)
from tau_agent.tool_history import repair_tool_history
from tau_ai import FakeProvider, OpenAICompatibleConfig, OpenAICompatibleProvider
from tau_personal import (
    ContextLimitError,
    PersonalAgent,
    PersonalAgentConfig,
    SessionPersistenceError,
)
from tau_personal.channels.telegram.app import TelegramApplication, TelegramSettings
from tau_personal.persistence.projection import MAX_SUMMARY_CHARS, SUMMARY_NOTICE
from test_personal_usage import _reported
from test_telegram_app import FakeTelegram, no_sleep, update, wait_text


def _reply(text):
    return [assistant_start(), assistant_done(AssistantMessage(content=text))]


def _done(message):
    return [assistant_start(), assistant_done(message)]


async def _ready(tmp_path, storage=None, provider=None):
    old = _reported(total=100, read=40, write=10)
    old.content = AssistantMessage(content="OLD_PRIVATE_REPLY_" * 400).content
    recent = _reported(total=150, read=90)
    recent.content = AssistantMessage(content="recent reply").content
    provider = provider or FakeProvider(
        [_done(old), _done(recent), _reply("continued"), _reply("later")]
    )
    storage = storage if storage is not None else InMemorySessionStorage()
    config = PersonalAgentConfig(model="fake", cwd=tmp_path)
    agent = await PersonalAgent.load(config, provider=provider, storage=storage)
    await agent.run("OLD_PRIVATE_PROMPT_" * 100)
    await agent.run("recent prompt")
    return agent, storage, provider, config


def _boundary(agent, text="recent prompt"):
    return next(
        entry_id
        for entry_id, message in zip(agent.context_entry_ids, agent.messages, strict=True)
        if isinstance(message, UserMessage) and message.text == text
    )


@pytest.mark.anyio
async def test_checkpoint_preserves_original_bytes_cache_and_future_model_input(tmp_path: Path):
    path = tmp_path / "session.jsonl"
    agent, storage, provider, config = await _ready(tmp_path, JsonlSessionStorage(path))
    raw = agent.history_messages
    raw_json = [m.model_dump_json() for m in raw]
    usage = agent.cache_usage
    old_ids = [entry.id for entry in await storage.read_all()]
    before_bytes = path.read_bytes()
    before_tokens = agent.context_usage.total_tokens
    plan = agent.plan_compaction(_boundary(agent))
    assert len(provider.calls) == 2 and path.read_bytes() == before_bytes
    assert plan.source_entry_ids == agent.context_entry_ids[:2]
    assert [m.text for m in plan.messages_to_summarize] == [m.text for m in raw[:2]]
    assert "OLD_PRIVATE_PROMPT_" not in repr(plan)
    exposed = plan.messages_to_summarize
    exposed[0].content = "mutated caller snapshot"
    assert "OLD_PRIVATE_PROMPT_" in plan.messages_to_summarize[0].text

    checkpoint = await agent.publish_compaction(
        plan, summary="Earlier task completed; verify effects before repeating."
    )
    assert isinstance(checkpoint, CompactionEntry)
    assert path.read_bytes().startswith(before_bytes)
    entries = await storage.read_all()
    assert [entry.id for entry in entries[: len(old_ids)]] == old_ids
    assert [entry.type for entry in entries[-2:]] == ["compaction", "custom"]
    assert [m.model_dump_json() for m in agent.history_messages] == raw_json
    assert agent.cache_usage == usage and agent.cache_usage.cache_read == 130
    assert len(agent.messages) == 3 and agent.compaction_count == 1
    snapshot = agent.messages
    snapshot[0].content = "caller-mutated projection snapshot"
    assert "caller-mutated" not in agent.messages[0].text
    archived = agent.history_messages
    archived[0].content = "caller-mutated archive snapshot"
    assert [m.model_dump_json() for m in agent.history_messages] == raw_json
    assert agent.messages[0].role == "user" and SUMMARY_NOTICE in agent.messages[0].text
    assert agent.context_usage.total_tokens < before_tokens
    assert not repair_tool_history(agent.messages).changed
    assert len(provider.calls) == 2  # publication did NOT generate a summary

    committed = path.read_bytes()
    restored_provider = FakeProvider([_reply("restored response")])
    restored = await PersonalAgent.load(
        config, provider=restored_provider, storage=JsonlSessionStorage(path)
    )
    assert restored.messages == agent.messages  # includes stable summary timestamps
    assert restored.history_messages == raw and restored.cache_usage == usage
    assert path.read_bytes() == committed and not restored_provider.calls
    await restored.run("continue")
    submitted = restored_provider.calls[0][2]
    assert "Earlier task completed" in submitted[0].text
    assert not any("OLD_PRIVATE_" in m.text for m in submitted)
    assert [m.text for m in submitted[1:]] == ["recent prompt", "recent reply", "continue"]
    assert restored.compaction_count == 1 and len(restored.history_messages) == 6
    assert path.read_bytes().startswith(committed)
    assert not any(SUMMARY_NOTICE in m.text for m in restored.history_messages)


@pytest.mark.anyio
async def test_repeated_compaction_uses_previous_summary_not_hidden_originals(tmp_path: Path):
    agent, storage, provider, config = await _ready(tmp_path)
    first = await agent.publish_compaction(
        agent.plan_compaction(_boundary(agent)), summary="first summary"
    )
    with pytest.raises(ValueError):
        agent.plan_compaction(_boundary(agent))  # no summary-of-summary-only loop
    await agent.run("third prompt")
    plan = agent.plan_compaction(_boundary(agent, "third prompt"))
    assert plan.source_entry_ids[0] == first.id
    assert "first summary" in plan.messages_to_summarize[0].text
    assert not any("OLD_PRIVATE_" in m.text for m in plan.messages_to_summarize)
    assert [m.text for m in plan.messages_to_summarize[1:]] == ["recent prompt", "recent reply"]
    # The earlier summary + this completed span are the exact selected inputs;
    # replacing them with a shorter summary does not resurrect hidden originals.
    await agent.publish_compaction(plan, summary="S")
    assert agent.compaction_count == 2 and len(provider.calls) == 3
    restored = await PersonalAgent.load(config, provider=FakeProvider([]), storage=storage)
    assert restored.messages == agent.messages
    assert len(restored.history_messages) == 6


@pytest.mark.anyio
@pytest.mark.parametrize("bad", ["first", "assistant", "missing"])
async def test_invalid_boundaries_do_not_write(tmp_path: Path, bad):
    agent, storage, provider, _ = await _ready(tmp_path)
    ids = agent.context_entry_ids
    boundary = {"first": ids[0], "assistant": ids[1], "missing": "missing"}[bad]
    before = await storage.read_all()
    with pytest.raises(ValueError):
        agent.plan_compaction(boundary)
    assert await storage.read_all() == before and len(provider.calls) == 2


@pytest.mark.anyio
@pytest.mark.parametrize("summary", ["", "  ", "x" * (MAX_SUMMARY_CHARS + 1), "x" * 12_000])
async def test_empty_oversized_or_nonshrinking_summary_is_not_published(tmp_path: Path, summary):
    agent, storage, _, _ = await _ready(tmp_path)
    before = await storage.read_all()
    with pytest.raises(ValueError):
        await agent.publish_compaction(agent.plan_compaction(_boundary(agent)), summary=summary)
    assert await storage.read_all() == before and agent.compaction_count == 0
    assert not agent.is_running and agent.persistence_error is None


@pytest.mark.anyio
@pytest.mark.parametrize("mutation", ["head", "digest", "session", "input", "new_input"])
async def test_stale_foreign_or_tampered_plan_is_rejected(tmp_path: Path, mutation):
    agent, storage, provider, _ = await _ready(tmp_path)
    plan = agent.plan_compaction(_boundary(agent))
    if mutation == "head":
        plan = replace(plan, head_id="unknown")
    elif mutation == "digest":
        plan = replace(plan, source_digest="0" * 64)
    elif mutation == "session":
        plan = replace(plan, session_id="other-session")
    elif mutation == "input":
        plan = replace(plan, _source_json=())
    else:
        await agent.run("new input")
    before = await storage.read_all()
    with pytest.raises(ValueError):
        await agent.publish_compaction(plan, summary="summary")
    assert await storage.read_all() == before and agent.compaction_count == 0
    assert len(provider.calls) == (3 if mutation == "new_input" else 2)


@pytest.mark.anyio
async def test_context_limits_apply_to_projection_not_archived_history(tmp_path: Path):
    original, storage, _, config = await _ready(tmp_path)
    provider = FakeProvider([_reply("ok")])
    tight = await PersonalAgent.load(
        replace(config, max_context_chars=3000), provider=provider, storage=storage
    )
    assert tight.context_chars > tight.max_context_chars
    await tight.publish_compaction(tight.plan_compaction(_boundary(tight)), summary="brief history")
    assert tight.context_chars < tight.max_context_chars
    assert sum(len(m.model_dump_json()) for m in tight.history_messages) > tight.max_context_chars
    await tight.run("next")
    assert len(provider.calls) == 1
    assert "OLD_PRIVATE_" in tight.history_messages[0].text
    # A known token budget too small even for the retained tools/system is rejected.
    impossible = await PersonalAgent.load(
        replace(config, context_window_tokens=100, max_output_tokens=10),
        provider=FakeProvider([]),
        storage=storage,
    )
    # A second cut can cover real recent history, but cannot bypass the token gate.
    boundary = _boundary(impossible, "next")
    before = await storage.read_all()
    with pytest.raises(ContextLimitError):
        await impossible.publish_compaction(impossible.plan_compaction(boundary), summary="s")
    assert await storage.read_all() == before


class CheckpointStorage(InMemorySessionStorage):
    def __init__(self):
        super().__init__()
        self.mode = "normal"
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.read_started = asyncio.Event()
        self.read_release = asyncio.Event()
        self.reads_blocked = False
        self.attempts = 0
        self.fail_reads = False

    async def append_batch(self, entries: Sequence[SessionEntry]):
        if not any(isinstance(e, CompactionEntry) for e in entries):
            return await super().append_batch(entries)
        self.attempts += 1
        self.started.set()
        if self.mode == "before":
            raise OSError("before commit")
        if self.mode == "pause_before":
            await self.release.wait()
        if self.mode == "partial":
            await super().append_batch(entries[:1])
            raise OSError("violated atomic storage contract")
        await super().append_batch(entries)
        if self.mode == "after":
            raise OSError("lost commit ACK")
        if self.mode == "pause_after":
            await self.release.wait()
        if self.mode == "block_read":
            self.reads_blocked = True
        if self.mode == "fail_read":
            self.fail_reads = True

    async def read_all(self):
        if self.fail_reads:
            raise OSError("confirmation read unavailable")
        if self.reads_blocked:
            self.read_started.set()
            await self.read_release.wait()
        return await super().read_all()


@pytest.mark.anyio
@pytest.mark.parametrize("mode", ["before", "after", "partial"])
async def test_commit_reconciliation_does_not_duplicate_or_replay(tmp_path: Path, mode):
    storage = CheckpointStorage()
    agent, _, provider, config = await _ready(tmp_path, storage)
    old_context = agent.messages
    plan = agent.plan_compaction(_boundary(agent))
    storage.mode = mode
    if mode == "after":
        await agent.publish_compaction(plan, summary="brief")
        assert agent.compaction_count == 1 and storage.attempts == 1
        with pytest.raises(ValueError):
            await agent.publish_compaction(plan, summary="brief")
        assert storage.attempts == 1
    else:
        with pytest.raises(SessionPersistenceError):
            await agent.publish_compaction(plan, summary="brief")
        assert agent.messages == old_context and agent.compaction_count == 0
        assert not agent.is_running
        if mode == "partial":
            corrupt = await storage.read_all()
            with pytest.raises(SessionPersistenceError):
                await PersonalAgent.load(config, provider=FakeProvider([]), storage=storage)
            assert await storage.read_all() == corrupt
            with pytest.raises(SessionPersistenceError):
                await agent.run("must not execute")
        else:
            storage.mode = "normal"
            await agent.run("continue without retrying compaction")
            assert agent.compaction_count == 0 and storage.attempts == 1
    assert len(provider.calls) == (3 if mode == "before" else 2)


@pytest.mark.anyio
@pytest.mark.parametrize(
    "mode,committed", [("pause_before", False), ("pause_after", True), ("block_read", True)]
)
@pytest.mark.parametrize("cancel_via", ["caller", "agent"])
async def test_cancel_waits_for_reconciliation_and_new_input_cannot_race(
    tmp_path: Path, mode, committed, cancel_via
):
    storage = CheckpointStorage()
    agent, _, provider, config = await _ready(tmp_path, storage)
    storage.mode = mode
    plan = agent.plan_compaction(_boundary(agent))
    publisher = asyncio.create_task(agent.publish_compaction(plan, summary="brief"))
    await asyncio.wait_for(storage.started.wait(), 5)
    assert agent.is_running and agent.is_compacting
    with pytest.raises(RuntimeError):
        await agent.run("racing prompt")
    with pytest.raises(RuntimeError):
        agent.plan_compaction(_boundary(agent))
    with pytest.raises(RuntimeError):
        await agent.publish_compaction(plan, summary="racing")
    if mode == "block_read":
        await asyncio.wait_for(storage.read_started.wait(), 5)
    (publisher.cancel if cancel_via == "caller" else agent.cancel)()
    await asyncio.sleep(0)
    (publisher.cancel if cancel_via == "caller" else agent.cancel)()
    await asyncio.sleep(0)
    if mode == "block_read":
        assert not publisher.done() and agent.is_running
        storage.read_release.set()
    with pytest.raises(asyncio.CancelledError):
        await publisher
    assert not agent.is_running and not agent.is_compacting
    assert agent.compaction_count == int(committed)
    assert storage.attempts == 1 and len(provider.calls) == 2
    assert not any(m.text == "racing prompt" for m in agent.history_messages)
    restored = await PersonalAgent.load(config, provider=FakeProvider([]), storage=storage)
    assert restored.messages == agent.messages


@pytest.mark.anyio
@pytest.mark.parametrize(
    "kind",
    [
        "boundary",
        "receipt_missing",
        "digest",
        "ids",
        "version",
        "notice",
        "legacy",
        "usage",
        "hidden_tool",
    ],
)
async def test_restore_rejects_corrupt_or_unsupported_checkpoints_without_writes(
    tmp_path: Path, kind
):
    path = tmp_path / "session.jsonl"
    # A real temporary Shell effect proves restoration never replays it.
    call = ToolCall(id="effect", name="bash", arguments={"command": "printf x >> counter.txt"})
    provider = FakeProvider(
        [
            [
                assistant_start(),
                tool_call_end(call),
                assistant_done(AssistantMessage(content=[call])),
            ],
            _reply("done " * 2000),
            _reply("recent reply"),
        ]
    )
    agent, storage, provider, config = await _ready(tmp_path, JsonlSessionStorage(path), provider)
    await agent.publish_compaction(
        agent.plan_compaction(_boundary(agent)), summary="completed earlier effect"
    )
    rows = await storage.read_all()
    entry, receipt = rows[-2:]
    if kind == "boundary":
        entry.first_kept_entry_id = "missing"
    elif kind == "receipt_missing":
        rows.pop()
    elif kind == "digest":
        receipt.data["source_digest"] = "0" * 64
    elif kind == "ids":
        receipt.data["source_entry_ids"] = []
    elif kind == "version":
        receipt.data["version"] = 2
    elif kind == "notice":
        entry.summary = "unmarked summary"
    elif kind == "legacy":
        entry.replaces_entry_ids = [rows[3].id]
    elif kind == "usage":
        entry.usage = Usage(input=10)
    else:
        next(
            e.message
            for e in rows
            if isinstance(e, MessageEntry) and isinstance(e.message, ToolResultMessage)
        ).tool_call_id = "wrong"
    path.write_text("".join(entry_to_json_line(row) for row in rows))
    corrupt = path.read_bytes()
    with pytest.raises(SessionPersistenceError):
        await PersonalAgent.load(
            config, provider=FakeProvider([]), storage=JsonlSessionStorage(path)
        )
    assert path.read_bytes() == corrupt and (tmp_path / "counter.txt").read_text() == "x"


@pytest.mark.anyio
async def test_valid_tool_batches_and_repaired_tail_stay_paired_after_restore(tmp_path: Path):
    (tmp_path / "owned.txt").write_text("owned result")
    calls = [ToolCall(id=f"r{i}", name="read", arguments={"path": "owned.txt"}) for i in range(2)]
    provider = FakeProvider(
        [
            [
                assistant_start(),
                *[tool_call_end(call) for call in calls],
                assistant_done(AssistantMessage(content=calls)),
            ],
            _reply("large " * 2000),
            _reply("recent reply"),
        ]
    )
    agent, storage, _, config = await _ready(tmp_path, provider=provider)
    for entry_id, message in zip(agent.context_entry_ids, agent.messages, strict=True):
        if isinstance(message, ToolResultMessage):
            with pytest.raises(ValueError):
                agent.plan_compaction(entry_id)
    await agent.publish_compaction(
        agent.plan_compaction(_boundary(agent)), summary="read completed"
    )
    assert len(agent.history_messages) == 7 and not repair_tool_history(agent.messages).changed
    # Crash-tail append: only missing error results are repaired; never rerun read.
    rows = await storage.read_all()
    user = MessageEntry(parent_id=rows[-1].id, message=UserMessage(content="interrupted latest"))
    interrupted = MessageEntry(parent_id=user.id, message=AssistantMessage(content=[calls[0]]))
    await storage.append_batch((user, interrupted))
    restored_provider = FakeProvider([])
    restored = await PersonalAgent.load(config, provider=restored_provider, storage=storage)
    assert isinstance(restored.messages[-1], ToolResultMessage) and restored.messages[-1].is_error
    assert not repair_tool_history(restored.messages).changed and not restored_provider.calls
    assert restored.compaction_count == 1


@pytest.mark.anyio
async def test_active_run_ephemeral_agent_and_unfinished_prefix_cannot_be_compacted(tmp_path: Path):
    ephemeral = PersonalAgent(
        PersonalAgentConfig(model="fake", cwd=tmp_path), provider=FakeProvider([])
    )
    with pytest.raises(ValueError):
        ephemeral.plan_compaction("none")
    agent, storage, provider, _ = await _ready(tmp_path)
    plan = agent.plan_compaction(_boundary(agent))
    entered, release = asyncio.Event(), asyncio.Event()

    async def block(event):
        if event.type == "message_end" and event.message.role == "user":
            entered.set()
            await release.wait()

    agent.subscribe(block)
    running = asyncio.create_task(agent.run("active prompt"))
    await asyncio.wait_for(entered.wait(), 5)
    try:
        with pytest.raises(RuntimeError):
            await agent.publish_compaction(plan, summary="brief")
    finally:
        release.set()
        await running
    # New unanswered user followed by another user must not be hidden as a
    # completed prefix, even if a later tool-free turn did finish.
    rows = await storage.read_all()
    a = MessageEntry(parent_id=rows[-1].id, message=UserMessage(content="unanswered"))
    b = MessageEntry(parent_id=a.id, message=UserMessage(content="retain"))
    await storage.append_batch((a, b))
    from tau_personal.persistence.projection import plan_compaction

    with pytest.raises(ValueError):
        plan_compaction(await storage.read_all(), b.id)


@pytest.mark.anyio
async def test_telegram_status_distinguishes_full_history_and_projection_without_compact_command(
    tmp_path: Path,
):

    peer = FakeTelegram()
    provider = FakeProvider([_reply("long reply " * 600), _reply("recent reply")])
    app = TelegramApplication(
        TelegramSettings(
            user_id=7, chat_id=7, model="fake", cwd=tmp_path, data_dir=tmp_path / "data"
        ),
        client=peer,
        provider=provider,
        clock=lambda: 1000,
        sleep=no_sleep,
    )
    await app.start()
    try:
        await app.handle_update(update(1, "PRIVATE_OLD_PROMPT"))
        await wait_text(peer, "long reply")
        await app.handle_update(update(2, "recent prompt"))
        await wait_text(peer, "recent reply")
        agent = app.agent
        await agent.publish_compaction(
            agent.plan_compaction(_boundary(agent)), summary="PRIVATE_SUMMARY"
        )
        path = tmp_path / "data" / "sessions" / f"{app.session_id}.jsonl"
        before = path.read_bytes()
        await app.handle_update(update(3, "/status"))
        text = await wait_text(peer, "完整历史 4 条消息")
        assert "模型投影 3 条" in text and "压缩记录 1" in text
        assert "PRIVATE_OLD_PROMPT" not in text and "PRIVATE_SUMMARY" not in text
        assert path.read_bytes() == before and len(provider.calls) == 2
        await app.handle_update(update(4, "/compact"))
        await wait_text(peer, "暂不支持")
        assert path.read_bytes() == before and len(provider.calls) == 2
    finally:
        await app.aclose()


@pytest.mark.anyio
async def test_real_http_provider_and_shell_restore_use_projection_without_repeating_effect(
    tmp_path: Path,
):
    from test_personal_delivery import _reply as wire_reply
    from test_personal_delivery import _tool as wire_tool

    requests = []
    frames = [
        wire_tool("bash", {"command": "printf x >> counter.txt"}),
        wire_reply("OLD_PRIVATE_REPLY_" * 600),
        wire_reply("recent reply"),
        wire_reply("continued"),
    ]
    reads = [40, 50, 90, 0]

    def handler(request):
        payload = json.loads(request.content)
        requests.append(payload)
        index = len(requests) - 1
        assert index < 4, "Unexpected model replay"
        if index == 3:
            text = json.dumps(payload["messages"])
            assert "OLD_PRIVATE_" not in text and "printf x >> counter.txt" not in text
            assert "brief earlier work" in text
        frame = frames[index]
        usage = {
            "choices": [],
            "usage": {
                "prompt_tokens": 150,
                "completion_tokens": 5,
                "prompt_tokens_details": {"cached_tokens": reads[index]},
            },
        }
        return httpx.Response(
            200,
            text=f"data: {json.dumps(frame)}\n\ndata: {json.dumps(usage)}\n\ndata: [DONE]\n\n",
            headers={"content-type": "text/event-stream"},
        )

    path = tmp_path / "real.jsonl"
    config = PersonalAgentConfig(model="gateway-model", cwd=tmp_path)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        provider = OpenAICompatibleProvider(
            OpenAICompatibleConfig(
                api_key="TEST_ONLY_KEY",
                base_url="https://model.invalid/v1",
                max_retries=0,
            ),
            client=http,
        )
        agent = await PersonalAgent.load(
            config, provider=provider, storage=JsonlSessionStorage(path)
        )
        await agent.run("OLD_PRIVATE_PROMPT")
        await agent.run("recent prompt")
        assert (tmp_path / "counter.txt").read_text() == "x"
        usage = agent.cache_usage
        assert usage.cache_read == 180 and len(usage.records) == 3
        original = path.read_bytes()
        await agent.publish_compaction(
            agent.plan_compaction(_boundary(agent)), summary="brief earlier work"
        )
        assert agent.cache_usage == usage and len(requests) == 3
        saved = path.read_bytes()
        assert saved.startswith(original)
        restored = await PersonalAgent.load(
            config, provider=provider, storage=JsonlSessionStorage(path)
        )
        assert path.read_bytes() == saved and len(requests) == 3
        assert restored.cache_usage == usage
        await restored.run("next task")
        assert len(requests) == 4 and (tmp_path / "counter.txt").read_text() == "x"
        assert restored.cache_usage.cache_read == 180
        assert len(restored.cache_usage.records) == 4


@pytest.mark.anyio
async def test_unknown_commit_read_failure_blocks_old_owner_but_reload_can_confirm(tmp_path: Path):
    storage = CheckpointStorage()
    agent, _, provider, config = await _ready(tmp_path, storage)
    before = agent.messages
    plan = agent.plan_compaction(_boundary(agent))
    storage.mode = "fail_read"
    with pytest.raises(SessionPersistenceError):
        await agent.publish_compaction(plan, summary="brief")
    assert agent.messages == before and agent.persistence_error is not None
    storage.fail_reads = False
    with pytest.raises(SessionPersistenceError):
        await agent.run("do not replay")
    restored = await PersonalAgent.load(config, provider=FakeProvider([]), storage=storage)
    assert restored.compaction_count == 1 and len(provider.calls) == 2
    assert not any(m.text == "do not replay" for m in restored.history_messages)


@pytest.mark.anyio
async def test_external_new_input_is_detected_before_checkpoint_write(tmp_path: Path):
    storage = CheckpointStorage()
    agent, _, provider, config = await _ready(tmp_path, storage)
    plan = agent.plan_compaction(_boundary(agent))
    rows = await storage.read_all()
    await storage.append_batch(
        (MessageEntry(parent_id=rows[-1].id, message=UserMessage(content="external input")),)
    )
    external = await storage.read_all()
    with pytest.raises(SessionPersistenceError):
        await agent.publish_compaction(plan, summary="brief")
    assert await storage.read_all() == external and storage.attempts == 0
    restored = await PersonalAgent.load(config, provider=FakeProvider([]), storage=storage)
    assert restored.history_messages[-1].text == "external input" and len(provider.calls) == 2


@pytest.mark.anyio
@pytest.mark.parametrize("reason", ["error", "aborted", "length", "stop"])
async def test_error_aborted_or_incomplete_prefix_is_pinned(tmp_path: Path, reason):
    agent, storage, _, config = await _ready(tmp_path)
    rows = await storage.read_all()
    user = MessageEntry(parent_id=rows[-1].id, message=UserMessage(content="uncertain turn"))
    failed = MessageEntry(
        parent_id=user.id,
        message=AssistantMessage(stop_reason=reason, error_message="unknown effect"),
    )
    latest = MessageEntry(parent_id=failed.id, message=UserMessage(content="latest"))
    await storage.append_batch((user, failed, latest))
    restored = await PersonalAgent.load(config, provider=FakeProvider([]), storage=storage)
    with pytest.raises(ValueError):
        restored.plan_compaction(latest.id)
    # Earlier settled history can still be covered without hiding the failed span.
    plan = restored.plan_compaction(user.id)
    await restored.publish_compaction(plan, summary="completed old work")
    assert [m.text for m in restored.messages[-3:]] == ["uncertain turn", "", "latest"]
