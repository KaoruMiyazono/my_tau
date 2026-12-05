import asyncio
import sqlite3

import pytest

from tau_agent.events import ToolExecutionStartEvent
from tau_agent.messages import AssistantMessage, ThinkingContent, ToolCall
from tau_agent.provider_events import AssistantDoneEvent
from tau_ai import FakeProvider
from tau_personal.channels.telegram.store import ChannelStore
from tau_personal.runtime.diagnostics import SafeFailure, Stage
from tau_personal.runtime.host import CodingSessionHost
from tau_personal.runtime.progress import (
    MAX_PROGRESS_NOTICES,
    Progress,
    ProgressKind,
    ToolLabel,
    native_progress,
)
from tau_personal.runtime.worker import Job
from tau_personal.tests.test_frontend import idle, opened, update
from tau_personal.tests.test_host import done, settings


@pytest.mark.anyio
@pytest.mark.parametrize("tool_error", [False, True])
async def test_running_native_tools_report_only_fixed_labels_and_can_recover(tmp_path, tool_error):
    started, release = asyncio.Event(), asyncio.Event()

    class Gate(FakeProvider):
        async def stream_response(self, **kwargs):
            self.calls.append(
                (kwargs["model"], kwargs["system"], kwargs["messages"], kwargs["tools"])
            )
            if len(self.calls) == 1:
                tool = ToolCall(
                    id="SECRET_VENDOR_ID",
                    name="read" if tool_error else "write",
                    arguments={
                        "path": "SECRET_PATH.txt",
                        **({} if tool_error else {"content": "SECRET_TOOL_CONTENT"}),
                    },
                )
                yield AssistantDoneEvent(
                    reason="toolUse",
                    message=AssistantMessage(
                        content=[ThinkingContent(thinking="SECRET_THINKING"), tool],
                        stop_reason="toolUse",
                    ),
                )
            else:
                started.set()
                await release.wait()
                yield done("public final answer")

    provider = Gate([])
    app, peer = await opened(tmp_path, provider)
    app.sender.cancel()
    await asyncio.gather(app.sender, return_exceptions=True)
    try:
        await app.handle(update(1, "SECRET_USER_PROMPT"))
        await asyncio.wait_for(started.wait(), 2)
        while await app.send_one():
            pass
        text = "".join(peer.sent)
        assert "已开始" in text and "模型阶段" in text and "正在执行工具" in text
        assert "SECRET" not in text and "SECRET" not in app.status_text()
        if tool_error:
            assert "工具报告错误" in text
        release.set()
        await idle(app)
        while await app.send_one():
            pass
        assert any("请求 #1 处理完成" in s and "public final answer" in s for s in peer.sent)
        assert app.worker.last_diagnostic is None and len(provider.calls) == 2
    finally:
        release.set()
        await app.aclose()
        await peer.client.aclose()


@pytest.mark.parametrize("name", ["read", "bash", "SECRET_TOOL_NAME /private/path"])
def test_tool_progress_never_echoes_unknown_names_or_arguments(name):
    event = ToolExecutionStartEvent(
        tool_call_id="SECRET_ID", tool_name=name, args={"private": "SECRET_ARGS"}
    )
    progress = native_progress(event)
    assert "SECRET" not in progress.status_text() and "/private" not in progress.status_text()
    assert progress.tool == (
        ToolLabel.READ if name == "read" else ToolLabel.BASH if name == "bash" else ToolLabel.OTHER
    )


@pytest.mark.anyio
async def test_progress_deduplicates_and_is_hard_bounded(tmp_path):
    app, peer = await opened(tmp_path, FakeProvider([]))
    try:
        app.store.claim(1, "prompt", "synthetic")
        app.store.started(1)
        job = Job(1, "prompt", "synthetic")
        events = [
            Progress(k)
            for k in (
                ProgressKind.STARTED,
                ProgressKind.MODEL,
                ProgressKind.COMPACTION,
                ProgressKind.RETRY,
            )
        ]
        events += [
            Progress(k, t) for k in (ProgressKind.TOOL, ProgressKind.TOOL_ERROR) for t in ToolLabel
        ]
        for event in events * 5:
            app.worker._report(job, event)
        rows = app.store.db.execute(
            "SELECT COUNT(*) FROM outbox WHERE group_key GLOB '*:progress:*'"
        ).fetchone()[0]
        assert rows == MAX_PROGRESS_NOTICES == 8
        app.store.finish(1, "succeeded", "final")
        assert (
            app.store.db.execute("SELECT COUNT(*) FROM outbox WHERE status='obsolete'").fetchone()[
                0
            ]
            == 8
        )
        assert app.store.counts() == (1, 0)
    finally:
        await app.aclose()
        await peer.client.aclose()


def test_restart_drops_stale_pending_progress_but_keeps_sending_uncertainty(tmp_path):
    path = tmp_path / "channel.sqlite3"
    state = ChannelStore(path, binding=(123, 7, 7, "work"))
    state.claim(1, "prompt", "synthetic")
    state.started(1)
    state.queue("1:progress:0", "active stage")
    first = state.take(0)
    assert first is not None
    state.queue("1:progress:1", "later stage")
    state.aclose()
    other = ChannelStore(path, binding=(123, 7, 7, "work"))
    try:
        other.recover()
        statuses = dict(other.db.execute("SELECT group_key,status FROM outbox"))
        assert statuses["1:progress:0"] == "uncertain" and statuses["1:progress:1"] == "obsolete"
        delivery = other.take(100)
        assert delivery.group == "1:final"
        other.sent(delivery)
        assert other.take(100) is None
    finally:
        other.aclose()


