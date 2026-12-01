"""C1 context budgeting: rough counts, per-call refusal, no history reduction."""

from pathlib import Path

import pytest

from pi_event_helpers import assistant_done, assistant_start, tool_call_end
from tau_agent.messages import AssistantMessage, ToolCall, ToolResultMessage, Usage, UserMessage
from tau_agent.session import JsonlSessionStorage
from tau_ai import FakeProvider
from tau_coding.context_window import (
    estimate_message_tokens,
    estimate_text_tokens,
    estimate_tool_tokens,
)
from tau_coding.tools import create_coding_tools
from tau_personal import ContextLimitError, PersonalAgent, PersonalAgentConfig
from tau_personal.channels.telegram.app import TelegramApplication, TelegramSettings
from tau_personal.runtime.context import ContextBudget, ContextBudgetProvider
from test_telegram_app import FakeTelegram, no_sleep, update, wait_text


def _reply(text: str):
    return [assistant_start(), assistant_done(AssistantMessage(content=text))]


def test_estimate_reuses_tau_character_helpers_and_is_readonly(tmp_path: Path) -> None:
    call = ToolCall(id="read", name="read", arguments={"path": "file.txt"})
    messages = [
        UserMessage(content="中文和代码 print('test')"),
        AssistantMessage(content=[call]),
        ToolResultMessage(tool_call_id="read", tool_name="read", content="result\n" * 500),
    ]
    tools = create_coding_tools(cwd=tmp_path)
    before = [message.model_dump_json() for message in messages]
    usage = ContextBudget(100_000, 4096).estimate(
        system="SYSTEM_MARKER", messages=messages, tools=tools
    )
    assert usage.system_tokens == estimate_text_tokens("SYSTEM_MARKER")
    assert usage.message_tokens == sum(estimate_message_tokens(message) for message in messages)
    assert usage.tool_tokens == sum(estimate_tool_tokens(tool) for tool in tools)
    assert usage.total_tokens == usage.system_tokens + usage.message_tokens + usage.tool_tokens
    assert usage.message_count == 3 and usage.tool_count == 4
    assert usage.input_budget_tokens == 95_904
    assert usage.remaining_tokens == 95_904 - usage.total_tokens
    assert [message.model_dump_json() for message in messages] == before
    assert "SYSTEM_MARKER" not in usage.status_text() and "file.txt" not in usage.status_text()


@pytest.mark.parametrize(
    "tokens,state", [(79, "ok"), (80, "near_limit"), (100, "near_limit"), (101, "over_limit")]
)
def test_soft_warning_and_hard_budget_boundaries(tokens: int, state: str) -> None:
    usage = ContextBudget(120, 20).estimate(system="a" * (tokens * 4), messages=(), tools=())
    assert usage.total_tokens == tokens and usage.state == state
    assert usage.remaining_tokens == 100 - tokens


def test_unknown_window_is_explicit_and_provider_usage_is_not_a_char_estimate() -> None:
    message = AssistantMessage(content="short", usage=Usage(total_tokens=999_999))
    usage = ContextBudget().estimate(system="system", messages=(message,), tools=())
    assert usage.context_window_tokens is None
    assert usage.input_budget_tokens is None and usage.remaining_tokens is None
    assert usage.state == "unknown" and "容量未知" in usage.status_text()
    assert usage.total_tokens < 100


@pytest.mark.parametrize(
    "window,output", [(0, 1), (-1, 1), (True, 1), (10, 10), (9, 10), (None, 0), (None, True)]
)
def test_invalid_budget_fails_closed(window, output) -> None:
    with pytest.raises(ValueError):
        ContextBudget(window, output)


@pytest.mark.anyio
async def test_guard_forwards_original_request_and_records_attempt() -> None:
    provider = FakeProvider([_reply("done")])
    guard = ContextBudgetProvider(provider, ContextBudget(100, 10))
    messages = [UserMessage(content="hello")]
    stream = guard.stream_response(
        model="fake", system="system", messages=messages, tools=[], session_id="test"
    )
    async for _event in stream:
        pass
    assert len(provider.calls) == 1
    assert provider.calls[0][0] == "fake" and provider.calls[0][1] == "system"
    assert provider.calls[0][2] == messages and provider.calls[0][3] == []
    assert guard.last_request is not None and guard.last_request.state == "ok"
    assert not hasattr(guard, "aclose")  # Provider ownership remains with the caller


