import asyncio
import os

import pytest

from tau_personal.extensions.health_summary import health_summary
from tau_personal.runtime.collector import ManagedCollector
from tau_personal.runtime.diagnostics import Reason, SafeFailure
from tau_personal.tests.collector_fixture import fake_collector, until


def owner(settings, **kwargs):
    return ManagedCollector(settings, check_timeout=2, startup_observation=0.05, **kwargs)


@pytest.mark.anyio
async def test_real_fake_process_continues_collecting_while_no_model_runs(tmp_path):
    settings, trace = fake_collector(tmp_path, check_mode="chunked")
    service = owner(settings)
    try:
        await service.start()
        await until(lambda: (trace / "run_ready").exists())
        csv_path = settings.data_root / "users/u1/2026-12-04/health/08.csv"
        before = csv_path.stat().st_size
        await until(lambda: csv_path.stat().st_size > before)
        text = await asyncio.to_thread(health_summary, settings.data_root, "2026-12-04")
        assert "心率：有效样本" in text and "72/72/72" in text
        assert service.running
    finally:
        await service.aclose()
    assert not service.running and (trace / "run_exited").exists()
    await service.aclose()
    with pytest.raises(RuntimeError):
        await service.start()


@pytest.mark.anyio
@pytest.mark.parametrize(
    "mode,reply,reason",
    [
        ("bad", {}, Reason.COLLECTION_CHECK),
        ("fail", {}, Reason.COLLECTION_CHECK),
        ("large", {}, Reason.COLLECTION_CHECK),
        ("hang", {}, Reason.COLLECTION_CHECK),
        ("ok", {"raw_enabled": 1}, Reason.COLLECTION_RAW),
        ("ok", {"output_directory": "/synthetic/wrong-root"}, Reason.COLLECTION_ROOT),
        ("ok", {"devices": True}, Reason.COLLECTION_CHECK),
        ("ok", {"configuration_valid": "true"}, Reason.COLLECTION_CHECK),
    ],
)
async def test_failed_preflight_is_bounded_sanitized_and_never_launches_run(
    tmp_path, capsys, mode, reply, reason
):
    settings, trace = fake_collector(tmp_path, check_mode=mode, reply=reply)
    service = ManagedCollector(
        settings, check_timeout=1, startup_observation=0.01, shutdown_grace=1
    )
    with pytest.raises(SafeFailure) as caught:
        await service.start()
    assert caught.value.diagnostic.reason == reason
    assert not service.running and not (trace / "run_started").exists()
    assert "SYNTHETIC" not in str(caught.value) and str(tmp_path) not in str(caught.value)
    assert "SYNTHETIC" not in capsys.readouterr().out


@pytest.mark.anyio
async def test_unexpected_exit_is_not_automatically_restarted(tmp_path):
    settings, trace = fake_collector(tmp_path)
    service = owner(settings)
    try:
        await service.start()
        await until(lambda: (trace / "run_ready").exists())
        (trace / "exit_requested").touch()
        with pytest.raises(SafeFailure) as caught:
            await service.wait()
        assert caught.value.diagnostic.reason == Reason.COLLECTION_EXIT
        assert not service.running
        assert (trace / "run_exited").exists()
    finally:
        await service.aclose()


@pytest.mark.anyio
async def test_cancel_preflight_reaps_only_owned_check_process(tmp_path):
    settings, trace = fake_collector(tmp_path, check_mode="hang")
    service = owner(settings)
    task = asyncio.create_task(service.start())
    try:
        await until(lambda: (trace / "check_started").exists())
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert not service.running and not (trace / "run_started").exists()
        assert (trace / "check_exited").exists()
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await service.aclose()


@pytest.mark.anyio
async def test_cancel_startup_drains_owned_run(tmp_path):
    settings, trace = fake_collector(tmp_path)
    service = ManagedCollector(settings, startup_observation=30)
    task = asyncio.create_task(service.start())
    try:
        await until(lambda: (trace / "run_ready").exists())
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert not service.running and (trace / "run_exited").exists()
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await service.aclose()


@pytest.mark.anyio
async def test_cancel_during_creation_still_acquires_and_reaps_child(tmp_path, monkeypatch):
    settings, trace = fake_collector(tmp_path, check_mode="hang")
    service = owner(settings)
    original = asyncio.create_subprocess_exec
    made = asyncio.Event()
    release = asyncio.Event()

    async def delayed(*args, **kwargs):
        child = await original(*args, **kwargs)
        made.set()
        await release.wait()
        return child

    monkeypatch.setattr(asyncio, "create_subprocess_exec", delayed)
    task = asyncio.create_task(service.start())
    try:
        await made.wait()
        await until(lambda: (trace / "check_started").exists())
        task.cancel()
        await asyncio.sleep(0.02)
        assert not task.done()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert not service.running and (trace / "check_exited").exists()
    finally:
        release.set()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await service.aclose()


@pytest.mark.anyio
async def test_slow_stop_and_repeated_cancel_do_not_leave_running_child(tmp_path):
    settings, trace = fake_collector(tmp_path, stop_delay=0.2)
    notices = []
    service = owner(settings, shutdown_grace=0.02, on_waiting=lambda: notices.append("waiting"))
    await service.start()
    await until(lambda: (trace / "run_ready").exists())
    closing = asyncio.create_task(service.aclose())
    try:
        await until(lambda: service.stop_overdue)
        assert not closing.done() and service.running and notices == ["waiting"]
        closing.cancel()
        await asyncio.sleep(0.01)
        closing.cancel()
        with pytest.raises(asyncio.CancelledError):
            await closing
        assert not service.running and (trace / "run_exited").exists()
    finally:
        await service.aclose()


@pytest.mark.anyio
async def test_does_not_signal_foreign_process_from_disk_pid(tmp_path):
    settings_a, trace_a = fake_collector(tmp_path / "a")
    settings_b, trace_b = fake_collector(tmp_path / "b")
    a, b = owner(settings_a), owner(settings_b)
    try:
        await asyncio.gather(a.start(), b.start())
        await until(lambda: (trace_a / "run_ready").exists() and (trace_b / "run_ready").exists())
        (settings_a.data_root / "state/process.json").write_text('{"pid":' + str(b.pid) + "}")
        await a.aclose()
        assert b.running and not (trace_b / "run_signal").exists()
        os.kill(b.pid, 0)
    finally:
        await asyncio.gather(a.aclose(), b.aclose())
