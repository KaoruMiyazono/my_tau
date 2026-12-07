import asyncio
import sqlite3
from datetime import timedelta

import pytest

from tau_personal.runtime.diagnostics import Reason, SafeFailure
from tau_personal.runtime.timers import TimerLoop, wait_any
from tau_personal.tests.test_channel import store
from tau_personal.tests.test_timers import add_timer, instant

pytestmark = pytest.mark.anyio


def test_step_drains_more_than_one_database_batch_and_sleep_deadline(tmp_path):
    state = store(tmp_path)
    now = instant("2026-03-20T08:00:00+00:00")
    try:
        for _ in range(130):
            add_timer(state)
        loop = TimerLoop(state, on_event_queued=lambda: None, now_fn=lambda: now)
        assert loop.step() == 128 and loop.sleep_seconds() == 0
        assert loop.step() == 2 and loop.sleep_seconds() == 30
        assert loop.step() == 0
        now -= timedelta(seconds=5)
        add_timer(state)
        assert loop.sleep_seconds() == 5
    finally:
        state.aclose()


@pytest.mark.parametrize(
    "options",
    [
        {},
        {"repeat": "daily", "zone": "Europe/Madrid", "local_time": "09:00"},
        {"repeat": "interval", "interval_minutes": 15},
    ],
)
def test_insert_then_update_crash_recovers_same_occurrence_without_duplicate(
    tmp_path, monkeypatch, options
):
    state = store(tmp_path)
    timer = add_timer(state, **options)
    now = instant(timer.due_at)

    def fail(*args):
        raise sqlite3.OperationalError("SYNTHETIC_SECRET")

    monkeypatch.setattr(state, "advance_timer" if timer.repeat else "mark_timer_fired", fail)
    loop = TimerLoop(state, on_event_queued=lambda: None, now_fn=lambda: now)
    with pytest.raises(SafeFailure) as caught:
        loop.step()
    assert caught.value.diagnostic.reason == Reason.STORAGE
    assert "SYNTHETIC_SECRET" not in str(caught.value)
    assert state.get_timer(timer.id).due_at == timer.due_at
    assert state.db.execute("SELECT COUNT(*) FROM events").fetchone()[0] == 1
    state.aclose()
    reopened = store(tmp_path)
    try:
        loop = TimerLoop(reopened, on_event_queued=lambda: None, now_fn=lambda: now)
        assert loop.step() == 0
        assert reopened.db.execute("SELECT COUNT(*) FROM events").fetchone()[0] == 1
        if timer.repeat:
            assert reopened.get_timer(timer.id).due_at > timer.due_at
        else:
            assert reopened.get_timer(timer.id).status == "fired"
    finally:
        reopened.aclose()


def test_failed_insert_does_not_advance_and_fault_is_fixed_diagnostic(tmp_path, monkeypatch):
    state = store(tmp_path)
    timer = add_timer(state)
    try:

        def fail(*args):
            raise sqlite3.OperationalError("SYNTHETIC_SECRET")

        monkeypatch.setattr(state, "insert_event", fail)
        loop = TimerLoop(state, on_event_queued=lambda: None, now_fn=lambda: instant(timer.due_at))
        with pytest.raises(SafeFailure) as caught:
            loop.step()
        assert "SYNTHETIC_SECRET" not in str(caught.value)
        assert state.get_timer(timer.id).status == "pending"
        assert state.db.execute("SELECT COUNT(*) FROM events").fetchone()[0] == 0
    finally:
        state.aclose()


async def test_wake_during_database_read_is_not_cleared_before_wait(tmp_path, monkeypatch):
    state = store(tmp_path)
    observed = []

    async def fake_wait(stop, wake, seconds):
        observed.append((wake.is_set(), seconds))
        loop.stop()

    loop = TimerLoop(
        state,
        on_event_queued=lambda: None,
        wait_fn=fake_wait,
        now_fn=lambda: instant("2026-03-20T00:00:00+00:00"),
    )
    original = state.due_timers

    def due(*args):
        loop.wake()
        return original(*args)

    monkeypatch.setattr(state, "due_timers", due)
    try:
        await loop.run_forever()
        assert observed == [(True, 30)]
    finally:
        state.aclose()


