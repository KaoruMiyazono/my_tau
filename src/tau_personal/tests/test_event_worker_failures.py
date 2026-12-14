import asyncio
import sqlite3

import pytest

from tau_personal.runtime.diagnostics import SafeFailure
from tau_personal.runtime.host import RunResult
from tau_personal.runtime.worker import Worker
from tau_personal.tests.test_alwayson_store import T0
from tau_personal.tests.test_channel import store
from tau_personal.tests.test_event_worker import Hosts, enqueue, settled, worker_for
from tau_personal.tests.test_timers import instant

pytestmark = pytest.mark.anyio


async def test_finish_storage_fault_does_not_regenerate_and_restart_never_reexecutes_started_timer(
    tmp_path, monkeypatch
):
    state = store(tmp_path)
    hosts = Hosts(state)
    ident = enqueue(state, source="timer", mode="isolated")

    def broken(*args):
        raise sqlite3.OperationalError("SYNTHETIC_SECRET")

    monkeypatch.setattr(state, "finish_run", broken)
    worker = worker_for(state, hosts)
    worker.start()
    with pytest.raises(SafeFailure) as caught:
        await worker.runner
    assert "SYNTHETIC_SECRET" not in str(caught.value)
    assert len(hosts.calls) == 1 and state.get_event(ident).status == "claimed"
    await worker.aclose()
    state.aclose()
    reopened = store(tmp_path)
    hosts2 = Hosts(reopened)
    worker2 = worker_for(reopened, hosts2)
    worker2.start()
    try:
        assert reopened.get_event(ident).status == "failed"
        new = enqueue(reopened, 2)
        worker2.wake()
        await settled(worker2, [new])
        assert len(hosts2.calls) == 1 and hosts2.calls[0][2] == "synthetic prompt"
    finally:
        await worker2.aclose()
        reopened.aclose()


async def test_repeated_close_and_cancel_drain_running_patrol_before_closing_both_hosts(tmp_path):
    state = store(tmp_path)
    hosts = Hosts(state)
    a = enqueue(state)
    worker = worker_for(state, hosts)
    worker.start()
    await settled(worker, [a])
    hosts.entered.clear()
    hosts.gate = asyncio.Event()
    hosts.cleanup = asyncio.Event()
    hosts.cleaning.clear()
    b = enqueue(state, 2, source="timer", mode="isolated")
    c = enqueue(state, 3)
    worker.wake()
    await hosts.entered.wait()
    close = asyncio.create_task(worker.aclose())
    await hosts.cleaning.wait()
    close.cancel()
    close.cancel()
    await asyncio.sleep(0)
    assert not close.done() and not hosts.closed and len(hosts.calls) == 2
    hosts.cleanup.set()
    with pytest.raises(asyncio.CancelledError):
        await close
    await worker.aclose()
    try:
        assert sorted(hosts.closed) == ["isolated", "main"]
        assert state.get_event(b).status == "failed" and state.get_event(c).status == "pending"
        assert (
            state.db.execute(
                "SELECT COUNT(*) FROM outbox WHERE group_key='run:2:final'"
            ).fetchone()[0]
            == 0
        )
    finally:
        state.aclose()


async def test_query_owner_remains_independent_while_event_model_is_waiting(tmp_path):
    state = store(tmp_path)
    hosts = Hosts(state)
    hosts.gate = asyncio.Event()
    ident = enqueue(state)
    worker = worker_for(state, hosts)
    worker.start()
    await hosts.entered.wait()

    async def query(kind, text):
        return RunResult(True, "synthetic direct result")

    direct = Worker(state, None, query=query)
    direct.start()
    try:
        direct.submit(100, "waiting", "")
        await direct.queue.join()
        assert state.get_event(ident).status == "claimed"
        assert (
            state.db.execute("SELECT status FROM requests WHERE id=100").fetchone()[0]
            == "succeeded"
        )
        assert len(hosts.calls) == 1
    finally:
        await direct.aclose()
        await worker.aclose()
        state.aclose()


async def test_resume_is_serialized_and_cannot_select_reserved_patrol(tmp_path):
    state = store(tmp_path)
    state.remember_patrol_session("patrol-synthetic")
    numbers = state.session_numbers(["target-synthetic", "patrol-synthetic"])
    hosts = Hosts(state)
    a = enqueue(state, 1, kind="resume", text=str(numbers["target-synthetic"]))
    b = enqueue(state, 2, kind="resume", text=str(numbers["patrol-synthetic"]))
    c = enqueue(state, 3, kind="compact", text="")
    worker = worker_for(state, hosts)
    worker.start()
    try:
        await settled(worker, [a, b, c])
        assert (
            state.current_session == "target-synthetic"
            and state.patrol_session == "patrol-synthetic"
        )
        assert hosts.opened[0][1] == "target-synthetic"
        assert [call[1] for call in hosts.calls] == ["compact"]
        assert state.get_event(b).status == "failed"
    finally:
        await worker.aclose()
        state.aclose()


async def test_clock_rollback_clamps_run_end_and_idle_stop_finishes_without_spin(tmp_path):
    state = store(tmp_path)
    hosts = Hosts(state)
    clocks = iter([instant(T0), instant(T0), instant(T0), instant("2026-03-26T00:00:00+00:00")])
    # Recovery, start, render, finish use the injected clock in that order.
    ident = enqueue(state, source="timer")
    worker = Worker(state, None, event_factory=hosts.factory, now_fn=lambda: next(clocks))
    worker.start()
    try:
        await settled(worker, [ident])
        started, ended = state.db.execute("SELECT started_at,ended_at FROM runs").fetchone()
        assert ended == started
        worker.stop_event.set()
        worker.wake()
        await asyncio.wait_for(worker.runner, 0.1)
        assert not worker.failed
    finally:
        await worker.aclose()
        state.aclose()


async def test_both_hosts_close_even_when_one_close_raises_and_error_is_sanitized(tmp_path):
    state = store(tmp_path)
    hosts = Hosts(state)
    ids = [enqueue(state, 1), enqueue(state, 2, source="timer", mode="isolated")]
    worker = worker_for(state, hosts)
    worker.start()
    await settled(worker, ids)

    async def broken():
        hosts.closed.append("main")
        raise RuntimeError("SYNTHETIC_SECRET")

    worker.host.aclose = broken
    try:
        with pytest.raises(SafeFailure) as caught:
            await worker.aclose()
        assert "SYNTHETIC_SECRET" not in str(caught.value) and sorted(hosts.closed) == [
            "isolated",
            "main",
        ]
    finally:
        state.aclose()
