import asyncio
import sqlite3
from dataclasses import replace

import pytest

from tau_ai import FakeProvider
from tau_personal.channels.telegram.app import Application
from tau_personal.runtime.alwayson_environment import AlwaysOnBinding, require_run, run_environment
from tau_personal.runtime.diagnostics import SafeFailure
from tau_personal.runtime.timers import TimerLoop, wait_any
from tau_personal.runtime.worker import Worker
from tau_personal.tests.test_alwayson_app import close, idle, message, opened, until
from tau_personal.tests.test_alwayson_store import T0
from tau_personal.tests.test_channel import store
from tau_personal.tests.test_event_worker import Hosts
from tau_personal.tests.test_frontend import Peer
from tau_personal.tests.test_host import done, settings
from tau_personal.tests.test_timers import add_timer, instant

pytestmark = pytest.mark.anyio


async def test_waiting_query_and_cancel_do_not_wait_for_or_cancel_active_model(tmp_path):
    app, peer, clock, hosts = await opened(tmp_path, fake=True)
    hosts.append(Hosts(app.store))
    hosts[0].gate = asyncio.Event()
    try:
        await app.handle(message(clock, 1, "synthetic blocked model"))
        await asyncio.wait_for(hosts[0].entered.wait(), 1)
        timer = add_timer(app.store, due="2026-03-28T08:00:00+00:00")
        await app.handle(message(clock, 2, f"/waiting cancel t{timer.id}"))
        await asyncio.wait_for(app.query_worker.queue.join(), 1)
        assert app.store.get_timer(timer.id).status == "cancelled"
        assert app.worker.active is not None and not app.worker.active.done()
        assert len(hosts[0].calls) == 1
    finally:
        await close(app, peer)


async def test_shutdown_stops_producers_then_returns_batch_and_closes_database_last(tmp_path):
    peer = Peer()
    entered = asyncio.Event()
    config = replace(settings(tmp_path), alwayson_enabled=True)

    async def waited(stop, wake, seconds):
        if seconds == 3:
            entered.set()
        await wait_any(stop, wake, seconds)

    app = Application(
        config,
        FakeProvider([]),
        peer.api,
        user_id=7,
        chat_id=7,
        clock=lambda: instant(T0).timestamp(),
        wait_fn=waited,
    )
    await app.start()
    state = app.store
    observed = []
    real_close = state.aclose

    def closing_database():
        assert (
            app.timer_runner.done() and app.worker.runner.done() and app.query_worker.runner.done()
        )
        assert app.sender.done() and not app.alwayson.active
        observed.extend(state.db.execute("SELECT status FROM events"))
        real_close()

    state.aclose = closing_database
    try:
        await app.handle(message([instant(T0).timestamp()], 1, "synthetic batch"))
        await asyncio.wait_for(entered.wait(), 1)
        await asyncio.wait_for(app.aclose(), 1)
        assert observed == [("pending",)] and app.worker.host is None
    finally:
        await app.aclose()
        await peer.client.aclose()


async def test_timer_failure_is_supervised_and_all_owners_close_without_raw_error(
    tmp_path, monkeypatch
):
    def fail(self):
        raise RuntimeError("SYNTHETIC_SECRET")

    monkeypatch.setattr(TimerLoop, "step", fail)
    peer = Peer()
    app = Application(
        replace(settings(tmp_path), alwayson_enabled=True),
        FakeProvider([]),
        peer.api,
        user_id=7,
        chat_id=7,
        clock=lambda: instant(T0).timestamp(),
        batch_wait=0,
    )
    try:
        with pytest.raises(SafeFailure) as caught:
            await asyncio.wait_for(app.run(), 1)
        assert "SYNTHETIC_SECRET" not in str(caught.value)
        assert (
            app.worker.runner.done() and app.query_worker.runner.done() and app.timer_runner.done()
        )
        assert not app.alwayson.active
    finally:
        await app.aclose()
        await peer.client.aclose()


async def test_second_owner_start_failure_revokes_binding_and_does_not_leave_timer_task(
    tmp_path, monkeypatch
):
    original = Worker.start
    count = []

    def start(self):
        count.append(1)
        if len(count) == 2:
            raise RuntimeError("SYNTHETIC_SECRET")
        original(self)

    monkeypatch.setattr(Worker, "start", start)
    peer = Peer()
    app = Application(
        replace(settings(tmp_path), alwayson_enabled=True),
        FakeProvider([]),
        peer.api,
        user_id=7,
        chat_id=7,
        clock=lambda: instant(T0).timestamp(),
    )
    try:
        with pytest.raises(SafeFailure) as caught:
            await app.start()
        assert "SYNTHETIC_SECRET" not in str(caught.value)
        assert app.store is None and app.worker.runner.done() and not app.alwayson.active
        assert app.timer_runner is None and app.timer_loop.stop_event.is_set()
    finally:
        await peer.client.aclose()


