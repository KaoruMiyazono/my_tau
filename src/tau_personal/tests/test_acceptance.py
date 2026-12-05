import asyncio
import json
import sqlite3

import httpx
import pytest

from tau_agent.messages import AssistantMessage
from tau_agent.provider_events import AssistantErrorEvent
from tau_agent.session import CompactionEntry, MessageEntry
from tau_ai import FakeProvider
from tau_ai.env import OpenAICompatibleConfig
from tau_ai.openai_compatible import OpenAICompatibleProvider
from tau_personal.channels.telegram.app import Application
from tau_personal.channels.telegram.client import TelegramClient, TelegramError
from tau_personal.channels.telegram.store import ChannelStore
from tau_personal.runtime.host import CodingSessionHost
from tau_personal.runtime.worker import Worker
from tau_personal.tests.test_frontend import Peer, idle, opened, update
from tau_personal.tests.test_host import done, settings


class ModelGateway:
    """Actual HTTP/SSE adapter, but no sockets, credentials, or paid service."""

    def __init__(self):
        self.calls = []

    def handle(self, request):
        body = json.loads(request.content)
        self.calls.append(body)
        assert request.url.path.endswith("/chat/completions")
        assert body.get("max_completion_tokens", body.get("max_tokens")) == 16384
        assert body["model"] == "fake"
        actions = [
            ("write", {"path": "notes.txt", "content": "alpha\n"}),
            ("read", {"path": "notes.txt"}),
            ("edit", {"path": "notes.txt", "edits": [{"oldText": "alpha", "newText": "beta"}]}),
            ("bash", {"command": "printf done > marker.txt"}),
        ]
        index = len(self.calls) - 1
        if index < len(actions):
            name, args = actions[index]
            delta = {
                "role": "assistant",
                "tool_calls": [
                    {
                        "index": 0,
                        "id": f"tool-{index}",
                        "type": "function",
                        "function": {"name": name, "arguments": json.dumps(args)},
                    }
                ],
            }
            reason = "tool_calls"
        else:
            assert index == 4, "Unexpected model/naming/replay request"
            delta, reason = {"role": "assistant", "content": "four tools completed"}, "stop"
        packets = [
            {
                "id": "synthetic",
                "model": "fake",
                "choices": [{"index": 0, "delta": delta, "finish_reason": None}],
            },
            {
                "id": "synthetic",
                "model": "fake",
                "choices": [{"index": 0, "delta": {}, "finish_reason": reason}],
                "usage": {"prompt_tokens": 100, "completion_tokens": 10, "total_tokens": 110},
            },
        ]
        text = "".join("data: " + json.dumps(p) + "\n\n" for p in packets) + "data: [DONE]\n\n"
        return httpx.Response(200, text=text, headers={"content-type": "text/event-stream"})


@pytest.mark.anyio
async def test_telegram_native_session_real_sse_four_tools_and_restore(tmp_path):
    gateway = ModelGateway()
    async with httpx.AsyncClient(transport=httpx.MockTransport(gateway.handle)) as client:
        provider = OpenAICompatibleProvider(
            OpenAICompatibleConfig(
                api_key="SYNTHETIC_KEY",
                base_url="https://model.invalid/v1",
                max_tokens=16384,
                max_retries=0,
            ),
            client=client,
        )
        app, peer = await opened(tmp_path, provider)
        config = app.settings
        try:
            await app.handle(update(1, "Perform the four synthetic operations"))
            await idle(app)
            assert len(gateway.calls) == 5
            assert (config.cwd / "notes.txt").read_text() == "beta\n"
            assert (config.cwd / "marker.txt").read_text() == "done"
            messages = app.worker.host.session.messages
            assert messages[-1].text == "four tools completed"
            assert sum(m.role == "toolResult" for m in messages) == 4
            assert len(app.worker.host.session.state.entries) > len(messages)
            assert any(m["role"] == "tool" for m in gateway.calls[-1]["messages"])
            assert (
                app.store.db.execute("SELECT status FROM requests WHERE id=1").fetchone()[0]
                == "succeeded"
            )
        finally:
            await app.aclose()
            await peer.client.aclose()
        (config.cwd / "marker.txt").write_text("modified after execution")
        other, other_peer = await opened(tmp_path, provider)
        try:
            await other.handle(update(1, "Perform the four synthetic operations"))
            assert other.worker.host is None and len(gateway.calls) == 5
            restored = await CodingSessionHost.open(config, provider)
            try:
                assert restored.session.messages[-1].text == "four tools completed"
                assert len(gateway.calls) == 5
                assert (config.cwd / "marker.txt").read_text() == "modified after execution"
            finally:
                await restored.aclose()
        finally:
            await other.aclose()
            await other_peer.client.aclose()
            await provider.aclose()


