import asyncio
from pathlib import Path

import pytest

from pi_event_helpers import assistant_done, assistant_error, assistant_start, tool_call_end
from tau_agent.events import AgentEvent, MessageEndEvent, ToolExecutionStartEvent
from tau_agent.messages import AssistantMessage, ToolCall, ToolResultMessage, UserMessage
from tau_agent.provider_events import AssistantMessageEvent
from tau_ai import FakeProvider
from tau_personal import PersonalAgent, PersonalAgentConfig


def _reply(text: str) -> list[AssistantMessageEvent]:
    return [assistant_start(), assistant_done(AssistantMessage(content=text))]


def _tool_stream(call: ToolCall) -> list[AssistantMessageEvent]:
    return [
        assistant_start(),
        tool_call_end(call),
        assistant_done(AssistantMessage(content=[call])),
    ]


@pytest.mark.anyio
async def test_fake_channel_receives_harness_events_and_final_reply(tmp_path: Path) -> None:
    provider = FakeProvider([_reply("先从 Harness 读起。"), _reply("第二条回复")])
    agent = PersonalAgent(PersonalAgentConfig(model="fake", cwd=tmp_path), provider=provider)
    events: list[AgentEvent] = []
    replies: list[str] = []

    async def fake_channel(event: AgentEvent) -> None:
        events.append(event)
        if (
            isinstance(event, MessageEndEvent)
            and isinstance(event.message, AssistantMessage)
            and event.message.stop_reason == "stop"
        ):
            replies.append(event.message.text)

    unsubscribe = agent.subscribe(fake_channel)
    await agent.run("帮我学习 Tau")

    assert replies == ["先从 Harness 读起。"]
    assert events[0].type == "agent_start"
    assert events[-1].type == "agent_end"
    assert [message.role for message in agent.messages] == ["user", "assistant"]
    assert not agent.is_running
    assert provider.calls[0][0] == "fake"
    assert str(tmp_path.resolve()) in provider.calls[0][1]

    unsubscribe()
    await agent.run("继续")
    assert replies == ["先从 Harness 读起。"]
    assert [message.role for message in agent.messages] == [
        "user",
        "assistant",
        "user",
        "assistant",
    ]


@pytest.mark.anyio
async def test_real_tau_tools_execute_through_harness_in_explicit_workspace(tmp_path: Path) -> None:
    calls = [
        ToolCall(id="write-1", name="write", arguments={"path": "note.txt", "content": "before"}),
        ToolCall(
            id="edit-1",
            name="edit",
            arguments={"path": "note.txt", "edits": [{"oldText": "before", "newText": "after"}]},
        ),
        ToolCall(id="read-1", name="read", arguments={"path": "note.txt"}),
        ToolCall(id="bash-1", name="bash", arguments={"command": "printf personal-agent"}),
    ]
    provider = FakeProvider([*[_tool_stream(call) for call in calls], _reply("已完成")])
    agent = PersonalAgent(PersonalAgentConfig(model="fake", cwd=tmp_path), provider=provider)
    events: list[AgentEvent] = []
    agent.subscribe(events.append)

    await agent.run("测试四个工具")

    assert (tmp_path / "note.txt").read_text() == "after"
    assert [tool.name for tool in provider.calls[0][3]] == ["read", "write", "edit", "bash"]
    results = [message for message in agent.messages if isinstance(message, ToolResultMessage)]
    assert [message.tool_name for message in results] == ["write", "edit", "read", "bash"]
    assert not any(message.is_error for message in results)
    assert results[2].text == "after"
    assert "personal-agent" in results[3].text
    assert len([event for event in events if event.type == "tool_execution_end"]) == 4
    assert isinstance(agent.messages[-1], AssistantMessage)
    assert agent.messages[-1].text == "已完成"


@pytest.mark.anyio
async def test_invalid_tool_arguments_become_error_result_not_host_failure(tmp_path: Path) -> None:
    call = ToolCall(id="bad-read", name="read", arguments={"path": 42})
    provider = FakeProvider([_tool_stream(call), _reply("请提供有效路径")])
    agent = PersonalAgent(PersonalAgentConfig(model="fake", cwd=tmp_path), provider=provider)

    await agent.run("读取文件")

    result = next(message for message in agent.messages if isinstance(message, ToolResultMessage))
    assert result.is_error
    assert not agent.is_running
    assert isinstance(agent.messages[-1], AssistantMessage)
    assert agent.messages[-1].text == "请提供有效路径"