async def test_disabling_feature_after_patrol_only_never_adopts_patrol_as_main(tmp_path):
    provider = FakeProvider([[done("SILENT")]])
    app, peer, clock, _ = await opened(tmp_path, provider=provider)
    try:
        timer = add_timer(app.store, due=T0, session_mode="isolated")
        app.timer_loop.wake()
        await until(lambda: app.store.get_timer(timer.id).status == "fired")
        await idle(app)
        patrol = app.store.patrol_session
        assert patrol and app.store.current_session is None
    finally:
        await close(app, peer)
    other = FakeProvider([[done("synthetic main")]])
    app2, peer2, clock2, _ = await opened(tmp_path, enabled=False, provider=other)
    try:
        await app2.handle(message(clock2, 10, "MAIN_ONLY_SYNTHETIC"))
        await app2.worker.queue.join()
        assert app2.store.current_session != patrol
        assert all(
            "内部定时唤醒" not in m.text
            for m in app2.worker.host.session.messages
            if hasattr(m, "text")
        )
    finally:
        await close(app2, peer2)


async def test_unknown_timer_alert_delivery_never_regenerates_or_resends_after_restart(tmp_path):
    provider = FakeProvider([[done("synthetic alert")]])
    app, peer, clock, _ = await opened(tmp_path, provider=provider)
    try:
        timer = add_timer(app.store, due=T0)
        app.timer_loop.wake()
        await until(lambda: app.store.get_timer(timer.id).status == "fired")
        await idle(app)
        peer.fail_send = True
        assert await app.send_one()
        assert app.store.counts() == (0, 1) and len(provider.calls) == 1
    finally:
        await close(app, peer)
    reopened, peer2, _, _ = await opened(tmp_path, provider=provider)
    try:
        assert not await reopened.send_one() and len(provider.calls) == 1
        assert reopened.worker.host is None
    finally:
        await close(reopened, peer2)


async def test_restart_recovery_does_not_run_execution_started_timer_again(tmp_path):
    app, peer, clock, _ = await opened(tmp_path, fake=True)
    timer = add_timer(app.store, due=T0)
    eid = app.store.insert_event(
        "timer", f"timer:{timer.id}", "main", "timer", {"note": "synthetic"}, T0
    )
    app.store.mark_timer_fired(timer.id)
    app.store.claim_next_event()
    run = app.store.start_run("timer", "main", [eid], T0)
    # Simulated crash state: no operation task exists, leaving a durable running record.
    await close(app, peer)
    reopened, peer2, _, hosts = await opened(tmp_path, fake=True)
    try:
        assert reopened.store.get_event(eid).status == "failed" and not hosts
        assert (
            reopened.store.db.execute("SELECT status FROM runs WHERE id=?", (run,)).fetchone()[0]
            == "failed"
        )
    finally:
        await close(reopened, peer2)


async def test_cancelled_parent_lease_blocks_copied_child_even_before_cleanup_finishes(tmp_path):
    state = store(tmp_path)
    binding = AlwaysOnBinding(state, lambda: None)
    eid = state.insert_event("timer", "timer:1", "main", "timer", {"note": "synthetic"}, T0)
    state.claim_next_event()
    run = state.start_run("timer", "main", [eid], T0)
    ready, cleanup, finish, check = (asyncio.Event() for _ in range(4))
    children = []

    async def child():
        await check.wait()
        with pytest.raises(SafeFailure):
            require_run(binding)

    async def parent():
        with run_environment(state, run):
            children.append(asyncio.create_task(child()))
            ready.set()
            try:
                await asyncio.Event().wait()
            finally:
                cleanup.set()
                await finish.wait()

    task = asyncio.create_task(parent())
    await ready.wait()
    task.cancel()
    await cleanup.wait()
    try:
        check.set()
        await children[0]
        assert not task.done()
    finally:
        finish.set()
        await asyncio.gather(task, return_exceptions=True)
        state.aclose()


def test_ingress_failure_rolls_back_digest_ledger_and_event(tmp_path):
    state = store(tmp_path)
    state.db.executescript(
        "CREATE TRIGGER synthetic_fail BEFORE INSERT ON events "
        "BEGIN SELECT RAISE(ABORT,'synthetic'); END;"
    )
    try:
        with pytest.raises(sqlite3.IntegrityError):
            state.admit_event(1, "prompt", "synthetic", T0)
        assert state.db.execute("SELECT COUNT(*) FROM requests").fetchone()[0] == 0
        assert state.db.execute("SELECT COUNT(*) FROM events").fetchone()[0] == 0
        state.db.execute("DROP TRIGGER synthetic_fail")
        assert state.admit_event(1, "prompt", "synthetic", T0)
        assert not state.admit_event(1, "new", "", T0)
        assert state.claim(1, "waiting", "") == "conflict"
    finally:
        state.aclose()


def test_legacy_or_sdk_event_ids_cannot_cross_into_command_execution(tmp_path):
    state = store(tmp_path)
    try:
        state.insert_event("telegram", "telegram:20", "main", "prompt", {"text": "synthetic"}, T0)
        assert state.claim(20, "cancel", "") == "duplicate"
        assert state.claim(21, "help", "") == "new"
        assert not state.admit_event(21, "prompt", "synthetic", T0)
    finally:
        state.aclose()
