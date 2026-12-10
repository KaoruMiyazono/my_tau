"""Startup rollback, producer-before-consumer shutdown, unknown recovery and SDK guards."""

from __future__ import annotations

import asyncio
import sqlite3
from pathlib import Path

import pytest

from tau_ai.fake import FakeProvider
from tau_personal.alwayson.models import PreparedSource, VerifiedInbound
from tau_personal.application.service import Service
from tau_personal.runtime.diagnostics import SafeFailure
from tau_personal.runtime.timers import iso_utc
from tau_personal.runtime.worker import Worker
from tau_personal.tests.service_p3_fixture import (
    NOW,
    BlockingProvider,
    answer,
    make_service,
    texts,
    until,
)

pytestmark = pytest.mark.anyio


@pytest.mark.parametrize(
    "failure",
    [
        "prepare",
        "bootstrap",
        "worker",
        "registry",
        "default_off",
        "timer_missing",
        "inactive_binding",
        "second_agent",
        "default_binding",
    ],
)
async def test_startup_failure_closes_every_acquired_resource_without_accepting(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    failure: str,
) -> None:
    trace: list[str] = []
    service, sources, senders = make_service(tmp_path, FakeProvider([]), trace=trace)
    state_holder = []
    original = service.bootstrap

    async def bootstrap(owner: Service, prepared: tuple[PreparedSource, ...]) -> None:
        await original(owner, prepared)
        state_holder.append(owner.store)
        if failure == "bootstrap":
            raise RuntimeError("SYNTHETIC_PRIVATE_BOOTSTRAP")
        if failure == "timer_missing":
            owner.timer_loop = None
        elif failure == "inactive_binding":
            assert owner.alwayson is not None
            owner.alwayson.active = False
        elif failure == "second_agent":
            assert owner.worker is not None and owner.store is not None
            owner.query_worker = Worker(owner.store, None, event_factory=owner.worker.event_factory)

    service.bootstrap = bootstrap
    if failure == "prepare":
        sources[1].fail_prepare = True
    elif failure == "worker":

        def fail_start(self: Worker) -> None:
            raise RuntimeError("SYNTHETIC_PRIVATE_WORKER")

        monkeypatch.setattr(Worker, "start", fail_start)
    elif failure == "registry":
        senders[1].instance_id = senders[0].instance_id
    elif failure == "default_off":
        service.multichannel = False
    elif failure == "default_binding":
        sources[0].workspace = tmp_path / "different-synthetic-workspace"
    with pytest.raises(SafeFailure) as caught:
        await service.start()
    assert "SYNTHETIC_PRIVATE" not in str(caught.value)
    assert not service.accepting and service.store is None
    assert not service.pollers and not any(value.startswith("receive:") for value in trace)
    assert all(source.closed for source in sources)
    if state_holder:
        state = state_holder[0]
        assert state is not None
        with pytest.raises(sqlite3.ProgrammingError):
            state.counts()
    await service.aclose()


async def test_source_failure_stops_all_tasks_and_never_starts_an_agent(tmp_path: Path) -> None:
    provider = FakeProvider([])
    service, sources, _ = make_service(tmp_path, provider)
    sources[1].fail_run = True
    with pytest.raises(SafeFailure) as caught:
        await asyncio.wait_for(service.run(), 2)
    assert "SYNTHETIC_PRIVATE" not in str(caught.value)
    assert not provider.calls and not service.accepting
    assert (
        service.worker is not None
        and service.worker.runner is not None
        and service.worker.runner.done()
    )
    assert all(task.done() for task in service.pollers)
    assert service.sender is not None and service.sender.done()


async def test_shutdown_during_batch_releases_unstarted_events_and_revokes_late_callbacks(
    tmp_path: Path,
) -> None:
    provider = FakeProvider([])
    service, sources, _ = make_service(tmp_path, provider, batch_wait=30)
    await service.start()
    assert service.store is not None
    state = service.store
    ingress = service.ingresses["web:mock1"]
    await ingress.accept(VerifiedInbound("1", "prompt", "SYNTHETIC_PENDING"))
    await until(lambda: service.worker is not None and service.worker.batching)
    path = state.db.execute("PRAGMA database_list").fetchone()[2]
    await asyncio.wait_for(service.aclose(), 2)
    assert all(source.closed for source in sources) and not provider.calls
    assert (await ingress.accept(VerifiedInbound("late", "prompt", "synthetic"))).status == "closed"
    db = sqlite3.connect(path)
    try:
        assert db.execute("SELECT status FROM events").fetchone() == ("pending",)
        assert db.execute("SELECT COUNT(*) FROM runs").fetchone() == (0,)
    finally:
        db.close()


