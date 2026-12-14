import asyncio
import threading
from collections.abc import Callable

import pytest

from tau_ai import FakeProvider
from tau_personal.channels.telegram.app import Application
from tau_personal.runtime.diagnostics import SafeFailure
from tau_personal.runtime.direct_queries import QueryOperation
from tau_personal.runtime.host import RunResult
from tau_personal.runtime.memory_runtime import in_thread
from tau_personal.tests.test_direct_commands import close, final, idle, opened
from tau_personal.tests.test_frontend import Peer, update
from tau_personal.tests.test_host import done, settings


async def until(condition: Callable[[], bool]) -> None:
    async with asyncio.timeout(3):
        while not condition():
            await asyncio.sleep(0.01)


def inject_local_query(monkeypatch: pytest.MonkeyPatch, operation: Callable[[None], str]) -> None:
    async def query(self: Application, kind: QueryOperation, text: str) -> RunResult:
        assert kind == "waiting"
        return RunResult(True, await in_thread(lambda: operation(None)))

    monkeypatch.setattr(Application, "_query", query)


@pytest.mark.anyio
async def test_direct_query_does_not_wait_for_model_or_enter_existing_native_history(tmp_path):
    class Blocking(FakeProvider):
        def __init__(self):
            super().__init__([[done("must not finish")]])
            self.begun = asyncio.Event()

        def stream_response(self, **kwargs):
            source = super().stream_response(**kwargs)

            async def stream():
                self.begun.set()
                await asyncio.Event().wait()
                async for item in source:
                    yield item

            return stream()

    peer = Peer()
    provider = Blocking()
    app = Application(
        settings(tmp_path),
        provider,
        peer.api,
        user_id=7,
        chat_id=7,
        clock=lambda: 1000,
    )
    await app.start()
    try:
        await app.handle(update(1, "合成模型等待请求"))
        await asyncio.wait_for(provider.begun.wait(), 3)
        host = app.worker.host
        before = tuple(host.session.messages)
        route = app.store.current_session
        await app.handle(update(2, "/waiting"))
        await idle(app)
        assert "未调用模型" in final(app, 2)
        assert app.worker.active is not None and not app.worker.active.done()
        assert len(provider.calls) == 1 and tuple(host.session.messages) == before
        assert app.store.current_session == route and app.query_worker.host is None
        await app.handle(update(3, "/cancel"))
        await asyncio.wait_for(app.worker.queue.join(), 3)
        assert len(provider.calls) == 1
    finally:
        await close(app, peer)


@pytest.mark.anyio
async def test_queue_bound_and_close_drain_one_thread_before_store_shutdown(tmp_path, monkeypatch):
    begun = threading.Event()
    release = threading.Event()
    reads = []

    def blocked(root):
        reads.append("read")
        begun.set()
        release.wait(5)
        return "synthetic status"

    inject_local_query(monkeypatch, blocked)
    app, peer, provider = await opened(tmp_path)
    closing = None
    try:
        await app.handle(update(1, "/waiting"))
        await until(begun.is_set)
        for mid in range(2, 11):
            await app.handle(update(mid, "/waiting"))
        assert app.query_worker.queue.qsize() == 8 and "队列已满" in final(app, 10)
        closing = asyncio.create_task(app.aclose())
        await asyncio.sleep(0.03)
        assert not closing.done() and reads == ["read"]
        closing.cancel()
        await asyncio.sleep(0.01)
        assert not closing.done()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await closing
        assert reads == ["read"] and not provider.calls and app.query_worker.closing
    finally:
        release.set()
        if closing is not None:
            await asyncio.gather(closing, return_exceptions=True)
        await close(app, peer)


@pytest.mark.anyio
async def test_query_timeout_does_not_admit_second_read_until_first_thread_drained(
    tmp_path, monkeypatch
):
    begun = threading.Event()
    release = threading.Event()
    reads = []

    def blocked(root):
        reads.append("read")
        begun.set()
        release.wait(5)
        return "synthetic status"

    inject_local_query(monkeypatch, blocked)
    app, peer, provider = await opened(tmp_path)
    app.query_worker.timeout = 0.03
    try:
        await app.handle(update(1, "/waiting"))
        await until(begun.is_set)
        await app.handle(update(2, "/waiting"))
        await asyncio.sleep(0.08)
        assert reads == ["read"] and app.query_worker.queue.qsize() == 1
        release.set()
        await idle(app)
        assert "本地操作超时" in final(app, 1) and "未调用模型" in final(app, 1)
        assert "费用" not in final(app, 1) and "synthetic status" in final(app, 2)
        assert reads == ["read", "read"] and not provider.calls
    finally:
        release.set()
        await close(app, peer)


