"""Offline M4 evidence, native ownership, boundaries and auxiliary lifecycle."""

import asyncio
import json
import sqlite3
from dataclasses import replace

import pytest

from tau_agent.messages import AssistantMessage, TextContent, ThinkingContent, ToolCall
from tau_agent.provider_events import AssistantDoneEvent
from tau_ai import FakeProvider
from tau_personal.memory import MemoryService
from tau_personal.memory.guardrails import _words, is_memory_state, is_ops_state, restates
from tau_personal.memory.models import MemoryFailure, Mutation
from tau_personal.runtime.diagnostics import SafeFailure
from tau_personal.runtime.host import CodingSessionHost
from tau_personal.runtime.memory_consolidation import ConsolidationClient, Pack, parse_response
from tau_personal.tests.test_host import done
from tau_personal.tests.test_memory_adapters import memory_settings


def enabled(tmp_path):
    cfg = memory_settings(tmp_path)
    return replace(cfg, memory=replace(cfg.memory, consolidation_enabled=True))


class Picker(FakeProvider):
    def __init__(self, release=None, *, invalid=False):
        super().__init__([])
        self.release = release
        self.entered = asyncio.Event()
        self.closed = asyncio.Event()
        self.invalid = invalid

    def stream_response(self, **kwargs):
        rows = json.loads(kwargs["messages"][0].text)
        facts = [
            {
                "source_id": row["source_id"],
                "subject": "偏好",
                "content": row["text"].splitlines()[0],
                "category": "preference",
            }
            for row in rows
            if row["role"] == "user"
        ]
        value = json.dumps(
            {
                "facts": facts,
                "episode": {"source_id": facts[0]["source_id"], "content": facts[0]["content"]}
                if facts
                else None,
            },
            ensure_ascii=False,
        )
        self._streams.append([done("invalid" if self.invalid else value)])
        base = super().stream_response(**kwargs)

        async def stream():
            self.entered.set()
            try:
                if self.release is not None:
                    await self.release.wait()
                async for event in base:
                    yield event
            finally:
                self.closed.set()

        return stream()


async def open_host(cfg, main, aux=None):
    aux = aux or Picker()
    return await CodingSessionHost.open(
        cfg, main, consolidator=ConsolidationClient(aux, cfg.model), allow_consolidation=True
    ), aux


async def drain(host):
    owner = host.consolidations[host.session.session_id]
    while owner.task is not None:
        await asyncio.wait_for(asyncio.shield(owner.task), 3)
    return owner


@pytest.mark.parametrize(
    "value, expected",
    [
        ("API credit balance $10", True),
        ("HTTP 429 returned an error", True),
        ("我偏好目前余额不足", True),
        ("work-life balance", False),
        ("pays by credit card", False),
    ],
)
def test_operations_guard(value, expected):
    assert is_ops_state({"content": value}) is expected


@pytest.mark.parametrize(
    "value, expected",
    [
        ("no address is stored in memory", True),
        ("记忆库中没有存过地址", True),
        ("Sean has no passport", False),
        ("Sean keeps passwords in a notes app", False),
    ],
)
def test_memory_state_guard(value, expected):
    assert is_memory_state({"content": value}) is expected


def test_numeric_restatement_and_words_guard():
    fact = {"content": "Zep raised a $2.3M pre-seed on 2023-12-27."}
    assert restates(fact, "Zep 2.3M 2023-12-27")
    assert not restates(fact, "Zep 2.3M 2023")
    assert not restates({"content": "Sean decided to price below Mem0"}, "Sean Mem0")
    assert "sean" in _words("Sean’s")
    assert "2023-12-27" in _words("2023-12-27")
    assert restates({"content": "我决定2026年采用蓝图。"}, "先前记录：我决定2026年采用蓝图。")
    assert not restates({"content": "我决定2027年采用蓝图。"}, "先前记录：我决定2026年采用蓝图。")
    assert not restates({"content": "我决定采用蓝图。"}, "我决定采用蓝图。")