async def test_started_foreign_unknown_is_not_replayed_and_notice_returns_original_route(
    tmp_path: Path,
) -> None:
    provider = FakeProvider([])
    first, _, _ = make_service(tmp_path, provider)
    await first.start()
    assert first.store is not None and first.worker is not None
    first.worker.closing = True
    first.worker.wake()
    assert first.worker.runner is not None
    await first.worker.runner
    state = first.store
    route = first.ingresses["web:mock1"].route
    ident = state.admit_routed_event(route, "1", "SYNTHETIC_UNKNOWN", iso_utc(NOW))
    assert ident is not None and state.claim_routed_event() is not None
    run = state.start_run("web", "main", [ident], iso_utc(NOW))
    await first.aclose()
    second, _, senders = make_service(tmp_path, provider)
    await second.start()
    assert second.store is not None
    try:
        await until(lambda: bool(senders[1].sent))
        assert not provider.calls and not senders[0].sent
        assert second.store.db.execute("SELECT status FROM runs WHERE id=?", (run,)).fetchone() == (
            "failed",
        )
        assert second.store.db.execute("SELECT status,payload FROM events").fetchone() == (
            "failed",
            "{}",
        )
        assert all(item.route_id == route.route_id for item in senders[1].sent)
    finally:
        await second.aclose()


async def test_routed_native_ownership_survives_service_restart_without_model_replay(
    tmp_path: Path,
) -> None:
    provider = FakeProvider([[answer("old synthetic")], [answer("new synthetic")]])
    first, _, _ = make_service(tmp_path, provider)
    await first.start()
    assert first.store is not None
    ingress = first.ingresses["web:mock1"]
    await ingress.accept(VerifiedInbound("1", "prompt", "SYNTHETIC_HISTORY"))
    await until(
        lambda: (
            len(provider.calls) == 1 and first.worker is not None and first.worker.active is None
        )
    )
    native = first.store.native_route(ingress.route, "main")
    await first.aclose()
    second, _, _ = make_service(tmp_path, provider)
    await second.start()
    assert second.store is not None
    try:
        assert len(provider.calls) == 1
        assert second.store.native_route(second.ingresses["web:mock1"].route, "main") == native
        await second.ingresses["web:mock1"].accept(
            VerifiedInbound("2", "prompt", "SYNTHETIC_FOLLOWUP")
        )
        await until(
            lambda: (
                len(provider.calls) == 2
                and second.worker is not None
                and second.worker.active is None
            )
        )
        assert "SYNTHETIC_HISTORY" in texts(provider.calls[-1][2])
        assert second.store.current_session is None
    finally:
        await second.aclose()


async def test_shutdown_cancellation_waits_native_settle_after_stopping_sources_and_timer(
    tmp_path: Path,
) -> None:
    provider = BlockingProvider()
    service, sources, _ = make_service(tmp_path, provider)
    await service.start()
    assert service.store is not None
    state = service.store
    path = state.db.execute("PRAGMA database_list").fetchone()[2]
    ingress = service.ingresses["web:mock1"]
    await ingress.accept(VerifiedInbound("1", "prompt", "SYNTHETIC_ACTIVE"))
    await asyncio.wait_for(provider.started.wait(), 2)
    await ingress.accept(VerifiedInbound("2", "prompt", "SYNTHETIC_PENDING"))
    closing = asyncio.create_task(service.aclose())
    try:
        await asyncio.wait_for(provider.cleaning.wait(), 2)
        assert all(source.closed for source in sources)
        assert service.timer_loop is not None and service.timer_loop.stop_event.is_set()
        closing.cancel()
        await asyncio.sleep(0)
        closing.cancel()
        await asyncio.sleep(0)
        assert not closing.done() and state.event_backlog() == 1
        assert state.db.execute("SELECT status FROM events ORDER BY id").fetchall() == [
            ("claimed",),
            ("pending",),
        ]
        provider.release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(closing, 2)
        assert len(provider.calls) == 1
        db = sqlite3.connect(path)
        try:
            assert db.execute("SELECT status FROM events ORDER BY id").fetchall() == [
                ("failed",),
                ("pending",),
            ]
            assert db.execute("SELECT status FROM runs").fetchall() == [("failed",)]
        finally:
            db.close()
    finally:
        provider.release.set()
        await service.aclose()


async def test_stop_receiving_failure_still_drains_every_owner_and_closes_database(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service, sources, _ = make_service(tmp_path, FakeProvider([]))
    await service.start()
    assert service.store is not None
    state = service.store

    async def fail() -> None:
        raise RuntimeError("SYNTHETIC_PRIVATE_CLOSE")

    monkeypatch.setattr(sources[1], "stop_receiving", fail)
    with pytest.raises(SafeFailure) as caught:
        await service.aclose()
    assert "SYNTHETIC_PRIVATE" not in str(caught.value)
    assert (
        service.worker is not None
        and service.worker.runner is not None
        and service.worker.runner.done()
    )
    assert service.sender is not None and service.sender.done()
    with pytest.raises(sqlite3.ProgrammingError):
        state.counts()
