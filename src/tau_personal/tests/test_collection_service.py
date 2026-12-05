import asyncio
import signal
from dataclasses import replace

import pytest

from tau_agent.messages import ToolCall
from tau_ai import FakeProvider
from tau_personal.application import cli
from tau_personal.application.config import load_config
from tau_personal.runtime.collection_service import run_with_collection
from tau_personal.runtime.collector import ManagedCollector
from tau_personal.runtime.diagnostics import Reason, SafeFailure
from tau_personal.tests.collector_fixture import fake_collector, until
from tau_personal.tests.test_collector_config import collector_config
from tau_personal.tests.test_config_cli import config_file
from tau_personal.tests.test_frontend import Peer, idle, update
from tau_personal.tests.test_health_prompt import PROMPT
from tau_personal.tests.test_host import done


class Provider(FakeProvider):
    closed = False

    async def aclose(self):
        self.closed = True


def configuration(tmp_path, **options):
    settings, trace = fake_collector(tmp_path / "fake", **options)
    config = load_config(config_file(tmp_path))
    return replace(
        config,
        host=replace(config.host, watch_data_root=settings.data_root, system_prompt_file=PROMPT),
        collector=settings,
    ), trace


def wire(monkeypatch, provider, peer, apps):
    original = cli.Application

    def app(*args, **kwargs):
        instance = original(*args, **kwargs, clock=lambda: 1000)
        apps.append(instance)
        return instance

    monkeypatch.setattr(cli, "Application", app)
    monkeypatch.setattr(cli, "TelegramClient", lambda token: peer.api)
    monkeypatch.setattr(cli, "OpenAICompatibleProvider", lambda config: provider)


def authorized(config, mid, text):
    return update(
        mid,
        text,
        **{
            "from": {"id": config.user_id, "is_bot": False},
            "chat": {"id": config.chat_id, "type": "private"},
        },
    )


@pytest.mark.anyio
async def test_missing_permission_before_any_client_or_child_or_state(tmp_path, monkeypatch):
    config = load_config(collector_config(tmp_path))

    def forbidden(*a, **k):
        pytest.fail("Unauthorized client or child")

    monkeypatch.setattr(cli, "TelegramClient", forbidden)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", forbidden)
    with pytest.raises(SafeFailure) as caught:
        await cli.serve(config)
    assert caught.value.diagnostic.reason == Reason.COLLECTION_PERMISSION
    assert not config.host.data_dir.exists()
    assert cli.main(["--config", str(tmp_path / "private.toml"), "--allow-host-tools"]) == 1
    assert not config.host.data_dir.exists()


def test_allow_flag_without_enabled_config_fails_closed(tmp_path):
    p = config_file(tmp_path)
    assert cli.main(["--config", str(p), "--allow-host-tools", "--allow-collection"]) == 1
    assert not (tmp_path / "state").exists()


@pytest.mark.anyio
async def test_idle_collection_and_native_query_then_shutdown(tmp_path, monkeypatch):
    config, trace = configuration(tmp_path)
    provider = Provider(
        [
            [done(calls=[ToolCall(id="s", name="watch_status", arguments={})], reason="toolUse")],
            [
                done(
                    calls=[
                        ToolCall(id="h", name="health_summary", arguments={"date": "2026-12-04"})
                    ],
                    reason="toolUse",
                )
            ],
            [done("合成采集数据已查询。")],
        ]
    )
    peer = Peer()
    apps = []
    wire(monkeypatch, provider, peer, apps)
    task = asyncio.create_task(cli.serve(config, allow_collection=True))
    try:
        await until(lambda: apps and apps[0].worker is not None and (trace / "run_ready").exists())
        path = config.host.watch_data_root / "users/u1/2026-12-04/health/08.csv"
        before = path.stat().st_size
        await until(lambda: path.stat().st_size > before)
        assert not provider.calls
        app = apps[0]
        await app.handle(authorized(config, 1, "已理解摘要外发边界，查询合成日期健康数据。"))
        await idle(app)
        assert len(provider.calls) == 3
        assert "采集、存储、查询分析一体化" in provider.calls[0][1]
        assert "合成采集数据已查询。" in next(
            m.text for m in reversed(app.worker.host.session.messages) if m.text
        )
        assert not (trace / "run_signal").exists()
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await peer.client.aclose()
    assert provider.closed and (trace / "run_exited").exists()


@pytest.mark.anyio
async def test_model_cancel_does_not_stop_background_collection(tmp_path, monkeypatch):
    config, trace = configuration(tmp_path)

    class Blocking(Provider):
        def __init__(self):
            super().__init__([[done("must not finish")]])
            self.begun = asyncio.Event()

        def stream_response(self, **kwargs):
            base = super().stream_response(**kwargs)

            async def stream():
                self.begun.set()
                await asyncio.Event().wait()
                async for event in base:
                    yield event

            return stream()

    provider = Blocking()
    peer = Peer()
    apps = []
    wire(monkeypatch, provider, peer, apps)
    task = asyncio.create_task(cli.serve(config, allow_collection=True))
    try:
        await until(lambda: apps and apps[0].worker is not None and (trace / "run_ready").exists())
        app = apps[0]
        await app.handle(authorized(config, 1, "开始合成分析"))
        await asyncio.wait_for(provider.begun.wait(), 3)
        await app.handle(authorized(config, 2, "/cancel"))
        await idle(app)
        path = config.host.watch_data_root / "users/u1/2026-12-04/health/08.csv"
        before = path.stat().st_size
        await until(lambda: path.stat().st_size > before)
        assert not task.done() and not (trace / "run_signal").exists()
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await peer.client.aclose()
    assert (trace / "run_exited").exists()


