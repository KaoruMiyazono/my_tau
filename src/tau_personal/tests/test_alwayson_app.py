import asyncio
from dataclasses import replace

import pytest

from tau_agent.messages import ToolCall
from tau_ai import FakeProvider
from tau_personal.channels.telegram.app import Application
from tau_personal.tests.test_alwayson_store import T0, T1
from tau_personal.tests.test_event_worker import Hosts
from tau_personal.tests.test_frontend import Peer, update
from tau_personal.tests.test_host import done, settings
from tau_personal.tests.test_timers import add_timer, instant

pytestmark = pytest.mark.anyio


async def opened(tmp_path, *, enabled=True, provider=None, fake=False):
    peer = Peer()
    clock = [instant(T0).timestamp()]
    config = replace(settings(tmp_path), alwayson_enabled=enabled, alwayson_timezone="UTC")
    hosts = []

    async def event_factory(mode, sid):
        if not hosts:
            hosts.append(Hosts(app.store))
        return await hosts[0].factory(mode, sid)

    app = Application(
        config,
        provider or FakeProvider([]),
        peer.api,
        user_id=7,
        chat_id=7,
        clock=lambda: clock[0],
        event_factory=event_factory if fake else None,
        batch_wait=0,
    )
    await app.start()
    app.sender.cancel()
    await asyncio.gather(app.sender, return_exceptions=True)
    return app, peer, clock, hosts


def message(clock, mid, text, **changes):
    return update(mid, text, **{"date": int(clock[0]), **changes})


async def until(predicate):
    for _ in range(5000):
        if predicate():
            return
        await asyncio.sleep(0)
    raise AssertionError("synthetic application did not settle")


async def idle(app):
    await until(
        lambda: (
            app.store.db.execute(
                "SELECT COUNT(*) FROM events WHERE status IN ('pending','claimed')"
            ).fetchone()[0]
            == 0
        )
    )
    if app.worker.runner.done():
        app.worker.runner.result()


async def close(app, peer):
    await app.aclose()
    await peer.client.aclose()


@pytest.mark.parametrize(
    "changes",
    [
        {"from": {"id": 8, "is_bot": False}},
        {"from": {"id": 7, "is_bot": True}},
        {"chat": {"id": 7, "type": "group"}},
        {"date": 0},
    ],
)
async def test_authorization_precedes_event_admission_and_local_waiting(tmp_path, changes):
    app, peer, clock, hosts = await opened(tmp_path, fake=True)
    try:
        await app.handle(message(clock, 1, "synthetic prompt", **changes))
        await app.handle(message(clock, 2, "/waiting cancel t1", **changes))
        assert not hosts and app.store.db.execute("SELECT COUNT(*) FROM events").fetchone()[0] == 0
        assert app.store.db.execute("SELECT COUNT(*) FROM requests").fetchone()[0] == 0
    finally:
        await close(app, peer)


async def test_event_and_legacy_commands_share_global_message_dedup_and_advance_offset(tmp_path):
    app, peer, clock, hosts = await opened(tmp_path, fake=True)
    try:
        await app.handle(message(clock, 1, "synthetic prompt"))
        await idle(app)
        await app.handle(message(clock, 1, "/cancel"))
        await app.handle(message(clock, 1, "different conflicting prompt"))
        await app.handle(message(clock, 2, "/help"))
        await app.handle(message(clock, 2, "synthetic prompt"))
        assert len(hosts[0].calls) == 1
        assert app.store.db.execute("SELECT COUNT(*) FROM events").fetchone()[0] == 1
        assert (
            app.store.db.execute("SELECT status FROM requests WHERE id=1").fetchone()[0] == "event"
        )
        assert app.store.offset == 3
        while await app.send_one():
            pass
        assert sum("synthetic answer" in x for x in peer.sent) == 1
    finally:
        await close(app, peer)


@pytest.mark.parametrize(
    "command", ["/waiting", "/waiting@other_bot", "/waiting extra", "/waiting cancel ../../x"]
)
async def test_waiting_commands_never_open_agent_or_fall_back_to_model(tmp_path, command):
    app, peer, clock, hosts = await opened(tmp_path, fake=True)
    try:
        await app.handle(message(clock, 1, command))
        await app.query_worker.queue.join()
        assert not hosts and app.worker.host is None
        assert app.store.db.execute("SELECT COUNT(*) FROM events").fetchone()[0] == 0
    finally:
        await close(app, peer)


