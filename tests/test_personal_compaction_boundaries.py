"""Offline characterization of no_boundary: no real sessions, credentials or HTTP."""

import json
import re
import socket
from pathlib import Path

import pytest

from pi_event_helpers import assistant_error, assistant_start
from tau_agent.messages import AssistantMessage, ToolCall, ToolResultMessage, UserMessage
from tau_agent.session import JsonlSessionStorage, MessageEntry
from tau_ai import FakeProvider
from tau_personal import PersonalAgent, PersonalAgentConfig
from tau_personal.runtime.compaction import CompactionRejected
from test_personal_compact_command import _app
from test_personal_projection import _reply
from test_personal_summary import _summary
from test_telegram_app import FakeTelegram, update, wait_text


@pytest.fixture(autouse=True)
def no_external_network(monkeypatch):
    """Even an accidental provider substitution must not reach a real service."""
    original = socket.socket.connect

    def reject(*args, **kwargs):
        pytest.fail("Offline compaction reproduction attempted network access")

    def connect(sock, address):
        if sock.family in {socket.AF_INET, socket.AF_INET6}:
            reject()
        return original(sock, address)

    monkeypatch.setattr(socket, "getaddrinfo", reject)
    monkeypatch.setattr(socket.socket, "connect", connect)
    monkeypatch.setattr(socket.socket, "connect_ex", reject)


def complete(label="latest", *, long=False):
    return [
        UserMessage(content=f"{label} request"),
        AssistantMessage(content=(f"{label} evidence " * 600) if long else f"{label} answer"),
    ]


def tool_span(*, recovered=False):
    call = ToolCall(
        id="old-shell", name="bash", arguments={"command": "echo replay >> replayed.txt"}
    )
    messages = [
        UserMessage(content="old tool request"),
        AssistantMessage(content=[call], stop_reason="toolUse"),
        ToolResultMessage(
            tool_call_id=call.id,
            tool_name=call.name,
            content="synthetic failed tool result " * 300,
            is_error=True,
        ),
    ]
    if recovered:
        messages.append(
            AssistantMessage(content="Failure explained; do not repeat unknown effects.")
        )
    return messages


def unfinished(label):
    if label == "unanswered":
        return [UserMessage(content="unanswered old request")]
    if label == "tool_without_final":
        return tool_span()
    reason = "stop" if label == "empty_stop" else label
    return [
        UserMessage(content="incomplete old request"),
        AssistantMessage(
            content="" if label == "empty_stop" else "partial old evidence", stop_reason=reason
        ),
    ]


async def restored(tmp_path, messages, *, provider=None):
    """Build only synthetic JSONL, then restore through the real Journal/Agent."""
    path = tmp_path / "synthetic-session.jsonl"
    storage = JsonlSessionStorage(path)
    config = PersonalAgentConfig(model="fake", cwd=tmp_path)
    await PersonalAgent.load(config, provider=FakeProvider([]), storage=storage)
    parent = (await storage.read_all())[-1].id
    batch = []
    for message in messages:
        entry = MessageEntry(parent_id=parent, message=message)
        batch.append(entry)
        parent = entry.id
    if batch:
        await storage.append_batch(batch)
    provider = (
        provider if provider is not None else FakeProvider([_summary("brief synthetic old work")])
    )
    agent = await PersonalAgent.load(config, provider=provider, storage=storage)
    return agent, storage, provider, config, path


async def refused_without_writes(agent, path, provider):
    before, history, projection = path.read_bytes(), agent.history_messages, agent.messages
    calls, attempts, checkpoints = (
        len(provider.calls),
        agent.summary_attempt_count,
        agent.compaction_count,
    )
    with pytest.raises(CompactionRejected) as caught:
        await agent.compact()
    assert caught.value.reason == "no_boundary"
    assert "没有可摘要的完整旧轮次" in str(caught.value)
    assert path.read_bytes() == before
    assert agent.history_messages == history and agent.messages == projection
    assert len(provider.calls) == calls and agent.summary_attempt_count == attempts
    assert agent.compaction_count == checkpoints and agent.persistence_error is None
    assert not (path.parent / "replayed.txt").exists()


@pytest.mark.anyio
@pytest.mark.parametrize(
    "case",
    [
        "empty",
        "only_latest",
        "error",
        "aborted",
        "length",
        "empty_stop",
        "unanswered",
        "tool_without_final",
    ],
)
async def test_no_boundary_refusal_precedes_summary_request_and_publication(tmp_path: Path, case):
    messages = (
        []
        if case == "empty"
        else complete(long=True)
        if case == "only_latest"
        else unfinished(case) + complete()
    )
    agent, _, provider, _, path = await restored(tmp_path, messages)
    await refused_without_writes(agent, path, provider)
    assert not provider.calls and agent.summary_attempt_count == agent.compaction_count == 0


