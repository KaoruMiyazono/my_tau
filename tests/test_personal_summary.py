"""C2.2a summary generation/accounting, before enabling channel commands."""

import asyncio
import json
from pathlib import Path

import pytest

from pi_event_helpers import assistant_done, assistant_error, assistant_start
from tau_agent.messages import AssistantMessage, ThinkingContent, ToolCall
from tau_agent.session import CustomEntry, InMemorySessionStorage, JsonlSessionStorage
from tau_ai import FakeProvider
from tau_personal import PersonalAgent
from tau_personal.persistence.summary import SUMMARY_NAMESPACE, summary_attempts
from tau_personal.runtime.compaction import CompactionRejected, SummaryModelError
from test_personal_projection import _ready, _reply
from test_personal_usage import _reported


def _summary(text="brief earlier task", *, read=20):
    message = _reported(total=100, output=5, read=read)
    message.content = AssistantMessage(content=text).content
    return [assistant_start(), assistant_done(message)]


@pytest.mark.anyio
async def test_summary_request_is_tool_free_audited_accounted_and_restored(tmp_path: Path):
    provider = FakeProvider(
        [_reply("PRIVATE_OLD_REPLY " * 700), _reply("recent reply"), _summary(), _reply("next")]
    )
    path = tmp_path / "session.jsonl"
    agent, storage, _, config = await _ready(tmp_path, JsonlSessionStorage(path), provider)
    before = path.read_bytes()
    old_messages = agent.history_messages
    result = await agent.compact()
    assert result.tokens_after < result.tokens_before and result.covered_messages == 2
    assert agent.history_messages == old_messages and path.read_bytes().startswith(before)
    assert agent.compaction_count == 1 and agent.summary_attempt_count == 1
    assert len(provider.calls) == 3 and provider.calls[-1][3] == []
    payload = json.loads(provider.calls[-1][2][0].text)
    assert [r["entry_id"] for r in payload["sources"]] == list(
        agent._journal._entries[-4].data["source_entry_ids"]
    )
    assert "PRIVATE_OLD_REPLY" in provider.calls[-1][2][0].text
    assert "recent prompt" not in provider.calls[-1][2][0].text
    entries = await storage.read_all()
    records = [
        e for e in entries if isinstance(e, CustomEntry) and e.namespace == SUMMARY_NAMESPACE
    ]
    assert len(records) == 2
    assert "PRIVATE_OLD_REPLY" not in "".join(e.model_dump_json() for e in records)
    assert entries[-1].data["version"] == 3
    assert entries[-2].usage.cache_read == 20
    assert agent.cache_usage.cache_read == 20 and agent.cache_usage.summary_attempts == 1
    saved = path.read_bytes()
    restored_provider = FakeProvider([_reply("later")])
    restored = await PersonalAgent.load(
        config, provider=restored_provider, storage=JsonlSessionStorage(path)
    )
    assert restored.messages == agent.messages and path.read_bytes() == saved
    assert restored.cache_usage == agent.cache_usage and not restored_provider.calls
    await restored.run("next")
    assert "PRIVATE_OLD_REPLY" not in "".join(m.text for m in restored_provider.calls[0][2])
    assert (
        restored.cache_usage.records[-1].output_tokens is None
    )  # recent business, not old summary
    assert restored.cache_usage.cache_read == 20


