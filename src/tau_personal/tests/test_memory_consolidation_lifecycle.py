"""No phantom settled requests, post-enable recovery and bounded coalescing."""

import asyncio
import sqlite3

import pytest

from tau_agent.messages import AssistantMessage
from tau_agent.provider_events import AssistantErrorEvent
from tau_ai import FakeProvider
from tau_personal.memory import MemoryService
from tau_personal.memory.privacy import sensitive
from tau_personal.tests.test_host import done
from tau_personal.tests.test_memory_consolidation import Picker, drain, enabled, open_host


@pytest.mark.anyio
@pytest.mark.parametrize("reason", ["length", "error"])
async def test_nonstop_reply_does_not_count_as_completed_request(tmp_path, reason):
    cfg = enabled(tmp_path)
    event = (
        done(reason="length")
        if reason == "length"
        else AssistantErrorEvent(
            reason="error",
            error=AssistantMessage(
                content="", stop_reason="error", error_message="synthetic failure"
            ),
        )
    )
    main = FakeProvider([[event], *[[done()] for _ in range(3)]])
    host, aux = await open_host(cfg, main)
    try:
        assert not (await host.execute("prompt", "我偏好 Alpha bad。")).ok
        for index in range(3):
            await host.execute("prompt", f"我偏好 Alpha {index}。")
        assert not aux.calls
        with MemoryService(cfg.memory) as service:
            assert service.stats().consolidation_turns_pending == 3
    finally:
        await host.aclose()
    assert len(aux.calls) == 1
    assert "Alpha bad" not in aux.calls[0][2][0].text


@pytest.mark.anyio
@pytest.mark.parametrize(
    "original",
    ["不要记住我喜欢 Alpha。", "仅本地，我偏好 Alpha。", "Don't save this: I prefer Alpha."],
)
async def test_explicit_opt_out_skips_whole_turn_before_auxiliary(tmp_path, original):
    cfg = enabled(tmp_path)
    host, aux = await open_host(cfg, FakeProvider([[done("我偏好 Alpha。")]]))
    await host.execute("prompt", original)
    await host.aclose()
    assert not aux.calls
    with MemoryService(cfg.memory) as service:
        assert service.stats().consolidation_jobs == 0
        assert not service.facts.list()


@pytest.mark.anyio
async def test_registered_native_complete_intent_recovered_without_startup_model_call(tmp_path):
    cfg = enabled(tmp_path)
    host, aux = await open_host(cfg, FakeProvider([[done()]]))
    owner = host.consolidations[host.session.session_id]
    await owner.admit_turn("我偏好 RECOVERY_MARKER。")
    # Simulates loss of the host completion receipt after native durable settle.
    # No replay: native prompt runs exactly once, then only raw public state is read.
    async for _event in host.session.prompt("我偏好 RECOVERY_MARKER。"):
        pass
    await host.aclose()
    assert not aux.calls
    restored, next_aux = await open_host(cfg, FakeProvider([]))
    try:
        assert not next_aux.calls
        with MemoryService(cfg.memory) as service:
            assert service.stats().consolidation_turns_pending == 1
        await restored.request_consolidation()
        await drain(restored)
        assert len(next_aux.calls) == 1
        assert "RECOVERY_MARKER" in next_aux.calls[0][2][0].text
    finally:
        await restored.aclose()


@pytest.mark.anyio
async def test_recovered_intent_without_native_final_is_excluded_not_replayed(tmp_path):
    cfg = enabled(tmp_path)
    host, _aux = await open_host(cfg, FakeProvider([]))
    await host.consolidations[host.session.session_id].admit_turn("我偏好 NEVER_RUN_MARKER。")
    await host.aclose()
    restored, aux = await open_host(cfg, FakeProvider([]))
    await restored.aclose()
    assert not aux.calls
    with MemoryService(cfg.memory) as service:
        assert service.stats().consolidation_turns_pending == 0
        assert service.stats().batches == 0


@pytest.mark.anyio
async def test_cancelled_auxiliary_job_is_not_replayed_on_force_or_shutdown(tmp_path):
    cfg = enabled(tmp_path)
    release = asyncio.Event()
    host, aux = await open_host(cfg, FakeProvider([[done()]]), Picker(release))
    await host.execute("prompt", "我偏好 Alpha。")
    await host.request_consolidation()
    await asyncio.wait_for(aux.entered.wait(), 3)
    owner = host.consolidations[host.session.session_id]
    task = owner.task
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert aux.closed.is_set()
    assert "blocked" in await host.request_consolidation()
    await host.aclose()
    assert len(aux.calls) == 1
    with sqlite3.connect(cfg.memory.db_path) as conn:
        assert conn.execute("SELECT status FROM consolidation_jobs").fetchone()[0] == "cancelled"
        assert conn.execute("SELECT count(*) FROM processed_entries").fetchone()[0] == 0