@pytest.mark.anyio
async def test_collector_exit_stops_frontend_and_closes_clients(tmp_path, monkeypatch):
    config, trace = configuration(tmp_path)
    peer = Peer()
    provider = Provider([])
    apps = []
    wire(monkeypatch, provider, peer, apps)
    task = asyncio.create_task(cli.serve(config, allow_collection=True))
    try:
        await until(lambda: apps and apps[0].worker is not None and (trace / "run_ready").exists())
        (trace / "exit_requested").touch()
        with pytest.raises(SafeFailure) as caught:
            await asyncio.wait_for(task, 4)
        assert caught.value.diagnostic.reason == Reason.COLLECTION_EXIT
        assert (trace / "run_exited").exists() and provider.closed
        assert apps and apps[0].worker.closing
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await peer.client.aclose()


@pytest.mark.anyio
async def test_frontend_start_failure_reaps_collection(tmp_path, monkeypatch):
    config, trace = configuration(tmp_path)
    peer = Peer()
    provider = Provider([])
    apps = []
    wire(monkeypatch, provider, peer, apps)

    async def bad_identity():
        raise RuntimeError("SYNTHETIC_SECRET")

    monkeypatch.setattr(peer.api, "identity", bad_identity)
    try:
        with pytest.raises(SafeFailure) as caught:
            await cli.serve(config, allow_collection=True)
        assert "SYNTHETIC" not in str(caught.value)
        assert (trace / "run_exited").exists() and provider.closed
    finally:
        await peer.client.aclose()


@pytest.mark.anyio
async def test_sdk_root_mismatch_is_rejected_before_clients(tmp_path, monkeypatch):
    config, _ = configuration(tmp_path)
    config = replace(config, collector=replace(config.collector, data_root=tmp_path / "wrong-root"))
    monkeypatch.setattr(
        cli, "TelegramClient", lambda *a: pytest.fail("Must not initialize clients")
    )
    with pytest.raises(SafeFailure) as caught:
        await cli.serve(config, allow_collection=True)
    assert caught.value.diagnostic.reason == Reason.COLLECTION_ROOT


@pytest.mark.anyio
async def test_normal_frontend_return_closes_collector(tmp_path):
    settings, trace = fake_collector(tmp_path)
    owner = ManagedCollector(settings, startup_observation=0.05)

    async def frontend():
        await until(lambda: (trace / "run_ready").exists())

    await run_with_collection(owner, frontend)
    assert not owner.running and (trace / "run_exited").exists()


@pytest.mark.anyio
async def test_app_lock_remains_held_while_slow_collector_is_draining(tmp_path, monkeypatch):
    config, trace = configuration(tmp_path, stop_delay=0.2)
    peer = Peer()
    provider = Provider([])
    apps = []
    wire(monkeypatch, provider, peer, apps)
    try:
        with cli.process_lock(config.host.data_dir):
            task = asyncio.create_task(cli.serve(config, allow_collection=True))
            try:
                await until(
                    lambda: apps and apps[0].worker is not None and (trace / "run_ready").exists()
                )
                task.cancel()
                await until(lambda: (trace / "run_signal").exists())
                assert not task.done()
                with pytest.raises(SafeFailure), cli.process_lock(config.host.data_dir):
                    pass
                await asyncio.gather(task, return_exceptions=True)
                assert (trace / "run_exited").exists()
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
        with cli.process_lock(config.host.data_dir):
            pass
    finally:
        await peer.client.aclose()


@pytest.mark.anyio
async def test_cli_sigterm_callback_runs_collection_cleanup_and_restores_handlers(
    tmp_path, monkeypatch
):
    config, trace = configuration(tmp_path)
    peer = Peer()
    provider = Provider([])
    apps = []
    wire(monkeypatch, provider, peer, apps)
    loop = asyncio.get_running_loop()
    handlers = {}
    restored = []
    monkeypatch.setattr(
        loop, "add_signal_handler", lambda sig, callback: handlers.__setitem__(sig, callback)
    )
    monkeypatch.setattr(loop, "remove_signal_handler", lambda sig: handlers.pop(sig, None))
    monkeypatch.setattr(cli.signal, "signal", lambda sig, handler: restored.append(sig))
    task = asyncio.create_task(cli._serve_cli(config, True))
    try:
        await until(lambda: apps and apps[0].worker is not None and (trace / "run_ready").exists())
        handlers[signal.SIGTERM]()
        await asyncio.wait_for(task, 4)
        assert (trace / "run_exited").exists() and provider.closed
        assert set(restored) == {signal.SIGINT, signal.SIGTERM} and not handlers
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await peer.client.aclose()


@pytest.mark.anyio
async def test_repeated_parent_cancel_reaps_children(tmp_path):
    settings, trace = fake_collector(tmp_path, stop_delay=0.15)
    owner = ManagedCollector(
        settings, startup_observation=0.05, shutdown_grace=0.01, on_waiting=lambda: None
    )
    ready = asyncio.Event()

    async def frontend():
        ready.set()
        await asyncio.Event().wait()

    task = asyncio.create_task(run_with_collection(owner, frontend))
    try:
        await ready.wait()
        await until(lambda: (trace / "run_ready").exists())
        task.cancel()
        await asyncio.sleep(0.03)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert not owner.running and (trace / "run_exited").exists()
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await owner.aclose()