@pytest.mark.anyio
@pytest.mark.parametrize("mode", ["empty", "length", "tool", "large", "not_smaller", "error"])
async def test_failed_or_unpublished_response_still_records_usage_once(tmp_path: Path, mode):
    msg = _reported(total=100, output=5, read=20)
    msg.content = AssistantMessage(content="brief").content
    if mode == "empty":
        msg.content = []
    if mode == "tool":
        msg.content = [ToolCall(id="evil", name="bash", arguments={"command": "NEVER_EXECUTE"})]
    if mode == "large":
        msg.content = AssistantMessage(content="x" * 33_000).content
    if mode == "not_smaller":
        msg.content = AssistantMessage(content="x" * 20_000).content
    events = [assistant_start(), assistant_done(msg, "length" if mode == "length" else None)]
    if mode == "error":
        events = [assistant_start(), assistant_error("PRIVATE_PROVIDER_ERROR")]
    provider = FakeProvider([_reply("long " * 1700), _reply("recent reply"), events])
    agent, storage, _, config = await _ready(tmp_path, provider=provider)
    original = agent.messages
    with pytest.raises((CompactionRejected, SummaryModelError)):
        await agent.compact()
    assert agent.messages == original and agent.compaction_count == 0
    assert len(provider.calls) == 3 and agent.summary_attempt_count == 1
    attempts = summary_attempts(await storage.read_all(), validate_sources=True)
    assert next(iter(attempts.values())).finish is not None
    assert agent.cache_usage.cache_read == (None if mode == "error" else 20)
    assert "PRIVATE_PROVIDER_ERROR" not in "".join(
        e.model_dump_json() for e in await storage.read_all()
    )
    restored_provider = FakeProvider([])
    restored = await PersonalAgent.load(config, provider=restored_provider, storage=storage)
    assert not restored_provider.calls and restored.compaction_count == 0
    assert restored.summary_attempt_count == 1


@pytest.mark.anyio
async def test_no_safe_span_and_oversize_input_do_not_call_summary_model(
    tmp_path: Path, monkeypatch
):
    from tau_personal.runtime import agent as module

    agent, storage, provider, _ = await _ready(tmp_path)
    monkeypatch.setattr(module, "MAX_SUMMARY_INPUT_TOKENS", 1)
    before = await storage.read_all()
    with pytest.raises(CompactionRejected, match="输入预算"):
        await agent.compact()
    assert await storage.read_all() == before and len(provider.calls) == 2
    fresh = await PersonalAgent.load(
        agent._config, provider=FakeProvider([]), storage=InMemorySessionStorage()
    )
    with pytest.raises(CompactionRejected, match="没有可摘要"):
        await fresh.compact()


@pytest.mark.anyio
async def test_thinking_omission_is_explicit_and_not_replaced_by_tool_result_truncation(
    tmp_path: Path,
):
    old = AssistantMessage(
        content=[
            ThinkingContent(thinking="SECRET_THINKING"),
            *AssistantMessage(content="long text " * 1000).content,
        ]
    )
    provider = FakeProvider(
        [[assistant_start(), assistant_done(old)], _reply("recent reply"), _summary()]
    )
    agent, storage, _, _ = await _ready(tmp_path, provider=provider)
    result = await agent.compact()
    assert result.omitted_thinking == 1
    text = provider.calls[-1][2][0].text
    assert "SECRET_THINKING" not in text and "thinking_omitted_ids" in text
    start = next(a.start for a in summary_attempts(await storage.read_all()).values())
    assert len(start.omitted_thinking_ids) == 1


class HangingSummary(FakeProvider):
    def __init__(self):
        super().__init__([_reply("long " * 1800), _reply("recent reply")])
        self.entered = asyncio.Event()
        self.signal = None
        self.closed = False

    def stream_response(self, **kwargs):
        if self._streams:
            return super().stream_response(**kwargs)
        self.calls.append((kwargs["model"], kwargs["system"], kwargs["messages"], kwargs["tools"]))
        self.signal = kwargs["signal"]

        async def iterate():
            try:
                self.entered.set()
                await asyncio.Event().wait()
                yield assistant_start()
            finally:
                self.closed = True

        return iterate()


@pytest.mark.anyio
async def test_cancel_records_unknown_usage_and_never_publishes_or_replays(tmp_path: Path):
    provider = HangingSummary()
    agent, storage, _, config = await _ready(tmp_path, provider=provider)
    before = agent.messages
    task = asyncio.create_task(agent.compact())
    await asyncio.wait_for(provider.entered.wait(), 5)
    assert agent.is_compacting
    agent.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert provider.signal.is_cancelled() and provider.closed
    assert not agent.is_running and agent.messages == before
    attempt = next(iter(summary_attempts(await storage.read_all()).values()))
    assert attempt.finish.status == "cancelled" and attempt.finish.usage is None
    restored = await PersonalAgent.load(config, provider=FakeProvider([]), storage=storage)
    assert restored.compaction_count == 0 and restored.summary_attempt_count == 1
    assert restored.cache_usage.records[-1].input_tokens is None


