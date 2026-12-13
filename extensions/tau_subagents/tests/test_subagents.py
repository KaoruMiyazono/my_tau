import asyncio
import sys
from dataclasses import replace
from pathlib import Path
from types import ModuleType

import pytest

from tau_agent.events import ToolExecutionEndEvent
from tau_agent.harness import SimpleCancellationToken
from tau_agent.messages import AssistantMessage, TextContent, ToolCall, UserMessage
from tau_agent.session.storage import InMemorySessionStorage
from tau_agent.tools import AgentTool
from tau_ai.events import AssistantDoneEvent
from tau_ai.fake import FakeProvider
from tau_coding.extensions.api import NullUiBridge, SidebarContent
from tau_coding.paths import TauPaths
from tau_coding.resources import TauResourcePaths
from tau_coding.session import CodingSession, CodingSessionConfig

EXTENSION = Path(__file__).resolve().parents[1]


def _reply(text: str) -> list[AssistantDoneEvent]:
    message = AssistantMessage(content=[TextContent(text=text)])
    return [AssistantDoneEvent(type="done", reason="stop", message=message)]


async def _parent(
    tmp_path: Path,
    provider: FakeProvider | None = None,
    *,
    session_id: str | None = None,
) -> CodingSession:
    cwd = tmp_path / "workspace"
    cwd.mkdir(exist_ok=True)
    paths = TauPaths(home=tmp_path / "tau", agents_home=tmp_path / "agents-home")
    return await CodingSession.load(
        CodingSessionConfig(
            cwd=cwd,
            resource_paths=TauResourcePaths(root=paths.home, paths=paths),
            storage=InMemorySessionStorage(),
            provider=provider or FakeProvider([]),
            session_id=session_id,
            provider_name="test",
            model="fake-model",
            extension_paths=(EXTENSION,),
            extensions_enabled=False,
            trust_override="decline",
        )
    )


def _tool(parent: CodingSession, name: str = "subagent") -> AgentTool:
    return next(tool for tool in parent.tools if tool.name == name)


def _latest_extension_module() -> ModuleType:
    # Every parent load creates a new synthetic module; earlier test modules may survive.
    return next(
        module
        for module in reversed(tuple(sys.modules.values()))
        if getattr(module, "__file__", None) == str(EXTENSION / "extension.py")
        and module.__name__.startswith("tau_extension_")
    )


def test_lists_profiles_from_tau_home_but_not_project(tmp_path: Path) -> None:
    async def run() -> None:
        parent = await _parent(tmp_path)
        try:
            agents = tmp_path / "tau" / "agents"
            agents.mkdir(parents=True)
            (agents / "scout.md").write_text(
                "---\nname: scout\ndescription: Custom scout\ntools:\n---\nCustom prompt\n"
            )
            (agents / "bad.md").write_text(
                "---\nname: bad\ndescription: Invalid\ntools: bash\n---\nBody\n"
            )
            project_agents = parent.cwd / ".tau" / "agents"
            project_agents.mkdir(parents=True)
            (project_agents / "scout.md").write_text(
                "---\nname: scout\ndescription: Project scout\n---\nBody\n"
            )
            result = await _tool(parent, "subagent_agents").execute("list", {})
            assert "scout (user; tools: none): Custom scout" in result.text
            assert "Warning: bad.md" in result.text
            assert "Project scout" not in result.text
            assert parent.handle_command("/subagents").message == result.text
        finally:
            await parent.aclose()

    asyncio.run(run())