async def test_wake_interrupts_30s_wait_and_recalculates_earlier_timer(tmp_path):
    state = store(tmp_path)
    now = instant("2026-03-20T07:59:55+00:00")
    waiting = asyncio.Event()
    recalculated = asyncio.Event()
    timeouts = []

    async def instrumented(stop, wake, seconds):
        timeouts.append(seconds)
        if len(timeouts) == 1:
            waiting.set()
            await wait_any(stop, wake, seconds)
        else:
            recalculated.set()
            loop.stop()

    loop = TimerLoop(state, on_event_queued=lambda: None, now_fn=lambda: now, wait_fn=instrumented)
    task = asyncio.create_task(loop.run_forever())
    try:
        await asyncio.wait_for(waiting.wait(), 1)
        add_timer(state)
        loop.wake()
        await asyncio.wait_for(recalculated.wait(), 0.05)
        await task
        assert timeouts == [30, 5]
    finally:
        loop.stop()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        state.aclose()


async def test_injected_wait_advances_fake_clock_and_callback_then_stop_no_real_sleep(tmp_path):
    state = store(tmp_path)
    timer = add_timer(state)
    now = instant(timer.due_at) - timedelta(seconds=5)
    seen = []

    async def fake_wait(stop, wake, seconds):
        nonlocal now
        seen.append(seconds)
        now += timedelta(seconds=seconds)

    def queued():
        seen.append("queued")
        loop.stop()

    loop = TimerLoop(state, on_event_queued=queued, now_fn=lambda: now, wait_fn=fake_wait)
    try:
        await loop.run_forever()
        assert seen == [5, "queued"]
        assert state.get_timer(timer.id).status == "fired"
        assert state.db.execute("SELECT COUNT(*) FROM outbox").fetchone()[0] == 0
    finally:
        state.aclose()


async def test_stop_interrupts_wait_and_closes_only_owned_waiters_not_store(tmp_path):
    state = store(tmp_path)
    entered = asyncio.Event()

    async def observed(stop, wake, seconds):
        entered.set()
        await wait_any(stop, wake, seconds)

    baseline = set(asyncio.all_tasks())
    loop = TimerLoop(
        state,
        on_event_queued=lambda: None,
        wait_fn=observed,
        now_fn=lambda: instant("2026-03-20T00:00:00+00:00"),
    )
    task = asyncio.create_task(loop.run_forever())
    try:
        await asyncio.wait_for(entered.wait(), 1)
        loop.stop()
        await asyncio.wait_for(task, 0.05)
        assert set(asyncio.all_tasks()) <= baseline
        assert state.next_timer_due() is None
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        state.aclose()


async def test_cancellation_and_wait_timeout_leave_no_event_waiter_tasks():
    baseline = set(asyncio.all_tasks())
    await wait_any(asyncio.Event(), asyncio.Event(), 0)
    assert set(asyncio.all_tasks()) <= baseline
    entered = asyncio.Event()

    async def waiting():
        entered.set()
        await wait_any(asyncio.Event(), asyncio.Event(), 30)

    task = asyncio.create_task(waiting())
    await entered.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert set(asyncio.all_tasks()) <= baseline


async def test_loop_rejects_concurrent_owner_and_does_not_retry_callback_fault(tmp_path):
    state = store(tmp_path)
    entered = asyncio.Event()
    release = asyncio.Event()

    async def blocked(stop, wake, seconds):
        entered.set()
        await release.wait()

    loop = TimerLoop(
        state,
        on_event_queued=lambda: None,
        wait_fn=blocked,
        now_fn=lambda: instant("2026-03-20T00:00:00+00:00"),
    )
    task = asyncio.create_task(loop.run_forever())
    try:
        await entered.wait()
        with pytest.raises(SafeFailure):
            await loop.run_forever()
        loop.stop()
        release.set()
        await task
        timer = add_timer(state)
        calls = []

        def broken():
            calls.append(1)
            raise RuntimeError("SYNTHETIC_SECRET")

        other = TimerLoop(state, on_event_queued=broken, now_fn=lambda: instant(timer.due_at))
        with pytest.raises(SafeFailure) as caught:
            await other.run_forever()
        assert calls == [1] and "SYNTHETIC_SECRET" not in str(caught.value)
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        state.aclose()


@pytest.mark.parametrize("seconds", [0, -1, True, float("nan"), float("inf")])
def test_invalid_check_interval_rejected(tmp_path, seconds):
    state = store(tmp_path)
    try:
        with pytest.raises(ValueError):
            TimerLoop(state, on_event_queued=lambda: None, check_seconds=seconds)
    finally:
        state.aclose()
