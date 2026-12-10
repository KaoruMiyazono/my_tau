"""Neutral Service and actual Native routing acceptance with synthetic providers."""

from __future__ import annotations

import asyncio
import sqlite3
from dataclasses import replace
from datetime import timedelta
from pathlib import Path

import pytest

from tau_agent.messages import AssistantMessage, ToolCall
from tau_agent.provider_events import AssistantDoneEvent
from tau_ai.fake import FakeProvider
from tau_personal.alwayson.models import BindingMismatch, VerifiedInbound
from tau_personal.alwayson.schema import DEFAULT_INSTANCE
from tau_personal.runtime.timers import iso_utc
from tau_personal.runtime.waiting import cancel_waiting, list_waiting
from tau_personal.tests.service_p3_fixture import NOW, answer, make_service, texts, until

pytestmark = pytest.mark.anyio


async def test_one_owner_two_sources_same_external_id_isolation_and_native_binding(
    tmp_path: Path,
) -> None:
    provider = FakeProvider([[answer("TG_RESULT")], [answer("WEB_RESULT")], [answer("TG_NEXT")]])
    service, sources, senders = make_service(tmp_path, provider)
    await service.start()
    assert service.store is not None and service.worker is not None
    state = service.store
    try:
        assert service.worker.store is state and service.timer_loop is not None
        assert service.dispatcher is not None and service.dispatcher.store is state
        tg, web = service.ingresses.values()
        assert (await tg.accept(VerifiedInbound("1", "prompt", "TG_ONLY"))).status == "accepted"
        await until(
            lambda: (
                len(provider.calls) == 1
                and service.worker is not None
                and service.worker.active is None
            )
        )
        assert (await web.accept(VerifiedInbound("1", "prompt", "WEB_ONLY"))).status == "accepted"
        await until(
            lambda: (
                len(provider.calls) == 2
                and service.worker is not None
                and service.worker.active is None
            )
        )
        assert (await web.accept(VerifiedInbound("1", "prompt", "WEB_ONLY"))).status == "duplicate"
        assert (await web.accept(VerifiedInbound("1", "prompt", "CHANGED"))).status == "conflict"
        assert (await tg.accept(VerifiedInbound("2", "prompt", "TG_NEXT"))).status == "accepted"
        await until(
            lambda: (
                len(provider.calls) == 3
                and service.worker is not None
                and service.worker.active is None
            )
        )
        messages = [texts(call[2]) for call in provider.calls]
        assert "TG_ONLY" in messages[0] and "WEB_ONLY" not in messages[0]
        assert "WEB_ONLY" in messages[1] and "TG_ONLY" not in messages[1]
        assert "TG_ONLY" in messages[2] and "WEB_ONLY" not in messages[2]
        tg_id = state.native_route(tg.route, "main")
        web_id = state.native_route(web.route, "main")
        assert tg_id and web_id and tg_id != web_id
        assert not state.legacy_session_visible(web_id)
        assert state.db.execute("SELECT native_session_id FROM runs ORDER BY id").fetchall() == [
            (tg_id,),
            (web_id,),
            (tg_id,),
        ]
        await until(lambda: any("WEB_RESULT" in item.text for item in senders[1].sent))
        assert not any("WEB_RESULT" in item.text for item in senders[0].sent)
        assert not any("TG_RESULT" in item.text for item in senders[1].sent)
        assert not sources[0].received.is_set()  # no competing poller or extra execution owner
    finally:
        await service.aclose()