@pytest.mark.anyio
async def test_telegram_native_compaction_and_follow_up_preserve_originals(tmp_path):
    provider = FakeProvider(
        [
            [done("x" * 100000)],
            [done("recent")],
            [done("short durable summary")],
            [done("continued")],
        ]
    )
    app, peer = await opened(tmp_path, provider)
    try:
        for mid, text in [(1, "old"), (2, "recent question")]:
            await app.handle(update(mid, text))
            await idle(app)
        host = app.worker.host
        before = {
            e.id: e.model_dump_json()
            for e in host.session.state.entries
            if isinstance(e, MessageEntry)
        }
        await app.handle(update(3, "/compact"))
        await idle(app)
        assert len(provider.calls) == 3 and provider.calls[-1][3] == []
        assert any(isinstance(e, CompactionEntry) for e in host.session.state.entries)
        assert len(host.session.messages) == 3
        after = {
            e.id: e.model_dump_json()
            for e in host.session.state.entries
            if isinstance(e, MessageEntry)
        }
        assert before == after
        while await app.send_one():
            pass
        assert any("压缩完成" in text for text in peer.sent)
        assert not any("short durable summary" in text for text in peer.sent)
        await app.handle(update(4, "continue"))
        await idle(app)
        assert len(provider.calls) == 4
        assert "short durable summary" in provider.calls[-1][2][0].text
    finally:
        await app.aclose()
        await peer.client.aclose()


@pytest.mark.anyio
async def test_queue_full_rejection_is_durable_not_delayed_execution(tmp_path):
    started = asyncio.Event()

    class Gate(FakeProvider):
        async def stream_response(self, **kwargs):
            self.calls.append(
                (kwargs["model"], kwargs["system"], kwargs["messages"], kwargs["tools"])
            )
            if len(self.calls) == 1:
                started.set()
                await asyncio.Event().wait()
            yield done("queued done")

    provider = Gate([])
    app, peer = await opened(tmp_path, provider)
    try:
        await app.handle(update(1, "active"))
        await asyncio.wait_for(started.wait(), 2)
        for mid in range(2, 11):
            await app.handle(update(mid, f"pending-{mid}"))
        assert app.worker.queue.qsize() == 8
        assert (
            app.store.db.execute("SELECT status FROM requests WHERE id=10").fetchone()[0]
            == "rejected"
        )
        await app.handle(update(20, "/cancel"))
        await idle(app)
        assert len(provider.calls) == 9
        await app.handle(update(10, "pending-10"))
        await idle(app)
        assert len(provider.calls) == 9
    finally:
        await app.aclose()
        await peer.client.aclose()