@pytest.mark.anyio
async def test_provider_error_is_preserved_even_with_normal_agent_end(tmp_path: Path) -> None:
    provider = FakeProvider([[assistant_start(), assistant_error("fake model unavailable")]])
    agent = PersonalAgent(PersonalAgentConfig(model="fake", cwd=tmp_path), provider=provider)
    events: list[AgentEvent] = []
    agent.subscribe(events.append)

    await agent.run("你好")

    errors = [
        event.message
        for event in events
        if isinstance(event, MessageEndEvent) and isinstance(event.message, AssistantMessage)
    ]
    assert errors[-1].stop_reason == "error"
    assert errors[-1].error_message == "fake model unavailable"
    assert events[-1].type == "agent_end"
    assert not agent.is_running


@pytest.mark.anyio
@pytest.mark.parametrize("cancel_from", ["agent", "caller", "timeout"])
async def test_cancel_and_timeout_drain_run_and_emit_tool_repair(
    tmp_path: Path, cancel_from: str
) -> None:
    call = ToolCall(id="interrupted", name="read", arguments={"path": "never-read.txt"})
    provider = FakeProvider([_tool_stream(call), _reply("可以继续")])
    config = PersonalAgentConfig(
        model="fake", cwd=tmp_path, run_timeout_seconds=0.1 if cancel_from == "timeout" else 180
    )
    agent = PersonalAgent(config, provider=provider)
    started = asyncio.Event()
    cleaned = asyncio.Event()
    events: list[AgentEvent] = []

    async def block_before_tool(event: AgentEvent) -> None:
        if isinstance(event, ToolExecutionStartEvent):
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                cleaned.set()

    agent.subscribe(events.append)
    unsubscribe = agent.subscribe(block_before_tool)
    task = asyncio.create_task(agent.run("读取文件"))
    await asyncio.wait_for(started.wait(), timeout=5)
    assert agent.is_running
    with pytest.raises(RuntimeError, match="already running"):
        await agent.run("不能并发")

    if cancel_from == "agent":
        agent.cancel()
    elif cancel_from == "caller":
        task.cancel()
    expected = TimeoutError if cancel_from == "timeout" else asyncio.CancelledError
    with pytest.raises(expected):
        await asyncio.wait_for(task, timeout=5)

    assert cleaned.is_set()
    assert not agent.is_running
    assert len(provider.calls) == 1
    repair_events = [
        event
        for event in events
        if isinstance(event, MessageEndEvent) and isinstance(event.message, ToolResultMessage)
    ]
    assert len(repair_events) == 1
    assert repair_events[0].message.tool_call_id == "interrupted"
    assert repair_events[0].message.is_error
    assert agent.messages[-1] == repair_events[0].message

    unsubscribe()
    await agent.run("继续学习")
    assert isinstance(agent.messages[-1], AssistantMessage)
    assert agent.messages[-1].text == "可以继续"
    assert isinstance(provider.calls[1][2][-1], UserMessage)


@pytest.mark.anyio
async def test_repeated_cancellation_waits_for_cleanup_before_admitting_next_run(
    tmp_path: Path,
) -> None:
    call = ToolCall(id="interrupted", name="read", arguments={"path": "unused.txt"})
    provider = FakeProvider([_tool_stream(call)])
    agent = PersonalAgent(PersonalAgentConfig(model="fake", cwd=tmp_path), provider=provider)
    started = asyncio.Event()
    cleaning = asyncio.Event()
    release_cleanup = asyncio.Event()
    events: list[AgentEvent] = []

    async def slow_cleanup(event: AgentEvent) -> None:
        if isinstance(event, ToolExecutionStartEvent):
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                cleaning.set()
                await release_cleanup.wait()

    agent.subscribe(events.append)
    agent.subscribe(slow_cleanup)
    task = asyncio.create_task(agent.run("read"))
    await asyncio.wait_for(started.wait(), timeout=5)
    task.cancel()
    await asyncio.wait_for(cleaning.wait(), timeout=5)
    task.cancel()
    agent.cancel()
    await asyncio.sleep(0)  # let the second cancellation reach the owner
    assert agent.is_running
    with pytest.raises(RuntimeError, match="already running"):
        await agent.run("too early")

    release_cleanup.set()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, timeout=5)
    assert not agent.is_running
    assert any(
        isinstance(event, MessageEndEvent) and isinstance(event.message, ToolResultMessage)
        for event in events
    )