async def test_waiting_cancel_works_with_feature_disabled_and_retained_task(tmp_path):
    app, peer, clock, hosts = await opened(tmp_path, enabled=False)
    try:
        timer = add_timer(app.store, repeat="interval", interval_minutes=15)
        await app.handle(message(clock, 1, "/waiting@test_bot"))
        await app.query_worker.queue.join()
        await app.handle(message(clock, 2, f"/waiting cancel t{timer.id}"))
        await app.query_worker.queue.join()
        assert app.store.get_timer(timer.id).status == "cancelled"
        assert app.timer_loop is None and app.timer_runner is None and app.worker.host is None
        while await app.send_one():
            pass
        assert any("后续不再重复" in text for text in peer.sent)
    finally:
        await close(app, peer)


@pytest.mark.parametrize("note", ["Project review synthetic", "daily brief", "每日简报"])
async def test_native_schedule_then_timer_wakeup_silent_and_restart_no_redelivery(tmp_path, note):
    provider = FakeProvider(
        [
            [
                done(
                    calls=[
                        ToolCall(
                            id="schedule",
                            name="schedule_task",
                            arguments={
                                "when": "2026-03-27T08:00:00Z",
                                "note": note,
                                "isolated": True,
                            },
                        )
                    ],
                    reason="toolUse",
                )
            ],
            [done("synthetic confirmation")],
            [done("SILENT")],
        ]
    )
    app, peer, clock, _ = await opened(tmp_path, provider=provider)
    try:
        await app.handle(message(clock, 1, "synthetic authorized scheduling request"))
        await idle(app)
        assert len(provider.calls) == 2 and app.store.get_timer(1).status == "pending"
        main = app.store.current_session
        while await app.send_one():
            pass
        before = app.store.db.execute("SELECT COUNT(*) FROM outbox").fetchone()[0]
        clock[0] = instant(T1).timestamp()
        app.timer_loop.wake()
        await until(lambda: app.store.get_timer(1).status == "fired")
        await idle(app)
        assert len(provider.calls) == 3 and app.store.current_session == main
        assert any(note in getattr(msg, "text", "") for msg in provider.calls[2][2])
        assert app.store.patrol_session and app.store.patrol_session != main
        assert app.store.db.execute("SELECT COUNT(*) FROM outbox").fetchone()[0] == before
        assert not await app.send_one()
    finally:
        await close(app, peer)
    reopened, peer2, _, _ = await opened(tmp_path, provider=provider)
    try:
        await reopened.handle(
            message([instant(T0).timestamp()], 1, "synthetic authorized scheduling request")
        )
        assert len(provider.calls) == 3 and not await reopened.send_one()
        assert reopened.worker.host is None and reopened.worker.patrol_host is None
    finally:
        await close(reopened, peer2)


async def test_pending_admission_is_bounded_and_timer_backpressure_does_not_busy_spin(tmp_path):
    app, peer, clock, hosts = await opened(tmp_path, fake=True)
    try:
        # Handle is synchronous between awaits: ingress fills before owner gets a turn.
        for mid in range(1, 10):
            await app.handle(message(clock, mid, f"synthetic {mid}"))
        assert app.store.event_backlog() == 8
        assert (
            app.store.db.execute("SELECT status FROM requests WHERE id=9").fetchone()[0]
            == "rejected"
        )
        timer = add_timer(app.store, due=T0)
        assert app.timer_loop.step() == 0 and app.timer_loop.blocked
        assert app.timer_loop.sleep_seconds() == 30
        assert app.store.get_timer(timer.id).status == "pending"
        await idle(app)
        app.timer_loop.wake()
        await until(lambda: app.store.get_timer(timer.id).status == "fired")
        await idle(app)
    finally:
        await close(app, peer)


async def test_pending_messages_block_timer_without_advancing_then_resume_after_drain(tmp_path):
    app, peer, clock, _ = await opened(tmp_path, fake=True)
    try:
        for index in range(32):
            app.store.queue(f"synthetic:{index}", "synthetic queued")
        timer = add_timer(app.store, due=T0)
        assert app.timer_loop.step() == 0 and app.store.get_timer(timer.id).status == "pending"
        assert "积压" in app.status_text()
        while await app.send_one():
            pass
        app.timer_loop.wake()
        await until(lambda: app.store.get_timer(timer.id).status == "fired")
        await idle(app)
    finally:
        await close(app, peer)