async def test_mock_source_runs_through_revocable_ingress_and_cursor(tmp_path: Path) -> None:
    provider = FakeProvider([[answer()]])
    service, sources, _ = make_service(tmp_path, provider)
    await service.start()
    assert service.store is not None
    state = service.store
    await service.receive()
    ingress = service.ingresses["web:mock1"]
    try:
        await sources[1].queue.put(VerifiedInbound("event", "prompt", "synthetic"))
        await asyncio.wait_for(sources[1].queue.join(), 2)
        ingress.advance("opaque:1")
        assert ingress.cursor == "opaque:1"
        await until(lambda: len(provider.calls) == 1)
    finally:
        await service.aclose()
    assert all(task.done() for task in service.pollers)
    assert (
        await ingress.accept(VerifiedInbound("late", "prompt", "not admitted"))
    ).status == "closed"
    ingress.advance("late cursor")  # no access to the closed connection
    with pytest.raises(sqlite3.ProgrammingError):
        state.counts()


async def test_conversation_barriers_and_three_second_default_are_preserved(tmp_path: Path) -> None:
    provider = FakeProvider([[answer()], [answer()], [answer()]])
    service, _, _ = make_service(tmp_path, provider, batch_wait=0.03)
    await service.start()
    assert service.worker is not None and service.store is not None
    try:
        tg, web = service.ingresses.values()
        await web.accept(VerifiedInbound("1", "prompt", "WEB_FIRST"))
        await until(lambda: service.worker is not None and service.worker.batching)
        await tg.accept(VerifiedInbound("1", "prompt", "TG_BARRIER"))
        await web.accept(VerifiedInbound("2", "prompt", "WEB_AFTER"))
        await until(lambda: len(provider.calls) == 3)
        inputs = [texts([call[2][-1]]) for call in provider.calls]
        assert inputs == ["WEB_FIRST", "TG_BARRIER", "WEB_AFTER"]
        assert service.store.db.execute("SELECT event_ids FROM runs ORDER BY id").fetchall() == [
            ("[1]",),
            ("[2]",),
            ("[3]",),
        ]
    finally:
        await service.aclose()


async def test_same_route_batch_does_not_gain_human_original_memory_permission(
    tmp_path: Path,
) -> None:
    provider = FakeProvider([[answer()]])
    service, _, _ = make_service(tmp_path, provider, batch_wait=0.03)
    await service.start()
    try:
        ingress = service.ingresses["web:mock1"]
        await ingress.accept(VerifiedInbound("1", "prompt", "WEB_A"))
        await until(lambda: service.worker is not None and service.worker.batching)
        await ingress.accept(VerifiedInbound("2", "prompt", "WEB_B"))
        await until(
            lambda: (
                len(provider.calls) == 1
                and service.worker is not None
                and service.worker.active is None
            )
        )
        assert texts([provider.calls[0][2][-1]]) == "WEB_A\n\nWEB_B"
        assert service.store is not None
        assert service.store.db.execute("SELECT event_ids FROM runs").fetchone() == ("[1,2]",)
        assert not list(tmp_path.rglob("memory.db"))
    finally:
        await service.aclose()


async def test_timer_tool_creates_and_fires_on_original_web_route_and_patrol(
    tmp_path: Path,
) -> None:
    due = iso_utc(NOW + timedelta(minutes=10))
    tool = ToolCall(
        id="synthetic-timer",
        name="schedule_task",
        arguments={
            "when": due,
            "note": "SYNTHETIC_WEB_TIMER",
            "isolated": True,
        },
    )
    provider = FakeProvider(
        [
            [
                AssistantDoneEvent(
                    reason="toolUse",
                    message=AssistantMessage(content=[tool], stop_reason="toolUse"),
                )
            ],
            [answer("scheduled")],
            [answer("WEB_TIMER_RESULT")],
        ]
    )
    service, _, senders = make_service(tmp_path, provider)
    await service.start()
    assert service.store is not None and service.timer_loop is not None
    state, timer_loop = service.store, service.timer_loop
    try:
        ingress = service.ingresses["web:mock1"]
        await ingress.accept(VerifiedInbound("1", "prompt", "synthetic request to schedule"))
        await until(
            lambda: (
                len(provider.calls) == 2
                and service.worker is not None
                and service.worker.active is None
            )
        )
        timer = state.get_timer(1)
        assert timer is not None and timer.route_id == ingress.route.route_id
        assert list_waiting(state) == []
        assert [
            item.id for item in list_waiting(state, route=ingress.route) if item.id.startswith("t")
        ] == ["t1"]
        assert "未取消" in cancel_waiting(state, "t1")
        main_id = state.native_route(ingress.route, "main")
        timer_loop._now = lambda: NOW + timedelta(minutes=10)
        timer_loop.wake()
        await until(
            lambda: (
                len(provider.calls) == 3
                and service.worker is not None
                and service.worker.active is None
            )
        )
        event = state.get_event(2)
        assert (
            event is not None
            and event.route_id == ingress.route.route_id
            and event.source == "timer"
        )
        assert state.native_route(ingress.route, "main") == main_id
        assert state.native_route(ingress.route, "isolated") not in (None, main_id)
        assert state.current_session is None and state.patrol_session is None
        await until(lambda: any("WEB_TIMER_RESULT" in item.text for item in senders[1].sent))
        assert not senders[0].sent
    finally:
        await service.aclose()