@pytest.mark.anyio
@pytest.mark.parametrize("oversized", ["system", "tools"])
async def test_first_call_counts_system_and_four_schemas_before_backend(
    tmp_path: Path, oversized: str
) -> None:
    provider = FakeProvider([])
    system = "SYSTEM_SECRET_MARKER" * 500 if oversized == "system" else "small system"
    probe = PersonalAgent(
        PersonalAgentConfig(model="fake", cwd=tmp_path, system=system), provider=FakeProvider([])
    )
    window = (
        100
        if oversized == "system"
        else probe.context_usage.system_tokens
        + estimate_message_tokens(UserMessage(content="hello"))
        + 11
    )
    agent = PersonalAgent(
        PersonalAgentConfig(
            model="fake",
            cwd=tmp_path,
            system=system,
            context_window_tokens=window,
            max_output_tokens=10,
        ),
        provider=provider,
    )
    assert agent.context_usage.tool_tokens > 0
    with pytest.raises(ContextLimitError) as caught:
        await agent.run("hello")
    assert not provider.calls and not agent.is_running
    assert agent.last_context_request is not None
    assert agent.last_context_request.state == "over_limit"
    assert "SYSTEM_SECRET_MARKER" not in str(caught.value)
    assert "SYSTEM_SECRET_MARKER" not in agent.context_usage.status_text()


@pytest.mark.anyio
async def test_exact_budget_allows_request_and_final_answer_is_not_retroactively_refused(
    tmp_path: Path,
) -> None:
    probe = PersonalAgent(
        PersonalAgentConfig(model="fake", cwd=tmp_path), provider=FakeProvider([])
    )
    required = probe.context_usage.total_tokens + estimate_message_tokens(
        UserMessage(content="hello")
    )
    provider = FakeProvider([_reply("large final answer" * 1000)])
    agent = PersonalAgent(
        PersonalAgentConfig(
            model="fake",
            cwd=tmp_path,
            context_window_tokens=required + 20,
            max_output_tokens=20,
        ),
        provider=provider,
    )
    await agent.run("hello")
    assert len(provider.calls) == 1
    assert agent.last_context_request is not None
    assert agent.last_context_request.remaining_tokens == 0
    assert agent.context_usage.state == "over_limit"  # next request needs space
    assert agent.messages[-1].text.startswith("large final answer")
    with pytest.raises(ContextLimitError):
        await agent.run("next")
    assert len(provider.calls) == 1


@pytest.mark.anyio
async def test_large_tool_result_blocks_only_next_call_and_preserves_history(
    tmp_path: Path,
) -> None:
    (tmp_path / "large.txt").write_text("x" * 16_000)
    probe = PersonalAgent(
        PersonalAgentConfig(model="fake", cwd=tmp_path), provider=FakeProvider([])
    )
    window = probe.context_usage.total_tokens + 500
    call = ToolCall(id="read", name="read", arguments={"path": "large.txt"})
    provider = FakeProvider(
        [
            [
                assistant_start(),
                tool_call_end(call),
                assistant_done(AssistantMessage(content=[call])),
            ],
            _reply("must not generate"),
        ]
    )
    path = tmp_path / "session.jsonl"
    config = PersonalAgentConfig(
        model="fake", cwd=tmp_path, context_window_tokens=window, max_output_tokens=20
    )
    agent = await PersonalAgent.load(config, provider=provider, storage=JsonlSessionStorage(path))
    prefix = path.read_bytes()
    with pytest.raises(ContextLimitError):
        await agent.run("read")
    assert len(provider.calls) == 1
    assert (
        agent.last_context_request is not None and agent.last_context_request.state == "over_limit"
    )
    assert path.read_bytes().startswith(prefix)
    assert [message.role for message in agent.messages] == ["user", "assistant", "toolResult"]
    assert isinstance(agent.messages[-1], ToolResultMessage)
    assert agent.messages[-1].text == "x" * 16_000
    assert not agent.messages[-1].is_error
    before_reload = path.read_bytes()
    restored = await PersonalAgent.load(
        config, provider=FakeProvider([]), storage=JsonlSessionStorage(path)
    )
    assert restored.messages == agent.messages
    assert path.read_bytes() == before_reload
    assert restored.context_usage.state == "over_limit"


