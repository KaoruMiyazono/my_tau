import asyncio
import sqlite3

import pytest

from tau_personal.runtime.diagnostics import SafeFailure
from tau_personal.runtime.timers import wait_any
from tau_personal.runtime.worker import Worker
from tau_personal.tests.test_alwayson_store import T0
from tau_personal.tests.test_channel import store
from tau_personal.tests.test_event_worker import Hosts, enqueue, settled, worker_for
from tau_personal.tests.test_timers import instant

pytestmark = pytest.mark.anyio


async def test_commands_skill_and_timer_never_enter_default_three_second_window(tmp_path):
    state = store(tmp_path)
    hosts = Hosts(state)
    ids = [
        enqueue(state, 1, kind="new", text=""),
        enqueue(state, 2, kind="compact", text=""),
        enqueue(state, 3, text="/skill:development-workflow synthetic task"),
        enqueue(state, 4, source="timer", mode="isolated"),
    ]

    async def forbidden_batch(stop, wake, seconds):
        assert seconds != 3.0
        await wait_any(stop, wake, seconds)

    worker = Worker(
        state,
        None,
        event_factory=hosts.factory,
        now_fn=lambda: instant(T0),
        wait_fn=forbidden_batch,
    )
    worker.start()
    try:
        await settled(worker, ids)
        assert all(state.get_event(i).status == "done" for i in ids)
    finally:
        await worker.aclose()
        state.aclose()


async def test_stop_after_extra_claims_returns_every_claim_without_run_or_host(
    tmp_path, monkeypatch
):
    state = store(tmp_path)
    hosts = Hosts(state)
    ids = [enqueue(state, i) for i in (1, 2, 3)]
    worker = worker_for(state, hosts)
    original = state.claim_batchable_prompts

    def claim(*args, **kwargs):
        result = original(*args, **kwargs)
        worker.stop_event.set()
        return result

    monkeypatch.setattr(state, "claim_batchable_prompts", claim)
    worker.start()
    try:
        await asyncio.wait_for(worker.runner, 0.1)
        assert all(state.get_event(i).status == "pending" for i in ids)
        assert not hosts.opened and state.db.execute("SELECT COUNT(*) FROM runs").fetchone()[0] == 0
    finally:
        await worker.aclose()
        state.aclose()


async def test_failed_batch_release_is_not_automatically_attempted_twice(tmp_path, monkeypatch):
    state = store(tmp_path)
    hosts = Hosts(state)
    enqueue(state)
    calls = []

    def broken(*args):
        calls.append(1)
        raise sqlite3.OperationalError("SYNTHETIC_SECRET")

    async def stop_during_batch(stop, wake, seconds):
        stop.set()

    worker = Worker(
        state,
        None,
        event_factory=hosts.factory,
        now_fn=lambda: instant(T0),
        wait_fn=stop_during_batch,
    )
    monkeypatch.setattr(state, "mark_events", broken)
    worker.start()
    try:
        with pytest.raises(SafeFailure):
            await worker.runner
        assert calls == [1] and not hosts.opened
    finally:
        await worker.aclose()
        state.aclose()


async def test_event_arriving_during_empty_lookup_is_not_a_lost_wakeup(tmp_path, monkeypatch):
    state = store(tmp_path)
    hosts = Hosts(state)
    worker = worker_for(state, hosts)
    original = state.claim_next_event
    ids = []

    def claim():
        result = original()
        if result is None and not ids:
            ids.append(enqueue(state))
            worker.wake()
        return result

    monkeypatch.setattr(state, "claim_next_event", claim)
    worker.start()
    try:
        for _ in range(30):
            if ids:
                break
            await asyncio.sleep(0)
        await settled(worker, ids)
        assert len(hosts.calls) == 1
    finally:
        await worker.aclose()
        state.aclose()


@pytest.mark.parametrize("method", ["start_run", "queue"])
async def test_admission_or_ack_storage_failure_never_opens_host_or_requeues_live_work(
    tmp_path, monkeypatch, method
):
    state = store(tmp_path)
    hosts = Hosts(state)
    ident = enqueue(state)

    def broken(*args):
        raise sqlite3.OperationalError("SYNTHETIC_SECRET")

    monkeypatch.setattr(state, method, broken)
    worker = worker_for(state, hosts)
    worker.start()
    try:
        with pytest.raises(SafeFailure) as caught:
            await worker.runner
        assert "SYNTHETIC_SECRET" not in str(caught.value)
        assert not hosts.opened and state.get_event(ident).status == "claimed"
    finally:
        await worker.aclose()
        state.aclose()


async def test_requested_session_substitution_fails_before_prompt_and_keeps_pointer(tmp_path):
    state = store(tmp_path)
    state.remember_session("expected-main")
    hosts = Hosts(state)

    async def substituted(mode, native_id):
        return await hosts.factory(mode, "wrong-main")

    worker = worker_for(state, hosts)
    worker.event_factory = substituted
    ident = enqueue(state)
    worker.start()
    try:
        with pytest.raises(SafeFailure):
            await worker.runner
        assert state.current_session == "expected-main" and not hosts.calls
        assert state.get_event(ident).status == "failed"
    finally:
        await worker.aclose()
        state.aclose()


async def test_repeated_user_cancel_does_not_interrupt_cleanup_or_start_next_turn(tmp_path):
    state = store(tmp_path)
    hosts = Hosts(state)
    hosts.gate = asyncio.Event()
    hosts.cleanup = asyncio.Event()
    a = enqueue(state, source="timer", mode="isolated")
    b = enqueue(state, 2)
    worker = worker_for(state, hosts)
    worker.start()
    try:
        await asyncio.wait_for(hosts.entered.wait(), 1)
        worker.cancel(100)
        await asyncio.wait_for(hosts.cleaning.wait(), 1)
        worker.cancel(101)
        for _ in range(10):
            await asyncio.sleep(0)
        assert len(hosts.calls) == 1 and state.get_event(a).status == "claimed"
        hosts.gate.set()
        hosts.cleanup.set()
        await settled(worker, [a, b])
        assert state.get_event(a).status == "failed" and len(hosts.calls) == 2
    finally:
        hosts.cleanup.set()
        await worker.aclose()
        state.aclose()