@pytest.mark.anyio
async def test_two_complete_turns_compact_even_when_model_capacity_is_unknown(tmp_path: Path):
    agent, storage, provider, config, path = await restored(
        tmp_path, complete("old", long=True) + complete()
    )
    before, history = path.read_bytes(), agent.history_messages
    result = await agent.compact()
    assert agent.context_usage.context_window_tokens is None  # unknown capacity is not no_boundary
    assert result.covered_messages == 2 and result.tokens_after < result.tokens_before
    assert len(provider.calls) == 1 and provider.calls[0][3] == []
    material = json.loads(provider.calls[0][2][0].text)
    assert len(material["sources"]) == 2 and "latest request" not in provider.calls[0][2][0].text
    assert agent.history_messages == history and agent.messages[-2:] == history[-2:]
    assert path.read_bytes().startswith(before)
    assert agent.summary_attempt_count == agent.compaction_count == 1
    saved, projection = path.read_bytes(), agent.messages
    fresh = FakeProvider([])
    reopened = await PersonalAgent.load(config, provider=fresh, storage=storage)
    assert reopened.messages == projection and reopened.history_messages == history
    assert path.read_bytes() == saved and not fresh.calls


@pytest.mark.anyio
@pytest.mark.parametrize("failure", ["error", "aborted", "length", "unanswered"])
async def test_clean_prefix_can_compact_once_without_hiding_failed_middle(tmp_path: Path, failure):
    agent, _, provider, _, path = await restored(
        tmp_path, complete("clean old", long=True) + unfinished(failure) + complete()
    )
    original = agent.history_messages
    failed_user_id = agent.context_entry_ids[2]
    result = await agent.compact()
    assert result.covered_messages == 2 and len(provider.calls) == 1
    assert agent.context_entry_ids[1] == failed_user_id
    assert agent.messages[1:] == original[2:] and agent.history_messages == original
    assert "incomplete old request" not in provider.calls[0][2][0].text
    assert "unanswered old request" not in provider.calls[0][2][0].text
    # Once the clean prefix is replaced, the pinned span still prevents the next compaction.
    await refused_without_writes(agent, path, provider)
    assert agent.summary_attempt_count == agent.compaction_count == 1


@pytest.mark.anyio
async def test_failed_tool_with_normal_final_answer_is_eligible_and_never_replayed(tmp_path: Path):
    agent, _, provider, _, path = await restored(tmp_path, tool_span(recovered=True) + complete())
    original = agent.history_messages
    result = await agent.compact()
    assert result.covered_messages == 4 and result.tokens_after < result.tokens_before
    assert len(provider.calls) == 1 and provider.calls[0][3] == []
    assert "synthetic failed tool result" in provider.calls[0][2][0].text
    assert agent.history_messages == original
    assert not (tmp_path / "replayed.txt").exists() and path.exists()


@pytest.mark.anyio
async def test_unanswered_latest_turn_is_retained_while_clean_older_turn_compacts(tmp_path: Path):
    agent, _, provider, _, _ = await restored(
        tmp_path, complete("old", long=True) + [UserMessage(content="latest unanswered request")]
    )
    original = agent.history_messages
    result = await agent.compact()
    assert result.covered_messages == 2 and result.retained_messages == 1
    assert agent.messages[-1] == original[-1] and agent.history_messages == original
    assert "latest unanswered request" not in provider.calls[0][2][0].text


@pytest.mark.anyio
async def test_more_normal_turns_and_restart_do_not_unpin_earliest_error(tmp_path: Path):
    provider = FakeProvider([_reply(f"normal later answer {i}") for i in range(3)])
    agent, storage, _, config, path = await restored(
        tmp_path, unfinished("error") + complete(), provider=provider
    )
    await refused_without_writes(agent, path, provider)
    for i in range(3):
        await agent.run(f"normal later request {i}")
    assert len(agent.history_messages) == 10 and len(provider.calls) == 3
    assert all(call[3] for call in provider.calls)  # business requests, never a tools=[] summary
    await refused_without_writes(agent, path, provider)
    fresh = FakeProvider([])
    reopened = await PersonalAgent.load(config, provider=fresh, storage=storage)
    await refused_without_writes(reopened, path, fresh)
    assert not fresh.calls and reopened.summary_attempt_count == reopened.compaction_count == 0


@pytest.mark.anyio
async def test_telegram_reproduces_current_generic_diagnostic_without_a_summary_http_call(
    tmp_path: Path,
):
    peer = FakeTelegram()
    provider = FakeProvider(
        [
            [assistant_start(), assistant_error("synthetic upstream failure")],
            _reply("synthetic normal answer"),
        ]
    )
    app = _app(tmp_path, peer, provider)
    await app.start()
    try:
        await app.handle_update(update(1, "synthetic first question"))
        await wait_text(peer, "模型未正常生成")
        await app.handle_update(update(2, "synthetic next question"))
        await wait_text(peer, "synthetic normal answer")
        assert app.agent is not None
        path = tmp_path / "data" / "sessions" / f"{app.session_id}.jsonl"
        before = path.read_bytes()
        await app.handle_update(update(3, "/compact"))
        feedback = await wait_text(peer, "未压缩：没有可摘要的完整旧轮次")
        assert re.search(r"请求编号：[0-9a-f]{64}", feedback)
        assert "上下文摘要/发布" in feedback
        # Characterizes the current misleading presentation, not a proposed new UX contract.
        assert "类别：原因未知" in feedback and "HTTP：未报告/不可确认" in feedback
        assert "synthetic upstream failure" not in feedback
        assert len(provider.calls) == 2 and path.read_bytes() == before
        assert app.agent.summary_attempt_count == app.agent.compaction_count == 0
        assert app.failure is None and app.agent.persistence_error is None
    finally:
        await app.aclose()