@pytest.mark.anyio
async def test_restart_recovers_unfinished_query_without_rereading_source(tmp_path, monkeypatch):
    inject_local_query(monkeypatch, lambda _: pytest.fail("Restart replayed query"))
    app, peer, _ = await opened(tmp_path)
    app.store.claim(9, "waiting", "")
    app.store.started(9)
    await close(app, peer)
    restored, peer, provider = await opened(tmp_path)
    try:
        await restored.handle(update(9, "/waiting"))
        await idle(restored)
        text = final(restored, 9)
        assert "未自动重新读取" in text and "未调用模型" in text
        assert not provider.calls and restored.worker.host is None
    finally:
        await close(restored, peer)


@pytest.mark.anyio
async def test_workers_reject_cross_mode_operations_without_loading_agent(tmp_path, monkeypatch):
    inject_local_query(monkeypatch, lambda _: pytest.fail("Wrong queue read"))
    app, peer, provider = await opened(tmp_path)
    try:
        app.query_worker.submit(1, "prompt", "must not create second Agent")
        app.worker.submit(2, "waiting", "")
        await idle(app)
        assert "不属于当前执行队列" in final(app, 1) and "不属于当前执行队列" in final(app, 2)
        assert not provider.calls and app.worker.host is None and app.query_worker.host is None
    finally:
        await close(app, peer)


@pytest.mark.anyio
async def test_query_owner_failure_is_supervised_and_stops_frontend(tmp_path, monkeypatch):
    async def fail(self, kind, text):
        raise RuntimeError("SYNTHETIC_SECRET")

    monkeypatch.setattr(Application, "_query", fail)

    async def forbidden():
        pytest.fail("Query fault opened Agent")

    peer = Peer()
    provider = FakeProvider([])
    app = Application(
        settings(tmp_path),
        provider,
        peer.api,
        user_id=7,
        chat_id=7,
        clock=lambda: 1000,
        factory=forbidden,
    )
    task = asyncio.create_task(app.run())
    try:
        await until(lambda: app.query_worker is not None and app.query_worker.runner is not None)
        await app.handle(update(1, "/waiting"))
        with pytest.raises(SafeFailure) as caught:
            await asyncio.wait_for(task, 3)
        assert (
            "SYNTHETIC" not in str(caught.value) and app.worker.closing and app.query_worker.closing
        )
        assert not provider.calls
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await close(app, peer)


@pytest.mark.anyio
async def test_worker_constructor_requires_exactly_one_execution_mode(tmp_path):
    from tau_personal.runtime.worker import Worker

    app, peer, _ = await opened(tmp_path)
    try:
        with pytest.raises(ValueError):
            Worker(app.store, app.factory, query=app._query)
        with pytest.raises(ValueError):
            Worker(app.store, None)
    finally:
        await close(app, peer)


@pytest.mark.anyio
async def test_cancel_command_does_not_cancel_independent_query(tmp_path, monkeypatch):
    begun = threading.Event()
    release = threading.Event()

    def blocked(root):
        begun.set()
        release.wait(5)
        return "synthetic status"

    inject_local_query(monkeypatch, blocked)
    app, peer, provider = await opened(tmp_path)
    try:
        await app.handle(update(1, "/waiting"))
        await until(begun.is_set)
        await app.handle(update(2, "/cancel"))
        assert "Agent 操作" in final(app, 2)
        assert app.query_worker.active is not None and not app.query_worker.active.cancelled()
        release.set()
        await idle(app)
        assert "synthetic status" in final(app, 1) and not provider.calls
    finally:
        release.set()
        await close(app, peer)


@pytest.mark.anyio
async def test_second_worker_start_failure_drains_first_owner(tmp_path, monkeypatch):
    from tau_personal.runtime.worker import Worker

    original = Worker.start

    def failure(worker):
        if worker.query is not None:
            raise RuntimeError("SYNTHETIC_SECRET")
        original(worker)

    monkeypatch.setattr(Worker, "start", failure)
    peer = Peer()
    app = Application(
        settings(tmp_path), FakeProvider([]), peer.api, user_id=7, chat_id=7, clock=lambda: 1000
    )
    try:
        with pytest.raises(SafeFailure) as caught:
            await app.start()
        assert "SYNTHETIC" not in str(caught.value)
        assert app.worker.runner.done() and app.worker.closing and app.store is None
    finally:
        await app.aclose()
        await peer.client.aclose()