@pytest.mark.anyio
async def test_timeout_drains_native_operation_and_allows_next_request(tmp_path):
    started, closed = asyncio.Event(), asyncio.Event()

    class Gate(FakeProvider):
        async def stream_response(self, **kwargs):
            self.calls.append(
                (kwargs["model"], kwargs["system"], kwargs["messages"], kwargs["tools"])
            )
            if len(self.calls) == 1:
                started.set()
                try:
                    await asyncio.Event().wait()
                finally:
                    closed.set()
            yield done("after timeout")

    provider = Gate([])
    app, peer = await opened(tmp_path, provider)
    # Exclude native startup disk work from the deliberately tiny timeout.
    app.worker.host = await CodingSessionHost.open(app.settings, provider)
    app.worker.timeout = 0.05
    try:
        await app.handle(update(1, "will time out"))
        await asyncio.wait_for(started.wait(), 2)
        await idle(app)
        assert closed.is_set() and not app.worker.host.session.is_running
        assert (
            app.store.db.execute("SELECT status FROM requests WHERE id=1").fetchone()[0]
            == "timeout"
        )
        await app.handle(update(2, "next"))
        await idle(app)
        assert len(provider.calls) == 2 and not app.worker.failed
    finally:
        await app.aclose()
        await peer.client.aclose()


@pytest.mark.anyio
async def test_native_failure_stops_owner_without_replaying_pending(tmp_path):
    provider = FakeProvider([])
    app, peer = await opened(tmp_path, provider)
    calls = []

    async def broken():
        calls.append(1)
        raise OSError("SECRET_PATH_AND_FAILURE_BODY")

    app.worker.factory = broken
    try:
        await app.handle(update(1, "first"))
        await app.handle(update(2, "pending"))
        with pytest.raises(RuntimeError) as caught:
            await app.worker.runner
        assert "SECRET" not in str(caught.value) and calls == [1]
        assert app.worker.failed
        assert dict(app.store.db.execute("SELECT id,status FROM requests")) == {
            1: "failed",
            2: "not_run",
        }
    finally:
        await app.aclose()
        await peer.client.aclose()


@pytest.mark.anyio
async def test_completed_native_request_with_failed_channel_commit_is_not_reexecuted(
    tmp_path, monkeypatch
):
    provider = FakeProvider([[done("completed before channel failure")]])
    app, peer = await opened(tmp_path, provider)
    original = app.store.finish

    def broken(mid, status, reply):
        if mid == 1:
            raise sqlite3.OperationalError("SECRET_STORAGE_DETAIL")
        return original(mid, status, reply)

    monkeypatch.setattr(app.store, "finish", broken)
    try:
        await app.handle(update(1, "synthetic effect"))
        with pytest.raises(RuntimeError):
            await app.worker.runner
        assert app.worker.failed and len(provider.calls) == 1
    finally:
        await app.aclose()
        await peer.client.aclose()
    other, other_peer = await opened(tmp_path, provider)
    try:
        assert (
            other.store.db.execute("SELECT status FROM requests WHERE id=1").fetchone()[0]
            == "interrupted"
        )
        await other.handle(update(1, "synthetic effect"))
        assert len(provider.calls) == 1 and other.worker.host is None
    finally:
        await other.aclose()
        await other_peer.client.aclose()


@pytest.mark.anyio
async def test_model_error_is_safe_and_next_native_prompt_can_recover(tmp_path):
    provider = FakeProvider(
        [
            [
                AssistantErrorEvent(
                    reason="error",
                    error=AssistantMessage(
                        stop_reason="error", error_message="SECRET_UPSTREAM_ERROR"
                    ),
                )
            ],
            [done("recovered")],
        ]
    )
    app, peer = await opened(tmp_path, provider)
    try:
        await app.handle(update(1, "first"))
        await idle(app)
        await app.handle(update(2, "second"))
        await idle(app)
        assert len(provider.calls) == 2 and not app.worker.failed
        while await app.send_one():
            pass
        assert "SECRET_UPSTREAM_ERROR" not in "".join(peer.sent)
        assert any("recovered" in text for text in peer.sent)
    finally:
        await app.aclose()
        await peer.client.aclose()