@pytest.mark.anyio
async def test_simultaneous_force_requests_keep_one_owned_auxiliary_task(tmp_path):
    cfg = enabled(tmp_path)
    release = asyncio.Event()
    host, aux = await open_host(cfg, FakeProvider([[done()]]), Picker(release))
    try:
        await host.execute("prompt", "我偏好 Alpha。")
        await asyncio.gather(*(host.request_consolidation() for _ in range(8)))
        await asyncio.wait_for(aux.entered.wait(), 3)
        assert len(aux.calls) == 1
        release.set()
        await drain(host)
        assert len(aux.calls) == 1
        with MemoryService(cfg.memory) as service:
            assert service.stats().consolidation_jobs == 1
    finally:
        release.set()
        await host.aclose()


@pytest.mark.anyio
async def test_input_budget_splits_only_at_complete_request_boundaries(tmp_path):
    cfg = enabled(tmp_path)
    host, aux = await open_host(cfg, FakeProvider([[done()] for _ in range(4)]))
    try:
        for index in range(4):
            await host.execute("prompt", f"我偏好 Alpha {index} " + "x" * 9000 + "。")
        await drain(host)
        assert len(aux.calls) == 1
        assert len(aux.calls[0][2][0].text) <= 24000
        with MemoryService(cfg.memory) as service:
            assert service.stats().processed_entries == 4
            assert service.stats().consolidation_turns_pending == 2
    finally:
        await host.aclose()
    assert len(aux.calls) == 2  # Graceful close flushes the remaining bounded chunk.


@pytest.mark.anyio
async def test_force_during_background_preserves_bounded_residual_request(tmp_path):
    cfg = enabled(tmp_path)
    release = asyncio.Event()
    host, aux = await open_host(cfg, FakeProvider([[done()] for _ in range(5)]), Picker(release))
    try:
        for index in range(4):
            await host.execute("prompt", f"我偏好 Alpha {index}。")
        await asyncio.wait_for(aux.entered.wait(), 3)
        await host.execute("prompt", "我偏好 Beta。")
        assert "running" in await host.request_consolidation()
        release.set()
        await drain(host)
        assert len(aux.calls) == 2
        assert "Beta" in aux.calls[1][2][0].text
    finally:
        release.set()
        await host.aclose()


@pytest.mark.anyio
async def test_automatic_episode_cannot_echo_or_resurrect_deleted_fact(tmp_path):
    cfg = enabled(tmp_path)
    with MemoryService(cfg.memory) as service:
        fact = service.facts.add("偏好", "我偏好 Alpha。")
    host, aux = await open_host(cfg, FakeProvider([[done()], [done()]]))
    try:
        await host.execute("prompt", "我偏好 Alpha。")
        await host.request_consolidation()
        await drain(host)
        with MemoryService(cfg.memory) as service:
            assert service.stats().facts == 1 and service.stats().episodes == 0
            service.facts.delete(fact.id, expected_version=1)
        await host.execute("prompt", "我偏好 Alpha。")
        await host.request_consolidation()
        await drain(host)
        with MemoryService(cfg.memory) as service:
            assert not service.facts.list() and not service.episodes.search("")
            assert service.stats().batches == 2
        assert len(aux.calls) == 2
    finally:
        await host.aclose()


@pytest.mark.anyio
async def test_large_settled_backlog_drains_in_bounded_batches_without_new_inputs(tmp_path):
    cfg = enabled(tmp_path)
    release = asyncio.Event()
    host, aux = await open_host(cfg, FakeProvider([[done()] for _ in range(20)]), Picker(release))
    try:
        for index in range(20):
            await host.execute("prompt", f"我偏好 Alpha {index}。")
        await asyncio.wait_for(aux.entered.wait(), 3)
        assert len(aux.calls) == 1
        release.set()
        await drain(host)
        assert len(aux.calls) == 5
        with MemoryService(cfg.memory) as service:
            assert service.stats().consolidation_turns_pending == 0
            assert service.stats().processed_entries == 40
    finally:
        release.set()
        await host.aclose()


def test_email_screening_long_word_without_quadratic_prefix_backtracking():
    assert not sensitive("x" * 100000)
    assert sensitive("email=user@example.test")
    assert sensitive("邮件：用户@example.test")