@pytest.mark.anyio
async def test_timeout_settles_attempt_and_closes_stream(tmp_path: Path):
    from dataclasses import replace

    provider = HangingSummary()
    agent, storage, _, _ = await _ready(tmp_path, provider=provider)
    agent._config = replace(agent._config, run_timeout_seconds=0.02)
    with pytest.raises(TimeoutError):
        await agent.compact()
    assert provider.closed and provider.signal.is_cancelled()
    assert not agent.is_running and agent.compaction_count == 0
    assert (
        next(iter(summary_attempts(await storage.read_all()).values())).finish.status == "timeout"
    )


@pytest.mark.anyio
async def test_unfinished_registered_attempt_is_recovered_without_generation(tmp_path: Path):
    from tau_personal.persistence.summary import SummaryStart
    from tau_personal.runtime.compaction import SUMMARY_SYSTEM, digest, summary_material

    agent, storage, provider, config = await _ready(tmp_path)
    plan = agent.plan_compaction(agent.context_entry_ids[-2])
    material, omitted = summary_material(plan)
    await agent._journal.start_summary(
        SummaryStart(
            first_kept_entry_id=plan.first_kept_entry_id,
            source_head_id=plan.head_id,
            source_digest=plan.source_digest,
            source_entry_ids=list(plan.source_entry_ids),
            payload_digest=digest(SUMMARY_SYSTEM + "\n" + material),
            omitted_thinking_ids=list(omitted),
            model="fake",
            input_tokens_estimate=100,
            input_chars=len(material),
            output_reserve=4096,
        )
    )
    new = FakeProvider([])
    restored = await PersonalAgent.load(config, provider=new, storage=storage)
    assert not new.calls and restored.summary_attempt_count == 1
    assert (
        next(iter(summary_attempts(await storage.read_all()).values())).finish.status
        == "interrupted"
    )
    rows = await storage.read_all()
    await PersonalAgent.load(config, provider=new, storage=storage)
    assert await storage.read_all() == rows  # recovery is not another summary attempt


@pytest.mark.anyio
@pytest.mark.parametrize("mode", ["tool_event", "stream_size", "output_tokens"])
async def test_bad_stream_is_closed_and_never_runs_tools(tmp_path: Path, mode):
    from pi_event_helpers import text_delta, tool_call_end

    if mode == "tool_event":
        events = [
            assistant_start(),
            tool_call_end(ToolCall(id="x", name="write", arguments={})),
            *_summary()[-1:],
        ]
    elif mode == "stream_size":
        events = [assistant_start(), text_delta("x" * 33_000)]
    else:
        msg = _reported(output=9999)
        msg.content = AssistantMessage(content="short").content
        events = [assistant_start(), assistant_done(msg)]
    provider = FakeProvider([_reply("large " * 2000), _reply("recent reply"), events])
    agent, storage, _, _ = await _ready(tmp_path, provider=provider)
    with pytest.raises(CompactionRejected):
        await agent.compact()
    assert agent.compaction_count == 0 and agent.summary_attempt_count == 1
    assert len(provider.calls) == 3


@pytest.mark.anyio
async def test_repeated_generated_compactions_keep_all_attempt_usage(tmp_path: Path):
    provider = FakeProvider(
        [
            _reply("large " * 2000),
            _reply("recent " * 600),
            _summary("first summary"),
            _reply("third"),
            _summary("S"),
        ]
    )
    agent, storage, _, config = await _ready(tmp_path, provider=provider)
    await agent.compact()
    await agent.run("third prompt")
    await agent.compact()
    assert agent.compaction_count == 2 and agent.summary_attempt_count == 2
    assert agent.cache_usage.cache_read == 40
    restored = await PersonalAgent.load(config, provider=FakeProvider([]), storage=storage)
    assert restored.cache_usage == agent.cache_usage