async def test_host_cache_is_bounded_and_evicted_native_route_restores_without_replay(
    tmp_path: Path,
) -> None:
    provider = FakeProvider([[answer()] for _ in range(6)])
    service, _, _ = make_service(tmp_path, provider, count=5)
    await service.start()
    assert service.worker is not None and service.store is not None
    try:
        for index, ingress in enumerate(service.ingresses.values(), 1):
            await ingress.accept(VerifiedInbound("1", "prompt", f"SYNTHETIC_ROUTE_{index}"))

            def completed(expected: int = index) -> bool:
                return (
                    len(provider.calls) == expected
                    and service.worker is not None
                    and service.worker.active is None
                )

            await until(completed)
        assert len(service.worker._cached) == 3
        first = service.ingresses[DEFAULT_INSTANCE]
        old_native = service.store.native_route(first.route, "main")
        await first.accept(VerifiedInbound("2", "prompt", "SYNTHETIC_NEXT"))
        await until(
            lambda: (
                len(provider.calls) == 6
                and service.worker is not None
                and service.worker.active is None
            )
        )
        assert service.store.native_route(first.route, "main") == old_native
        assert "SYNTHETIC_ROUTE_1" in texts(provider.calls[-1][2])
        assert "SYNTHETIC_ROUTE_2" not in texts(provider.calls[-1][2])
    finally:
        await service.aclose()


@pytest.mark.parametrize(
    "operation", ["approval", "cancel", "memory", "resume", "new", "unsupported"]
)
async def test_mock_ingress_cannot_inject_local_control_or_approval_events(
    tmp_path: Path, operation: str
) -> None:
    provider = FakeProvider([])
    service, _, _ = make_service(tmp_path, provider)
    await service.start()
    try:
        ingress = service.ingresses["web:mock1"]
        assert (
            await ingress.accept(VerifiedInbound("1", operation, "synthetic"))
        ).status == "rejected"
        assert service.store is not None and service.store.event_backlog() == 0
        assert not provider.calls
    finally:
        await service.aclose()


async def test_ingress_capabilities_and_stale_route_fail_closed(tmp_path: Path) -> None:
    provider = FakeProvider([])
    service, _, _ = make_service(tmp_path, provider)
    await service.start()
    try:
        ingress = service.ingresses["web:mock1"]
        prepared = ingress.prepared
        ingress.prepared = replace(prepared, principal=replace(prepared.principal, private=False))
        assert (
            await ingress.accept(VerifiedInbound("1", "prompt", "synthetic"))
        ).status == "rejected"
        ingress.prepared = prepared
        ingress.route = replace(ingress.route, scope_version=99)
        with pytest.raises(BindingMismatch):
            await ingress.accept(VerifiedInbound("1", "prompt", "synthetic"))
        assert not provider.calls
    finally:
        await service.aclose()