def test_delegation_round_trip_with_real_child_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def run() -> None:
        tool_call = ToolCall(
            id="delegate", name="subagent", arguments={"agent": "scout", "task": "Find widgets"}
        )
        provider = FakeProvider(
            [
                [
                    AssistantDoneEvent(
                        type="done",
                        reason="toolUse",
                        message=AssistantMessage(content=[tool_call], stop_reason="toolUse"),
                    )
                ],
                _reply("Parent synthesis"),
            ]
        )
        parent = await _parent(tmp_path, provider)
        child_provider = FakeProvider([_reply("Child finding")])
        original_load = CodingSession.load
        children: list[CodingSession] = []

        async def child_load(config: CodingSessionConfig) -> CodingSession:
            assert config.provider is None
            assert config.requested_provider == "test"
            assert config.requested_model == "fake-model"
            assert config.trust_override == "decline"
            assert config.cwd == parent.cwd
            child = await original_load(
                replace(config, provider=child_provider, provider_settings=None)
            )
            children.append(child)
            return child

        try:
            monkeypatch.setattr(CodingSession, "load", child_load)
            events = [event async for event in parent.prompt("Private parent chat")]
            end = next(event for event in events if isinstance(event, ToolExecutionEndEvent))
            assert not end.is_error
            assert end.result.details == {
                "results": [{"agent": "scout", "status": "completed", "text": "Child finding"}]
            }
            assert len(provider.calls) == 2
            assert "Child finding" in str(provider.calls[-1][2][-1])
            model, system, messages, tools = child_provider.calls[0]
            assert model == "fake-model"
            assert "Investigate the delegated question" in system
            assert [message.text for message in messages if isinstance(message, UserMessage)] == [
                "Delegated task:\n\nFind widgets"
            ]
            assert [tool.name for tool in tools] == ["read"]
            assert not children[0].extension_runtime.active
        finally:
            await parent.aclose()

    asyncio.run(run())


def test_parallel_runs_are_bounded_ordered_and_isolate_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def run() -> None:
        parent = await _parent(tmp_path)
        module = _latest_extension_module()
        first_two_started = asyncio.Event()
        started: list[str] = []
        active = peak = 0

        async def child(config: CodingSessionConfig, task: str) -> tuple[str, str]:
            nonlocal active, peak
            started.append(task)
            active += 1
            peak = max(peak, active)
            if len(started) == 2:
                first_two_started.set()
            try:
                await first_two_started.wait()
                if task == "first":
                    await asyncio.sleep(0.01)
                if task == "second":
                    raise ValueError("sensitive provider details")
                return "completed", task
            finally:
                active -= 1

        try:
            monkeypatch.setattr(module, "_run_child", child)
            tool = _tool(parent)
            with pytest.raises(ValueError, match="Unknown agent"):
                await tool.execute(
                    "bad",
                    {
                        "tasks": [
                            {"agent": "scout", "task": "valid"},
                            {"agent": "missing", "task": "invalid"},
                        ]
                    },
                )
            assert not started
            result = await asyncio.wait_for(
                tool.execute(
                    "batch",
                    {
                        "tasks": [
                            {"agent": "scout", "task": "first"},
                            {"agent": "reviewer", "task": "second"},
                            {"agent": "oracle", "task": "third"},
                        ]
                    },
                ),
                timeout=5,
            )
            assert peak == 2
            assert result.details == {
                "results": [
                    {"agent": "scout", "status": "completed", "text": "first"},
                    {
                        "agent": "reviewer",
                        "status": "error",
                        "text": "Child execution failed (ValueError).",
                    },
                    {"agent": "oracle", "status": "completed", "text": "third"},
                ]
            }
            assert "sensitive provider details" not in result.text
        finally:
            await parent.aclose()

    asyncio.run(run())


@pytest.mark.parametrize("method", ["token", "task", "timeout"])
def test_dispatch_stops_and_drains_children(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, method: str
) -> None:
    async def run() -> None:
        parent = await _parent(tmp_path)
        module = _latest_extension_module()
        started = asyncio.Event()
        closed = asyncio.Event()
        token = SimpleCancellationToken()

        async def never_finishes(config: CodingSessionConfig, task: str) -> tuple[str, str]:
            started.set()
            try:
                await asyncio.Future()
            finally:
                await asyncio.sleep(0)
                closed.set()
            raise AssertionError("unreachable")

        try:
            monkeypatch.setattr(module, "_run_child", never_finishes)
            if method == "timeout":
                monkeypatch.setattr(module, "TASK_TIMEOUT", 0.05)
            job = asyncio.create_task(
                _tool(parent).execute("one", {"agent": "oracle", "task": "think"}, token)
            )
            await asyncio.wait_for(started.wait(), timeout=5)
            if method == "task":
                job.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await asyncio.wait_for(job, timeout=5)
            elif method == "token":
                token.cancel()
                with pytest.raises(RuntimeError, match="cancelled"):
                    await asyncio.wait_for(job, timeout=5)
            else:
                assert "(timeout)" in (await asyncio.wait_for(job, timeout=5)).text
            assert closed.is_set()
        finally:
            await parent.aclose()

    asyncio.run(run())