@pytest.mark.anyio
async def test_progress_storage_failure_closes_iterator_before_tools_continue(
    tmp_path, monkeypatch
):
    provider = FakeProvider(
        [
            [
                done(
                    calls=[
                        ToolCall(
                            id="w",
                            name="write",
                            arguments={"path": "must-not-execute.txt", "content": "bad"},
                        )
                    ],
                    reason="toolUse",
                )
            ]
        ]
    )
    app, peer = await opened(tmp_path, provider)
    original = app.store.queue

    def broken(key, text):
        if key == "1:progress:2":
            raise sqlite3.OperationalError("SECRET_PROGRESS_STORAGE")
        return original(key, text)

    monkeypatch.setattr(app.store, "queue", broken)
    try:
        await app.handle(update(1, "synthetic"))
        with pytest.raises(SafeFailure) as caught:
            await app.worker.runner
        assert caught.value.diagnostic.stage == Stage.STATE
        assert app.worker.failed and not app.worker.host.session.is_running
        assert not (app.settings.cwd / "must-not-execute.txt").exists()
        assert len(provider.calls) == 1
    finally:
        await app.aclose()
        await peer.client.aclose()
    restored = await CodingSessionHost.open(app.settings, provider)
    try:
        assert not (app.settings.cwd / "must-not-execute.txt").exists() and len(provider.calls) == 1
    finally:
        await restored.aclose()


@pytest.mark.anyio
async def test_unknown_progress_delivery_does_not_rerun_generation(tmp_path):
    started, release = asyncio.Event(), asyncio.Event()

    class Gate(FakeProvider):
        async def stream_response(self, **kwargs):
            self.calls.append(
                (kwargs["model"], kwargs["system"], kwargs["messages"], kwargs["tools"])
            )
            started.set()
            await release.wait()
            yield done("final after network failure")

    provider = Gate([])
    app, peer = await opened(tmp_path, provider)
    app.sender.cancel()
    await asyncio.gather(app.sender, return_exceptions=True)
    try:
        await app.handle(update(1, "synthetic"))
        await asyncio.wait_for(started.wait(), 2)
        peer.fail_send = True
        while await app.send_one():
            pass
        sent = len(peer.sent)
        assert not await app.send_one() and len(peer.sent) == sent
        peer.fail_send = False
        release.set()
        await idle(app)
        while await app.send_one():
            pass
        await app.handle(update(1, "synthetic"))
        await idle(app)
        assert len(provider.calls) == 1
    finally:
        release.set()
        await app.aclose()
        await peer.client.aclose()


@pytest.mark.anyio
async def test_handled_input_hook_does_not_falsely_report_model_request(tmp_path):
    extension = tmp_path / "handled.py"
    extension.write_text(
        "from tau_coding.extensions.api import InputHookResult\n"
        "def setup(tau):\n"
        "    tau.on('input', lambda event, context: InputHookResult(action='handled'))\n"
    )
    config = settings(tmp_path, extensions_enabled=True, extension_paths=(extension,))
    provider = FakeProvider([])
    host = await CodingSessionHost.open(config, provider)
    progress = []
    try:
        await host.execute("prompt", "synthetic", on_progress=progress.append)
        assert not provider.calls and all(p.kind != ProgressKind.MODEL for p in progress)
    finally:
        await host.aclose()


@pytest.mark.anyio
async def test_native_compaction_has_content_free_inflight_feedback(tmp_path):
    started, release = asyncio.Event(), asyncio.Event()

    class Gate(FakeProvider):
        async def stream_response(self, **kwargs):
            self.calls.append(
                (kwargs["model"], kwargs["system"], kwargs["messages"], kwargs["tools"])
            )
            if len(self.calls) == 3:
                started.set()
                await release.wait()
                yield done("SECRET_SUMMARY_TEXT")
            else:
                yield done("x" * 100000 if len(self.calls) == 1 else "recent")

    provider = Gate([])
    app, peer = await opened(tmp_path, provider)
    try:
        for mid in (1, 2):
            await app.handle(update(mid, "synthetic"))
            await idle(app)
        await app.handle(update(3, "/compact"))
        await asyncio.wait_for(started.wait(), 2)
        assert "原生压缩" in app.status_text() and "可能产生额外模型用量" in app.status_text()
        release.set()
        await idle(app)
        while await app.send_one():
            pass
        assert not any("SECRET_SUMMARY_TEXT" in s for s in peer.sent)
    finally:
        release.set()
        await app.aclose()
        await peer.client.aclose()


def test_progress_rejects_arbitrary_text_labels():
    with pytest.raises(ValueError):
        Progress("SECRET_ARBITRARY_LABEL")
    with pytest.raises(ValueError):
        Progress(ProgressKind.TOOL, "SECRET_PATH")
