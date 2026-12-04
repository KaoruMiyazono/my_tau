import asyncio
from pathlib import Path

import pytest

from tau_agent.messages import AssistantMessage, ToolCall
from tau_agent.provider_events import AssistantDoneEvent
from tau_agent.session import CompactionEntry, MessageEntry
from tau_ai import FakeProvider
from tau_personal import CodingSessionHost, HostSettings


def done(text="synthetic reply", *, calls=(), reason="stop"):
    message = AssistantMessage(content=list(calls) if calls else text, stop_reason=reason)
    return AssistantDoneEvent(reason=reason, message=message)


def settings(tmp_path, **kwargs):
    cwd = tmp_path / "work"
    cwd.mkdir(exist_ok=True)
    return HostSettings(cwd, tmp_path / "state", "fake", 1000000, **kwargs)


@pytest.mark.anyio
async def test_native_tools_restore_and_no_implicit_naming(tmp_path):
    config = settings(tmp_path)
    provider = FakeProvider(
        [
            [
                done(
                    calls=[
                        ToolCall(
                            id="w", name="write", arguments={"path": "file.txt", "content": "safe"}
                        )
                    ],
                    reason="toolUse",
                )
            ],
            [done("written")],
        ]
    )
    host = await CodingSessionHost.open(config, provider)
    assert host.session.context_window_tokens == 1000000
    assert host.session.auto_compaction_enabled is False
    assert {"read", "write", "edit", "bash"} <= {tool.name for tool in host.session.tools}
    assert (await host.execute("prompt", "Write a synthetic file")).text == "written"
    assert len(provider.calls) == 2
    assert (config.cwd / "file.txt").read_text() == "safe"
    sid = host.session.session_id
    entries = host.session.state.entries
    assert any(isinstance(e, MessageEntry) for e in entries)
    await host.aclose()
    (config.cwd / "file.txt").write_text("changed after execution")
    restored = await CodingSessionHost.open(config, provider)
    try:
        assert restored.session.session_id == sid
        assert restored.session.messages[-1].text == "written"
        assert len(provider.calls) == 2
        assert (config.cwd / "file.txt").read_text() == "changed after execution"
        assert "CodingSession" in restored.status_text()
        assert "1000000" in restored.status_text()
    finally:
        await restored.aclose()


@pytest.mark.anyio
async def test_new_uses_native_preparation_but_not_credential_reload(tmp_path):
    provider = FakeProvider([[done("old")], [done("new")]])
    host = await CodingSessionHost.open(settings(tmp_path), provider)
    try:
        await host.execute("prompt", "one")
        previous = host.session.session_id
        old_path = host.manager.get_session(previous).path
        old_bytes = old_path.read_bytes()
        await host.execute("new")
        assert host.session.session_id != previous and not host.session.messages
        assert old_path.read_bytes() == old_bytes
        await host.execute("prompt", "two")
        assert len(provider.calls) == 2
        assert len(host.manager.list_sessions(host.settings.cwd)) == 2
    finally:
        await host.aclose()


@pytest.mark.anyio
async def test_native_compaction_keeps_originals(tmp_path):
    provider = FakeProvider([[done("x" * 100000)], [done("recent")], [done("short summary")]])
    host = await CodingSessionHost.open(settings(tmp_path), provider)
    try:
        await host.execute("prompt", "old question")
        await host.execute("prompt", "recent question")
        originals = tuple(e.id for e in host.session.state.entries if isinstance(e, MessageEntry))
        result = await host.execute("compact")
        assert result.ok and "short summary" not in result.text
        assert any(isinstance(e, CompactionEntry) for e in host.session.state.entries)
        assert (
            tuple(e.id for e in host.session.state.entries if isinstance(e, MessageEntry))
            == originals
        )
        assert len(provider.calls) == 3 and provider.calls[-1][3] == []
    finally:
        await host.aclose()


@pytest.mark.anyio
async def test_too_little_history_does_not_call_summary(tmp_path):
    provider = FakeProvider([])
    host = await CodingSessionHost.open(settings(tmp_path), provider)
    try:
        result = await host.execute("compact")
        assert not result.ok and not provider.calls
    finally:
        await host.aclose()


@pytest.mark.anyio
async def test_explicit_extension_and_declined_project_resources(tmp_path):
    config = settings(tmp_path)
    marker = tmp_path / "event.txt"
    extension = tmp_path / "extension.py"
    extension.write_text(
        "from pathlib import Path\ndef setup(tau):\n"
        f'    tau.on("turn_end", lambda event, context: Path({str(marker)!r}).write_text("hook"))\n'
    )
    (config.cwd / "AGENTS.md").write_text("SECRET_PROJECT_RESOURCE")
    config = settings(tmp_path, extensions_enabled=True, extension_paths=(extension,))
    host = await CodingSessionHost.open(config, FakeProvider([[done()]]))
    try:
        assert "SECRET_PROJECT_RESOURCE" not in host.session.system_prompt
        await host.execute("prompt", "synthetic input")
        assert marker.read_text() == "hook"
        assert not host.session.extension_runtime.ui.has_ui
    finally:
        await host.aclose()


@pytest.mark.anyio
async def test_model_error_is_not_forwarded(tmp_path):
    provider = FakeProvider([[done("SECRET_ERROR_BODY", reason="length")]])
    host = await CodingSessionHost.open(settings(tmp_path), provider)
    try:
        result = await host.execute("prompt", "synthetic")
        assert not result.ok and "SECRET" not in result.text
    finally:
        await host.aclose()


@pytest.mark.anyio
async def test_owner_exclusion_and_forced_cancellation_cleanup(tmp_path):
    started = asyncio.Event()
    closed = asyncio.Event()

    class Waiting(FakeProvider):
        async def stream_response(self, **kwargs):
            started.set()
            try:
                await asyncio.Event().wait()
                yield done()
            finally:
                closed.set()

    host = await CodingSessionHost.open(settings(tmp_path), Waiting([]))
    task = asyncio.create_task(host.execute("prompt", "synthetic blocking request"))
    await asyncio.wait_for(started.wait(), 2)
    try:
        with pytest.raises(RuntimeError, match="busy"):
            await host.execute("new")
        host.cancel()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert closed.is_set() and not host.session.is_running
    finally:
        await host.aclose()


@pytest.mark.anyio
async def test_missing_native_transcript_is_not_silently_recreated(tmp_path):
    config = settings(tmp_path)
    provider = FakeProvider([])
    host = await CodingSessionHost.open(config, provider)
    record = host.manager.get_session(host.session.session_id)
    await host.aclose()
    record.path.unlink()
    with pytest.raises(RuntimeError, match="missing"):
        await CodingSessionHost.open(config, provider)
    assert not record.path.exists() and not provider.calls


@pytest.mark.parametrize(
    "changes",
    [
        {"max_output_tokens": 1000000},
        {"extension_paths": (Path("x"),)},
        {"project_extensions_enabled": True},
    ],
)
def test_settings_reject_unsafe_options(tmp_path, changes):
    with pytest.raises(ValueError):
        settings(tmp_path, **changes)
