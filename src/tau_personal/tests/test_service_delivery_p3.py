"""Dispatcher known/unknown outcomes, fair namespaces and cancellation settlement."""

import asyncio
from pathlib import Path

import pytest

from tau_ai.fake import FakeProvider
from tau_personal.alwayson.models import SendOutcome
from tau_personal.application.dispatcher import Dispatcher
from tau_personal.runtime.diagnostics import SafeFailure
from tau_personal.tests.service_p3_fixture import make_service

pytestmark = pytest.mark.anyio


@pytest.mark.parametrize(
    ("outcome", "status"),
    [
        (SendOutcome("sent"), "sent"),
        (SendOutcome("refused"), "failed"),
        (SendOutcome("uncertain"), "uncertain"),
        (SendOutcome("retry_after", retry_after=61), "uncertain"),
        (SendOutcome("retry_after", retry_after=True), "uncertain"),
    ],
)
async def test_fixed_outcomes_do_not_regenerate_or_cross_channel(
    tmp_path: Path,
    outcome: SendOutcome,
    status: str,
) -> None:
    provider = FakeProvider([])
    service, _, senders = make_service(tmp_path, provider)
    await service.start()
    assert (
        service.sender is not None and service.store is not None and service.dispatcher is not None
    )
    service.sender.cancel()
    await asyncio.gather(service.sender, return_exceptions=True)
    state = service.store
    try:
        web = service.ingresses["web:mock1"]
        state.queue_routed(web.route, "same", "SYNTHETIC_WEB")
        state.queue("same", "SYNTHETIC_TG")
        senders[1].outcomes.append(outcome)
        assert await service.send_one()
        assert await service.send_one()
        assert state.db.execute(
            "SELECT status FROM outbox WHERE channel_instance='web:mock1'"
        ).fetchone() == (status,)
        assert state.db.execute(
            "SELECT status FROM outbox WHERE channel_instance='telegram:primary'"
        ).fetchone() == ("sent",)
        assert not provider.calls and not await service.send_one()
    finally:
        await service.aclose()


async def test_429_only_retries_three_times_and_unknown_is_never_retried(tmp_path: Path) -> None:
    service, _, senders = make_service(tmp_path, FakeProvider([]))
    await service.start()
    assert (
        service.sender is not None and service.store is not None and service.dispatcher is not None
    )
    service.sender.cancel()
    await asyncio.gather(service.sender, return_exceptions=True)
    state, dispatcher = service.store, service.dispatcher
    now = [0.0]
    dispatcher.clock = lambda: now[0]
    try:
        web = service.ingresses["web:mock1"]
        state.queue_routed(web.route, "rate-limit", "synthetic")
        senders[1].outcomes = [SendOutcome("retry_after", retry_after=5)] * 3
        for index in range(3):
            assert await dispatcher.send_one()
            if index < 2:
                assert not await dispatcher.send_one()
                now[0] += 5
        assert state.db.execute("SELECT status,attempts FROM outbox").fetchone() == ("failed", 3)
        assert len(senders[1].sent) == 3
        assert not await dispatcher.send_one()
    finally:
        await service.aclose()


async def test_cancel_inflight_send_settles_uncertain_before_database_close(tmp_path: Path) -> None:
    service, _, senders = make_service(tmp_path, FakeProvider([]))
    await service.start()
    assert service.store is not None and service.sender is not None
    state = service.store
    web = service.ingresses["web:mock1"]
    senders[1].release = asyncio.Event()
    state.queue_routed(web.route, "inflight", "synthetic")
    await asyncio.wait_for(senders[1].entered.wait(), 2)
    service.sender.cancel()
    await asyncio.gather(service.sender, return_exceptions=True)
    try:
        assert state.db.execute("SELECT status FROM outbox").fetchone() == ("uncertain",)
        assert not await service.send_one() and len(senders[1].sent) == 1
    finally:
        await service.aclose()


@pytest.mark.parametrize("fatal", [False, True])
async def test_sender_failure_is_safe_and_persists_before_supervised_shutdown(
    tmp_path: Path, fatal: bool
) -> None:
    service, _, senders = make_service(tmp_path, FakeProvider([]))
    await service.start()
    assert service.store is not None and service.sender is not None
    state = service.store
    if fatal:
        senders[1].outcomes = [SendOutcome("fatal")]
    else:
        senders[1].fail = True
    state.queue_routed(service.ingresses["web:mock1"].route, "fail", "synthetic")
    try:
        with pytest.raises(SafeFailure) as caught:
            await asyncio.wait_for(service.supervise(), 2)
        assert "SYNTHETIC_PRIVATE" not in str(caught.value)
        assert state.db.execute("SELECT status FROM outbox").fetchone() == (
            "failed" if fatal else "uncertain",
        )
    finally:
        await service.aclose()


async def test_missing_sender_leaves_pending_but_does_not_block_registered_sender(
    tmp_path: Path,
) -> None:
    service, _, senders = make_service(tmp_path, FakeProvider([]))
    await service.start()
    assert service.sender is not None and service.store is not None
    service.sender.cancel()
    await asyncio.gather(service.sender, return_exceptions=True)
    state = service.store
    dispatcher = Dispatcher(state, [senders[0]])
    try:
        state.queue_routed(service.ingresses["web:mock1"].route, "missing", "synthetic web")
        state.queue("available", "synthetic tg")
        assert await dispatcher.send_one()
        assert not await dispatcher.send_one()
        assert state.db.execute(
            "SELECT status FROM outbox WHERE channel_instance='web:mock1'"
        ).fetchone() == ("pending",)
        assert not senders[1].sent and len(senders[0].sent) == 1
    finally:
        await service.aclose()


async def test_concurrent_manual_delivery_and_loop_share_one_claim_lock(tmp_path: Path) -> None:
    service, _, senders = make_service(tmp_path, FakeProvider([]))
    await service.start()
    assert service.store is not None
    try:
        for index in range(10):
            service.store.queue_routed(
                service.ingresses["web:mock1"].route, str(index), "synthetic"
            )
        await asyncio.gather(*(service.send_one() for _ in range(12)))
        assert len(senders[1].sent) == 10
        assert len({item.id for item in senders[1].sent}) == 10
    finally:
        await service.aclose()