@pytest.mark.parametrize(
    "case",
    ["assistant", "substring", "question", "health", "ops", "memory", "restates", "knowledge"],
)
def test_extractive_evidence_and_contamination_filters(case):
    values = {
        "assistant": "我喜欢 Alpha。",
        "substring": "我不喜欢 Alpha。",
        "question": "我喜欢 Alpha 吗？",
        "health": "我喜欢追踪心率 90。",
        "ops": "我喜欢 API credit balance $10",
        "memory": "我喜欢记录记忆库中没有存过地址。",
        "restates": "I prefer Alpha release 2026",
        "knowledge": "Paris is the capital of France.",
    }
    text = values[case]
    pack = Pack(
        "[]", {"u": (text,)}, "I Alpha 2026" if case == "restates" else "", {"u": "2026-02-01"}
    )
    content = "喜欢 Alpha。" if case == "substring" else text
    result = parse_response(
        json.dumps(
            {
                "facts": [
                    {
                        "source_id": "a" if case == "assistant" else "u",
                        "category": "preference",
                        "subject": "p",
                        "content": content,
                    }
                ],
                "episode": None,
            }
        ),
        pack,
    )
    assert result.facts == ()


@pytest.mark.parametrize(
    "value",
    [
        '{"facts":[],"episode":null,"rules":[]}',
        '{"facts":true,"episode":null}',
        'prefix {"facts":[],"episode":null}',
        "{}",
        "[]",
    ],
)
def test_invalid_schema_is_not_an_empty_success(value):
    with pytest.raises(MemoryFailure):
        parse_response(value, Pack("[]", {}, "", {}))


@pytest.mark.anyio
async def test_default_off_and_sdk_permission_before_db_creation(tmp_path):
    cfg = enabled(tmp_path)
    aux = Picker()
    for kwargs in (
        {},
        {"consolidator": ConsolidationClient(aux, cfg.model)},
        {"consolidator": ConsolidationClient(aux, "other"), "allow_consolidation": True},
    ):
        with pytest.raises(SafeFailure):
            await CodingSessionHost.open(cfg, FakeProvider([]), **kwargs)
        assert not cfg.memory.db_path.exists()
    off = replace(cfg, memory=replace(cfg.memory, consolidation_enabled=False))
    host, aux = await open_host(off, FakeProvider([[done()]]), aux)
    await host.execute("prompt", "我偏好 Alpha。")
    await host.aclose()
    assert not aux.calls
    with MemoryService(off.memory) as service:
        assert service.stats().consolidation_jobs == 0
        assert service.stats().sessions == 0


@pytest.mark.anyio
async def test_four_completed_requests_batch_and_no_recall_permission(tmp_path):
    cfg = enabled(tmp_path)
    host, aux = await open_host(cfg, FakeProvider([[done()] for _ in range(4)]))
    try:
        for index in range(3):
            assert (await host.execute("prompt", f"我偏好 Alpha {index}。")).ok
        assert not aux.calls
        await host.execute("prompt", "我偏好 Alpha 3。")
        await drain(host)
        assert len(aux.calls) == 1 and aux.calls[0][0] == cfg.model
        assert aux.calls[0][3] == [] and aux.session_ids == [None]
        assert len(aux.calls[0][2]) == 1
        with MemoryService(cfg.memory) as service:
            stats = service.stats()
            assert (stats.facts, stats.episodes, stats.batches, stats.processed_entries) == (
                4,
                1,
                1,
                8,
            )
            assert stats.consolidation_unresolved == 0
            assert not service.recall.has_eligible()
            assert not service.rules() and not service.proposals()
        assert "我偏好 Alpha" not in host.session.system_prompt
    finally:
        await host.aclose()
    assert len(aux.calls) == 1


@pytest.mark.anyio
async def test_tool_iterations_count_once_and_no_tool_or_thinking_egress(tmp_path):
    cfg = enabled(tmp_path)
    (cfg.cwd / "fixture.txt").write_text("TOOL_ORIGINAL_MARKER", encoding="utf-8")
    message = AssistantMessage(
        content=[
            ThinkingContent(thinking="THINKING_MARKER"),
            TextContent(text="开始处理"),
            ToolCall(id="r", name="read", arguments={"path": "fixture.txt"}),
        ],
        stop_reason="toolUse",
    )
    main = FakeProvider([[AssistantDoneEvent(reason="toolUse", message=message)], [done("完成")]])
    host, aux = await open_host(cfg, main)
    try:
        await host.execute("prompt", "我偏好 Alpha。")
        assert not aux.calls and len(main.calls) == 2
        with MemoryService(cfg.memory) as service:
            assert service.stats().consolidation_turns_pending == 1
        await host.request_consolidation()
        await drain(host)
        wire = aux.calls[0][2][0].text
        assert all(
            value not in wire
            for value in ("TOOL_ORIGINAL_MARKER", "THINKING_MARKER", "fixture.txt", '"arguments"')
        )
    finally:
        await host.aclose()