@pytest.mark.anyio
async def test_unknown_token_window_keeps_original_character_guard(tmp_path: Path) -> None:
    provider = FakeProvider([])
    agent = PersonalAgent(
        PersonalAgentConfig(model="fake", cwd=tmp_path, max_context_chars=1), provider=provider
    )
    with pytest.raises(ContextLimitError):
        await agent.run("hello")
    assert not provider.calls and agent.last_context_request is None
    assert not agent.messages


@pytest.mark.anyio
async def test_reading_usage_never_writes_session_or_calls_model(tmp_path: Path) -> None:
    provider = FakeProvider([_reply("done")])
    path = tmp_path / "session.jsonl"
    agent = await PersonalAgent.load(
        PersonalAgentConfig(model="fake", cwd=tmp_path),
        provider=provider,
        storage=JsonlSessionStorage(path),
    )
    await agent.run("hello")
    before = path.read_bytes()
    messages = agent.messages
    for _ in range(3):
        assert agent.context_usage.total_tokens > 0
        assert "容量未知" in agent.context_usage.status_text()
    assert path.read_bytes() == before and agent.messages == messages
    assert len(provider.calls) == 1


@pytest.mark.anyio
async def test_status_before_agent_load_is_not_zero_usage_or_a_session_load(tmp_path: Path) -> None:
    peer, provider = FakeTelegram(), FakeProvider([])
    app = TelegramApplication(
        TelegramSettings(
            user_id=7,
            chat_id=7,
            model="fake",
            cwd=tmp_path,
            data_dir=tmp_path / "data",
            context_window_tokens=20_000,
            max_output_tokens=128,
        ),
        client=peer,
        provider=provider,
        clock=lambda: 1000,
        sleep=no_sleep,
    )
    await app.start()
    try:
        await app.handle_update(update(1, "/status"))
        text = await wait_text(peer, "上下文尚未载入")
        assert "用量/缓存尚未载入" in text
        assert "20000" in text and "128" in text
        assert app.agent is None and not provider.calls
        assert not (tmp_path / "data" / "sessions").exists()
    finally:
        await app.aclose()


@pytest.mark.anyio
@pytest.mark.parametrize("window", [None, 20_000])
async def test_status_reports_current_estimate_without_history_writes_or_secrets(
    tmp_path: Path, window
) -> None:
    peer, provider = FakeTelegram(), FakeProvider([_reply("public reply")])
    app = TelegramApplication(
        TelegramSettings(
            user_id=7,
            chat_id=7,
            model="fake",
            cwd=tmp_path,
            data_dir=tmp_path / "data",
            context_window_tokens=window,
            max_output_tokens=128,
        ),
        client=peer,
        provider=provider,
        clock=lambda: 1000,
        sleep=no_sleep,
    )
    await app.start()
    try:
        await app.handle_update(update(1, "PRIVATE_PROMPT_MARKER"))
        await wait_text(peer, "public reply")
        history = tmp_path / "data" / "sessions" / f"{app.session_id}.jsonl"
        before = history.read_bytes()
        await app.handle_update(update(2, "/status"))
        text = await wait_text(peer, "Tau 字符粗估")
        assert "系统" in text and "消息" in text and "工具" in text
        assert "PRIVATE_PROMPT_MARKER" not in text and str(tmp_path) not in text
        assert ("容量未知" in text) is (window is None)
        if window is not None:
            assert "输入预算 19872" in text and "回复预留 128" in text
        assert len(provider.calls) == 1 and history.read_bytes() == before
    finally:
        await app.aclose()


@pytest.mark.anyio
async def test_token_budget_refusal_reaches_worker_and_bot_as_context_limit(tmp_path: Path) -> None:
    peer, provider = FakeTelegram(), FakeProvider([])
    app = TelegramApplication(
        TelegramSettings(
            user_id=7,
            chat_id=7,
            model="fake",
            cwd=tmp_path,
            data_dir=tmp_path / "data",
            context_window_tokens=100,
            max_output_tokens=10,
        ),
        client=peer,
        provider=provider,
        clock=lambda: 1000,
        sleep=no_sleep,
    )
    await app.start()
    try:
        await app.handle_update(update(1, "hello"))
        await wait_text(peer, "上下文估算或字符保护已超限")
        await app.handle_update(update(2, "/status"))
        assert "估算超限" in await wait_text(peer, "Tau 字符粗估")
        assert not provider.calls and app.failure is None
    finally:
        await app.aclose()