async def _background(parent: CodingSession, task: str = "think") -> str:
    launch = await _tool(parent).execute("start", {"agent": "oracle", "task": task, "async": True})
    details = launch.details
    assert isinstance(details, dict)
    runs = details["runs"]
    assert isinstance(runs, list) and len(runs) == 1
    row = runs[0]
    assert isinstance(row, dict) and row["status"] == "queued"
    run_id = row["id"]
    assert isinstance(run_id, str)
    return run_id


def test_background_wait_can_poll_or_cancel_without_stopping_work(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def run() -> None:
        parent = await _parent(tmp_path)
        started = asyncio.Event()
        release = asyncio.Event()

        async def child(config: CodingSessionConfig, task: str) -> tuple[str, str]:
            started.set()
            await release.wait()
            return "completed", "background answer"

        try:
            monkeypatch.setattr(_latest_extension_module(), "_run_child", child)
            run_id = await _background(parent)
            await asyncio.wait_for(started.wait(), timeout=5)
            wait = _tool(parent, "subagent_wait")
            status = _tool(parent, "subagent_status")
            poll = await wait.execute("poll", {"id": run_id, "timeout_seconds": 0})
            assert "(running)" in poll.text
            token = SimpleCancellationToken()
            waiter = asyncio.create_task(wait.execute("wait", {"id": run_id}, token))
            await asyncio.sleep(0)
            token.cancel()
            with pytest.raises(RuntimeError, match="background run continues"):
                await asyncio.wait_for(waiter, timeout=5)
            assert "(running)" in (await status.execute("list", {})).text
            release.set()
            final = await asyncio.wait_for(wait.execute("wait", {"id": run_id}), timeout=5)
            assert final.details == {
                "runs": [
                    {
                        "id": run_id,
                        "agent": "oracle",
                        "status": "completed",
                        "text": "background answer",
                    }
                ]
            }
            assert "background answer" not in (await status.execute("status", {"id": run_id})).text
        finally:
            await parent.aclose()

    asyncio.run(run())


@pytest.mark.parametrize("reason", ["stop", "reload", "quit"])
def test_background_cleanup_is_awaited(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reason: str
) -> None:
    async def run() -> None:
        parent = await _parent(tmp_path)
        started = asyncio.Event()
        cleanup = asyncio.Event()
        closed = asyncio.Event()

        async def child(config: CodingSessionConfig, task: str) -> tuple[str, str]:
            started.set()
            try:
                await asyncio.Future()
            finally:
                cleanup.set()
                await asyncio.sleep(0)
                closed.set()
            raise AssertionError("unreachable")

        try:
            monkeypatch.setattr(_latest_extension_module(), "_run_child", child)
            run_id = await _background(parent)
            await asyncio.wait_for(started.wait(), timeout=5)
            if reason == "stop":
                stop = _tool(parent, "subagent_stop")
                stops = await asyncio.wait_for(
                    asyncio.gather(
                        stop.execute("stop1", {"id": run_id}), stop.execute("stop2", {"id": run_id})
                    ),
                    timeout=5,
                )
                assert all("(cancelled)" in result.text for result in stops)
            elif reason == "reload":
                await asyncio.wait_for(parent.reload(), timeout=5)
                status = _tool(parent, "subagent_status")
                with pytest.raises(ValueError, match="Unknown background run ID"):
                    await status.execute("status", {"id": run_id})
            else:
                await asyncio.wait_for(parent.aclose(), timeout=5)
            assert cleanup.is_set() and closed.is_set()
        finally:
            await parent.aclose()

    asyncio.run(run())


def test_background_queue_is_bounded_and_queued_runs_can_be_stopped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def run() -> None:
        parent = await _parent(tmp_path)
        started: list[str] = []
        active = asyncio.Event()

        async def child(config: CodingSessionConfig, task: str) -> tuple[str, str]:
            started.append(task)
            if len(started) == 2:
                active.set()
            await asyncio.Future()
            raise AssertionError("unreachable")

        try:
            monkeypatch.setattr(_latest_extension_module(), "_run_child", child)
            ids = [await _background(parent, str(index)) for index in range(8)]
            await asyncio.wait_for(active.wait(), timeout=5)
            with pytest.raises(RuntimeError, match="At most 8"):
                await _background(parent, "overflow")
            result = await _tool(parent, "subagent_stop").execute("stop", {"id": ids[-1]})
            assert "(cancelled)" in result.text
            assert started == ["0", "1"]
            await _background(parent, "replacement")
        finally:
            await parent.aclose()

    asyncio.run(run())


def test_background_checkpoints_restore_and_resume_real_child_history(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def run() -> None:
        original_load = CodingSession.load
        original = await _parent(tmp_path, session_id="owner")
        child_provider = FakeProvider([_reply("First answer Ω"), _reply("Second answer")])

        async def child_load(config: CodingSessionConfig) -> CodingSession:
            return await original_load(
                replace(config, provider=child_provider, provider_settings=None)
            )

        async def finish(parent: CodingSession, run_id: str) -> str:
            result = await asyncio.wait_for(
                _tool(parent, "subagent_wait").execute("wait", {"id": run_id}), timeout=5
            )
            return result.text

        try:
            with monkeypatch.context() as patch:
                patch.setattr(CodingSession, "load", child_load)
                origin = await _background(original, "Original question")
                assert "First answer Ω" in await finish(original, origin)
            checkpoint = next((tmp_path / "tau" / "subagent-runs").glob("*/*.json"))
            assert checkpoint.stat().st_mode & 0o077 == 0
            await original.reload()
            assert "First answer Ω" in await finish(original, origin)
        finally:
            await original.aclose()

        stranger = await _parent(tmp_path, session_id="unrelated")
        try:
            status = _tool(stranger, "subagent_status")
            with pytest.raises(ValueError, match="Unknown background run ID"):
                await status.execute("status", {"id": origin})
        finally:
            await stranger.aclose()

        restored = await _parent(tmp_path, session_id="owner")
        try:
            assert "First answer Ω" in (
                restored.handle_command(f"/subagent-runs {origin}").message or ""
            )
            assert "First answer Ω" in await finish(restored, origin)
            with monkeypatch.context() as patch:
                patch.setattr(CodingSession, "load", child_load)
                result = await _tool(restored, "subagent_resume").execute(
                    "resume", {"id": origin, "message": "Follow up"}
                )
                details = result.details
                assert isinstance(details, dict)
                rows = details["runs"]
                assert isinstance(rows, list) and isinstance(rows[0], dict)
                successor = rows[0]["id"]
                assert isinstance(successor, str) and successor != origin
                assert rows[0]["resumed_from"] == origin
                assert "Second answer" in await finish(restored, successor)
            messages = child_provider.calls[-1][2]
            assert any(
                isinstance(msg, AssistantMessage) and msg.text == "First answer Ω"
                for msg in messages
            )
            assert isinstance(messages[-1], UserMessage) and "Follow up" in messages[-1].text
        finally:
            await restored.aclose()

    asyncio.run(run())


def test_interrupted_launch_is_not_restarted_automatically(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def run() -> None:
        original = await _parent(tmp_path, session_id="interrupted-parent")
        try:
            origin = await _background(original, "Finish interrupted task")
            checkpoint = next((tmp_path / "tau" / "subagent-runs").glob("*/*.json"))
            launch_state = checkpoint.read_bytes()
            assert b'"status":"interrupted"' in launch_state
        finally:
            await original.aclose()

        # Simulate the last durable state at an abrupt exit, before terminal cleanup.
        checkpoint.write_bytes(launch_state)
        restored = await _parent(tmp_path, session_id="interrupted-parent")
        started = asyncio.Event()
        seen: list[str] = []

        async def child(config: CodingSessionConfig, task: str) -> tuple[str, str]:
            seen.append(task)
            started.set()
            return "completed", "recovered"

        try:
            monkeypatch.setattr(_latest_extension_module(), "_run_child", child)
            await restored.emit_pending_session_start()
            status = await _tool(restored, "subagent_status").execute("status", {"id": origin})
            assert "(interrupted)" in status.text and not seen
            await _tool(restored, "subagent_resume").execute("resume", {"id": origin})
            await asyncio.wait_for(started.wait(), timeout=5)
            assert "Finish interrupted task" in seen[0]
        finally:
            await restored.aclose()

    asyncio.run(run())


def test_workflow_validates_all_stages_and_passes_findings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def run() -> None:
        parent = await _parent(tmp_path)
        started: list[str] = []

        async def child(config: CodingSessionConfig, task: str) -> tuple[str, str]:
            started.append(task)
            if task.startswith("stop here"):
                return "error", "stage failed"
            return "completed", f"Finding from {task.splitlines()[0]}"

        try:
            monkeypatch.setattr(_latest_extension_module(), "_run_child", child)
            tool = _tool(parent, "subagent_workflow")
            with pytest.raises(ValueError, match="Unknown agent"):
                await tool.execute(
                    "invalid",
                    {
                        "stages": [
                            {"tasks": [{"agent": "scout", "task": "inspect"}]},
                            {"tasks": [{"agent": "missing", "task": "never start"}]},
                        ]
                    },
                )
            assert not started
            result = await tool.execute(
                "workflow",
                {
                    "stages": [
                        {
                            "tasks": [
                                {"agent": "scout", "task": "inspect A"},
                                {"agent": "reviewer", "task": "inspect B"},
                            ]
                        },
                        {"tasks": [{"agent": "oracle", "task": "stop here"}]},
                        {"tasks": [{"agent": "oracle", "task": "must not run"}]},
                    ]
                },
            )
            assert len(started) == 3
            assert "Finding from inspect A" in started[2] and "Finding from inspect B" in started[2]
            assert "Workflow stopped" in result.text and "Stage 3" not in result.text
            assert isinstance(result.details, dict) and result.details["status"] == "error"
        finally:
            await parent.aclose()

    asyncio.run(run())


class FleetBridge(NullUiBridge):
    def __init__(self) -> None:
        self.frames: list[SidebarContent] = []
        self.removed = False

    @property
    def supports_sidebar(self) -> bool:
        return True

    def set_sidebar_section(
        self,
        extension_name: str,
        key: str,
        *,
        title: str,
        content: SidebarContent,
    ) -> None:
        if key == "fleet":
            self.frames.append(content)

    def remove_sidebar_section(self, extension_name: str, key: str) -> None:
        if key == "fleet":
            self.removed = True


def test_fleet_sidebar_updates_and_is_cleaned_up(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def run() -> None:
        parent = await _parent(tmp_path)
        bridge = FleetBridge()
        parent.extension_runtime.set_ui_bridge(bridge)

        async def child(config: CodingSessionConfig, task: str) -> tuple[str, str]:
            return "completed", "finding"

        try:
            monkeypatch.setattr(_latest_extension_module(), "_run_child", child)
            await parent.emit_pending_session_start()
            run_id = await _background(parent)
            await asyncio.wait_for(
                _tool(parent, "subagent_wait").execute("wait", {"id": run_id}), timeout=5
            )
            for state in ("queued", "running", "completed"):
                assert any(
                    f"{run_id[:8]} · oracle ({state})" in str(frame) for frame in bridge.frames
                )
            assert run_id in (parent.handle_command("/subagent-runs").message or "")
            assert "finding" in (parent.handle_command(f"/subagent-runs {run_id}").message or "")
        finally:
            await parent.aclose()
        assert bridge.removed

    asyncio.run(run())


def test_child_base_thinking_level_resolution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from types import SimpleNamespace

    from tau_coding.provider_config import OpenAICompatibleProviderConfig, ProviderSettings

    async def run() -> None:
        parent = await _parent(tmp_path)
        try:
            ext = _latest_extension_module()
            paths = TauPaths(home=tmp_path / "tau", agents_home=tmp_path / "agents-home")
            fake_settings = ProviderSettings(
                default_provider="ustc",
                providers=(
                    OpenAICompatibleProviderConfig(
                        name="ustc",
                        base_url="https://ustc.example/v1",
                        default_model="deepseek-flash",
                        models=("deepseek-flash",),
                        thinking_levels=None,
                    ),
                    OpenAICompatibleProviderConfig(
                        name="openai-codex",
                        base_url="https://codex.example/v1",
                        default_model="gpt-5.6-sol",
                        models=("gpt-5.6-sol",),
                        thinking_levels=("low", "medium", "high"),
                    ),
                ),
            )
            monkeypatch.setattr(ext, "load_provider_settings", lambda _paths: fake_settings)

            def _ctx(provider_name: str, model: str, thinking_level: str | None) -> SimpleNamespace:
                return SimpleNamespace(
                    paths=paths,
                    cwd=tmp_path / "workspace",
                    provider_name=provider_name,
                    model=model,
                    inference_provider=None,
                    inference_provider_mode="automatic",
                    thinking_level=thinking_level,
                    project_trusted=False,
                )

            # 1. Parent thinking_level=None -> child gets None
            cfg_none = ext._child_base(_ctx("ustc", "deepseek-flash", None))
            assert cfg_none.thinking_level_override is None

            # 2. Model has no thinking_levels -> even non-None parent level maps to None
            cfg_no_think = ext._child_base(_ctx("ustc", "deepseek-flash", "medium"))
            assert cfg_no_think.thinking_level_override is None

            # 3. Model supports parent thinking level -> inherited verbatim
            cfg_high = ext._child_base(_ctx("openai-codex", "gpt-5.6-sol", "high"))
            assert cfg_high.thinking_level_override == "high"

            # 4. Parent level unsupported by target model -> falls back to None
            cfg_xhigh = ext._child_base(_ctx("openai-codex", "gpt-5.6-sol", "xhigh"))
            assert cfg_xhigh.thinking_level_override is None
        finally:
            await parent.aclose()

    asyncio.run(run())


def test_async_subagent_non_thinking_model_and_error_detail(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tau_coding.provider_config import (
        OpenAICompatibleProviderConfig,
        ProviderConfigError,
        ProviderSettings,
    )

    async def run() -> None:
        cwd = tmp_path / "workspace"
        cwd.mkdir(exist_ok=True)
        paths = TauPaths(home=tmp_path / "tau", agents_home=tmp_path / "agents-home")
        fake_settings = ProviderSettings(
            default_provider="ustc",
            providers=(
                OpenAICompatibleProviderConfig(
                    name="ustc",
                    base_url="https://ustc.example/v1",
                    default_model="deepseek-flash",
                    models=("deepseek-flash",),
                    thinking_levels=None,
                ),
            ),
        )
        parent = await CodingSession.load(
            CodingSessionConfig(
                cwd=cwd,
                resource_paths=TauResourcePaths(root=paths.home, paths=paths),
                storage=InMemorySessionStorage(),
                provider=FakeProvider([]),
                provider_settings=fake_settings,
                provider_name="ustc",
                model="deepseek-flash",
                extension_paths=(EXTENSION,),
                extensions_enabled=False,
                trust_override="decline",
            )
        )
        seen_overrides: list[str | None] = []

        async def ok_child(config: CodingSessionConfig, task: str) -> tuple[str, str]:
            del task
            seen_overrides.append(config.thinking_level_override)
            return "completed", "done"

        async def fail_child(config: CodingSessionConfig, task: str) -> tuple[str, str]:
            del config, task
            raise ProviderConfigError("Missing API key for ustc")

        try:
            ext = _latest_extension_module()
            monkeypatch.setattr(ext, "load_provider_settings", lambda _paths: fake_settings)
            monkeypatch.setattr(ext, "_run_child", ok_child)
            await parent.emit_pending_session_start()

            launched = await _tool(parent).execute(
                "bg", {"agent": "scout", "task": "check repo", "async": True}
            )
            run_id = launched.details["runs"][0]["id"]  # type: ignore[index]
            waited = await asyncio.wait_for(
                _tool(parent, "subagent_wait").execute("wait", {"id": run_id}), timeout=5
            )
            assert "completed" in waited.text
            assert seen_overrides == [None]

            # ProviderConfigError preserves original exception message
            monkeypatch.setattr(ext, "_run_child", fail_child)
            err_res = await _tool(parent).execute("fg", {"agent": "scout", "task": "fail"})
            assert "Missing API key for ustc" in err_res.text
        finally:
            await parent.aclose()

    asyncio.run(run())