@pytest.mark.anyio
async def test_opt_in_boundary_does_not_backfill_native_history_or_direct_sdk(tmp_path):
    cfg = enabled(tmp_path)
    off = replace(cfg, memory=replace(cfg.memory, consolidation_enabled=False))
    first = await CodingSessionHost.open(off, FakeProvider([[done()]]))
    await first.execute("prompt", "我偏好 OLD_HISTORY_MARKER。")
    sid = first.session.session_id
    await first.aclose()
    host, aux = await open_host(cfg, FakeProvider([[done()], [done()]]))
    assert host.session.session_id == sid
    try:
        async for _event in host.session.prompt("我偏好 DIRECT_SDK_MARKER。"):
            pass
        await host.execute("prompt", "我偏好 NEW_MARKER。")
        await host.request_consolidation()
        await drain(host)
        wire = aux.calls[0][2][0].text
        assert "NEW_MARKER" in wire
        assert "OLD_HISTORY_MARKER" not in wire and "DIRECT_SDK_MARKER" not in wire
    finally:
        await host.aclose()


@pytest.mark.anyio
async def test_no_new_information_local_empty_commit_without_aux_call(tmp_path):
    cfg = enabled(tmp_path)
    host, aux = await open_host(cfg, FakeProvider([[done()] for _ in range(4)]))
    try:
        for _ in range(4):
            await host.execute("prompt", "你好。")
        await drain(host)
        assert not aux.calls
        with MemoryService(cfg.memory) as service:
            assert service.stats().batches == 1 and service.stats().processed_entries == 8
            assert service.stats().consolidation_requests == 0
    finally:
        await host.aclose()


@pytest.mark.anyio
async def test_invalid_started_job_blocks_restart_and_manual_force_without_replay(tmp_path):
    cfg = enabled(tmp_path)
    host, aux = await open_host(cfg, FakeProvider([[done()]]), Picker(invalid=True))
    await host.execute("prompt", "我偏好 Alpha。")
    await host.request_consolidation()
    await drain(host)
    assert len(aux.calls) == 1
    with MemoryService(cfg.memory) as service:
        assert service.stats().batches == 0
        assert service.stats().consolidation_unresolved == 1
    await host.aclose()
    restored, next_aux = await open_host(cfg, FakeProvider([]))
    await restored.request_consolidation()
    await restored.aclose()
    assert not next_aux.calls
    with sqlite3.connect(cfg.memory.db_path) as conn:
        assert conn.execute("SELECT status FROM consolidation_jobs").fetchone()[0] == "invalid"


@pytest.mark.anyio
async def test_background_does_not_hold_session_owner_and_delete_conflicts(tmp_path):
    cfg = enabled(tmp_path)
    release = asyncio.Event()
    host, aux = await open_host(cfg, FakeProvider([[done()] for _ in range(5)]), Picker(release))
    try:
        for index in range(4):
            await host.execute("prompt", f"我偏好 Alpha {index}。")
        await asyncio.wait_for(aux.entered.wait(), 3)
        # A new native request and independent DB governance both work during I/O.
        await asyncio.wait_for(host.execute("prompt", "我偏好 Beta。"), 3)
        with MemoryService(cfg.memory) as service:
            fact = service.facts.add("manual", "manual record")
            service.mutate(Mutation("delete", id=fact.id, version=1))
        release.set()
        await drain(host)
        assert len(aux.calls) == 1
        with MemoryService(cfg.memory) as service:
            assert not service.facts.list() and service.stats().batches == 0
            assert service.stats().consolidation_unresolved == 1
    finally:
        release.set()
        await host.aclose()


@pytest.mark.anyio
async def test_shutdown_drains_even_repeated_cancellation(tmp_path):
    cfg = enabled(tmp_path)
    release = asyncio.Event()
    host, aux = await open_host(cfg, FakeProvider([[done()]]), Picker(release))
    await host.execute("prompt", "我偏好 Alpha。")
    closing = asyncio.create_task(host.aclose())
    await asyncio.wait_for(aux.entered.wait(), 3)
    closing.cancel()
    await asyncio.sleep(0)
    closing.cancel()
    assert not aux.closed.is_set()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await closing
    assert aux.closed.is_set() and host.memory.closed
    with MemoryService(cfg.memory) as service:
        assert service.stats().batches == 1
