"""M2 boundary regressions: cross-process rules, cancellation, real tool-result hook."""

import asyncio
import os
import threading
from pathlib import Path

import pytest

from tau_agent.messages import ToolCall, ToolResultMessage
from tau_ai import FakeProvider
from tau_personal.channels.telegram.app import Application
from tau_personal.memory import MemoryFailure, MemoryService, Mutation
from tau_personal.runtime import memory_runtime
from tau_personal.runtime.host import CodingSessionHost
from tau_personal.runtime.memory_runtime import MemoryRuntime
from tau_personal.tests.test_direct_commands import close, final, idle
from tau_personal.tests.test_frontend import Peer, update
from tau_personal.tests.test_host import done
from tau_personal.tests.test_memory_adapters import memory_settings, opened
from tau_personal.tests.test_memory_concurrency import config_for, run_workers


def test_rule_proposal_confirmation_idempotent_across_processes(tmp_path):
    config = config_for(tmp_path)
    assert sorted(run_workers(config, "rule")) == ["committed", "replayed"]
    assert sorted(run_workers(config, "confirm")) == ["committed", "replayed"]
    with MemoryService(config) as service:
        assert service.stats().rules == 1
        assert service.stats().pending_rules == 0
        assert service.stats().mutations == 2
        assert service.rules_text().count("shared confirmed rule") == 1


@pytest.mark.anyio
async def test_cancelled_initial_open_closes_created_service(tmp_path, monkeypatch):
    cfg = memory_settings(tmp_path)
    runtime = MemoryRuntime(cfg.memory)
    started, release = threading.Event(), threading.Event()
    instances = []

    def create(config):
        service = MemoryService(config)
        instances.append(service)
        started.set()
        assert release.wait(5)
        return service

    monkeypatch.setattr(memory_runtime, "MemoryService", create)
    task = asyncio.create_task(runtime.start())
    assert await asyncio.to_thread(started.wait, 3)
    task.cancel()
    await asyncio.sleep(0)
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert runtime.service is None
    with pytest.raises(MemoryFailure):
        instances[0].stats()
    await runtime.aclose()


@pytest.mark.anyio
async def test_close_repeated_cancel_waits_inflight_thread(tmp_path):
    runtime = MemoryRuntime(memory_settings(tmp_path).memory)
    await runtime.start()
    started, release = threading.Event(), threading.Event()

    def blocked(service):
        started.set()
        assert release.wait(5)
        return service.stats()

    operation = asyncio.create_task(runtime.call(blocked))
    assert await asyncio.to_thread(started.wait, 3)
    closing = asyncio.create_task(runtime.aclose())
    await asyncio.sleep(0)
    closing.cancel()
    await asyncio.sleep(0)
    closing.cancel()
    await asyncio.sleep(0)
    assert not closing.done()
    release.set()
    await operation
    with pytest.raises(asyncio.CancelledError):
        await closing
    assert runtime.closed and runtime.service is None
    await runtime.aclose()


def test_rule_mirror_failure_persists_dirty_even_without_fact_revision(tmp_path, monkeypatch):
    config = config_for(tmp_path)
    with MemoryService(config) as service:
        rules = config.directory / "learned_rules.md"
        rules.unlink()
        original = os.replace

        def denied(source, destination):
            if Path(destination).name == "learned_rules.md":
                raise PermissionError("PRIVATE synthetic path")
            return original(source, destination)

        monkeypatch.setattr(os, "replace", denied)
        with pytest.raises(MemoryFailure):
            service.refresh_mirror()
        assert service.stats().mirror_pending
        monkeypatch.setattr(os, "replace", original)
        service.refresh_mirror()
        assert not service.stats().mirror_pending


@pytest.mark.anyio
async def test_native_tool_result_hook_caps_aggregate_output(tmp_path):
    provider = FakeProvider(
        [
            [
                done(
                    calls=[
                        ToolCall(
                            id="search",
                            name="memory_manage",
                            arguments={"action": "search", "query": "shared"},
                        )
                    ],
                    reason="toolUse",
                )
            ],
            [done("bounded")],
        ]
    )
    host = await CodingSessionHost.open(memory_settings(tmp_path), provider)
    try:
        for subject, marker in (("first", "x"), ("second", "y")):
            item = await host.memory.call(
                lambda service, subject=subject, marker=marker: service.facts.add(
                    subject, "shared " + marker * 15000
                )
            )
            await host.memory.call(
                lambda service, item=item: service.mutate(
                    Mutation(
                        "set_recall", id=item.id, version=1, category="project", recall_allowed=True
                    )
                )
            )
        assert (await host.execute("prompt", "搜索 shared（合成）")).ok
        results = [
            message for message in host.session.messages if isinstance(message, ToolResultMessage)
        ]
        assert len(results) == 1 and len(results[0].text) <= 24000
        assert "裁剪" in results[0].text
        assert not host.session.resource_diagnostics
    finally:
        await host.aclose()


@pytest.mark.anyio
async def test_application_native_host_borrows_shared_runtime_and_new_keeps_it(tmp_path):
    cfg = memory_settings(tmp_path)
    peer, provider = Peer(), FakeProvider([[done("hello")]])
    app = Application(cfg, provider, peer.api, user_id=7, chat_id=7, clock=lambda: 1000)
    await app.start()
    try:
        await app.handle(update(1, "hello"))
        await asyncio.wait_for(app.worker.queue.join(), 3)
        assert app.worker.host.memory is app.memory
        await app.handle(update(2, "/memory save p | shared across native sessions"))
        await idle(app)
        await app.handle(update(3, "/new"))
        await asyncio.wait_for(app.worker.queue.join(), 3)
        assert not app.memory.closed
        assert await app.memory.call(lambda service: service.stats().facts) == 1
        assert len(provider.calls) == 1
    finally:
        runtime = app.memory
        await close(app, peer)
    assert runtime.closed


@pytest.mark.anyio
async def test_telegram_recovery_memory_unknown_does_not_replay(tmp_path):
    app, peer, provider = await opened(tmp_path)
    try:
        assert app.store.claim(100, "memory", "save p | value") == "new"
        app.store.db.execute("UPDATE requests SET status='running' WHERE id=100")
        app.store.recover()
        assert "可能已写库" in final(app, 100)
        assert "未自动重做" in final(app, 100)
        assert not provider.calls
        assert await app.memory.call(lambda service: service.stats().facts) == 0
    finally:
        await close(app, peer)