@pytest.mark.anyio
@pytest.mark.parametrize("case", ["webhook", "legacy"])
async def test_startup_refuses_webhook_or_legacy_state_before_host(tmp_path, case):
    peer = Peer()
    original = peer.handle

    def handler(request):
        if case == "webhook" and request.url.path.endswith("getWebhookInfo"):
            return httpx.Response(
                200, json={"ok": True, "result": {"url": "https://synthetic.invalid/webhook"}}
            )
        return original(request)

    await peer.client.aclose()
    peer.client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    peer.api = TelegramClient("123:SYNTHETIC_TOKEN", client=peer.client)
    config = settings(tmp_path)
    if case == "legacy":
        config.data_dir.mkdir()
        (config.data_dir / "routes.jsonl").write_text("synthetic legacy marker")
    provider = FakeProvider([])
    app = Application(config, provider, peer.api, user_id=7, chat_id=7, clock=lambda: 1000)
    try:
        with pytest.raises(RuntimeError):
            await app.start()
        assert app.worker is None and not provider.calls
        assert not (config.data_dir / "telegram.sqlite3").exists()
    finally:
        await app.aclose()
        await peer.client.aclose()


@pytest.mark.anyio
async def test_frontend_and_worker_cannot_create_two_owners(tmp_path):
    app, peer = await opened(tmp_path, FakeProvider([]))
    try:
        with pytest.raises(RuntimeError, match="once"):
            await app.start()
        with pytest.raises(RuntimeError, match="once"):
            app.worker.start()
    finally:
        await app.aclose()
        await peer.client.aclose()


@pytest.mark.parametrize(
    "options", [{"capacity": 0}, {"capacity": False}, {"timeout": float("nan")}, {"timeout": 0}]
)
def test_worker_rejects_unbounded_queue_or_invalid_deadline(tmp_path, options):
    state = ChannelStore(tmp_path / "validation.sqlite3", binding=(123, 7, 7, "work"))
    try:
        with pytest.raises(ValueError):
            Worker(state, lambda: None, **options)
    finally:
        state.aclose()


@pytest.mark.anyio
async def test_repeated_close_cancellation_waits_for_native_cleanup(tmp_path):
    started, cleaning, release = asyncio.Event(), asyncio.Event(), asyncio.Event()

    class Gate(FakeProvider):
        async def stream_response(self, **kwargs):
            started.set()
            try:
                await asyncio.Event().wait()
                yield done()
            finally:
                cleaning.set()
                await release.wait()

    app, peer = await opened(tmp_path, Gate([]))
    await app.handle(update(1, "blocking"))
    await asyncio.wait_for(started.wait(), 2)
    closing = asyncio.create_task(app.aclose())
    try:
        await asyncio.wait_for(cleaning.wait(), 2)
        closing.cancel()
        await asyncio.sleep(0)
        closing.cancel()
        await asyncio.sleep(0)
        assert not closing.done()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(closing, 2)
        assert app._close_task.done() and app.worker.runner.done()
        assert not app.worker.host.session.is_running
        with pytest.raises(sqlite3.ProgrammingError):
            app.store.counts()
    finally:
        release.set()
        await app.aclose()
        await peer.client.aclose()


@pytest.mark.anyio
async def test_polling_conflict_stops_supervised_tasks_without_host(tmp_path):
    peer = Peer()
    original = peer.handle

    def handler(request):
        if request.url.path.endswith("getUpdates"):
            return httpx.Response(
                409, json={"ok": False, "error_code": 409, "description": "SECRET"}
            )
        return original(request)

    await peer.client.aclose()
    peer.client = httpx.AsyncClient(transport=httpx.MockTransport(handler))

    peer.api = TelegramClient("123:SYNTHETIC_TOKEN", client=peer.client)
    app = Application(
        settings(tmp_path), FakeProvider([]), peer.api, user_id=7, chat_id=7, clock=lambda: 1000
    )
    try:
        with pytest.raises(TelegramError) as caught:
            await asyncio.wait_for(app.run(), 3)
        assert caught.value.code == 409 and "SECRET" not in str(caught.value)
        assert app.worker.host is None and app.worker.runner.done() and app.sender.done()
        with pytest.raises(sqlite3.ProgrammingError):
            app.store.counts()
    finally:
        await app.aclose()
        await peer.client.aclose()