@pytest.mark.anyio
async def test_subscriber_failure_propagates_and_releases_run(tmp_path: Path) -> None:
    provider = FakeProvider([_reply("first"), _reply("second")])
    agent = PersonalAgent(PersonalAgentConfig(model="fake", cwd=tmp_path), provider=provider)

    def fail(event: AgentEvent) -> None:
        if isinstance(event, MessageEndEvent) and isinstance(event.message, AssistantMessage):
            raise OSError("fake event sink failed")

    unsubscribe = agent.subscribe(fail)
    with pytest.raises(OSError, match="fake event sink failed"):
        await agent.run("first")
    assert not agent.is_running

    unsubscribe()
    await agent.run("second")
    assert isinstance(agent.messages[-1], AssistantMessage)
    assert agent.messages[-1].text == "second"


@pytest.mark.anyio
async def test_no_implicit_project_or_home_resource_loading(tmp_path: Path) -> None:
    extension = tmp_path / ".tau" / "extensions" / "do_not_load.py"
    extension.parent.mkdir(parents=True)
    extension.write_text('raise RuntimeError("must not import project code")')
    (tmp_path / "AGENTS.md").write_text("PRIVATE_PROJECT_INSTRUCTIONS")
    provider = FakeProvider([_reply("done")])
    agent = PersonalAgent(PersonalAgentConfig(model="fake", cwd=tmp_path), provider=provider)

    await agent.run("阅读源码")

    assert "PRIVATE_PROJECT_INSTRUCTIONS" not in provider.calls[0][1]
    assert extension.is_file()


@pytest.mark.anyio
async def test_turn_budget_stops_tool_loop(tmp_path: Path) -> None:
    (tmp_path / "note.txt").write_text("hello")
    call = ToolCall(id="read-1", name="read", arguments={"path": "note.txt"})
    provider = FakeProvider([_tool_stream(call), _reply("should not be requested")])
    agent = PersonalAgent(
        PersonalAgentConfig(model="fake", cwd=tmp_path, max_turns=1), provider=provider
    )

    await agent.run("read")

    assert len(provider.calls) == 1
    error = agent.messages[-1]
    assert isinstance(error, AssistantMessage)
    assert error.stop_reason == "error"
    assert "max_turns=1" in (error.error_message or "")


@pytest.mark.anyio
@pytest.mark.parametrize("text", ["", "   ", "x" * 17])
async def test_invalid_input_never_reaches_provider(tmp_path: Path, text: str) -> None:
    provider = FakeProvider([])
    agent = PersonalAgent(
        PersonalAgentConfig(model="fake", cwd=tmp_path, max_input_chars=16), provider=provider
    )

    with pytest.raises(ValueError):
        await agent.run(text)

    assert not provider.calls
    assert not agent.messages
    assert not agent.is_running


@pytest.mark.parametrize(
    "model,turns,timeout,input_limit",
    [
        (" ", 20, 180, 16000),
        ("fake", 0, 180, 16000),
        ("fake", 20, 0, 16000),
        ("fake", 20, float("inf"), 16000),
        ("fake", 20, float("nan"), 16000),
        ("fake", 20, 180, 0),
    ],
)
def test_invalid_config_rejected_before_running(
    tmp_path: Path, model: str, turns: int, timeout: float, input_limit: int
) -> None:
    with pytest.raises(ValueError):
        PersonalAgent(
            PersonalAgentConfig(
                model=model,
                cwd=tmp_path,
                max_turns=turns,
                run_timeout_seconds=timeout,
                max_input_chars=input_limit,
            ),
            provider=FakeProvider([]),
        )


def test_workspace_must_be_existing_directory(tmp_path: Path) -> None:
    file = tmp_path / "not-a-directory"
    file.write_text("file")
    for cwd in [file, tmp_path / "missing"]:
        with pytest.raises(ValueError, match="directory"):
            PersonalAgent(PersonalAgentConfig(model="fake", cwd=cwd), provider=FakeProvider([]))
