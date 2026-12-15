"""Offline Telegram usage tests with native JSONL fixtures and no paid provider."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Sequence
from dataclasses import replace
from pathlib import Path
from threading import Event
from typing import Any

import pytest

from tau_agent.messages import (
    AssistantMessage,
    TextContent,
    ThinkingContent,
    ToolCall,
    ToolResultMessage,
    Usage,
    UserMessage,
)
from tau_agent.provider_events import AssistantMessageEvent
from tau_agent.session import CompactionEntry, MessageEntry, SessionEntry, entry_to_json_line
from tau_ai.fake import FakeProvider
from tau_coding.session_manager import CodingSessionRecord, SessionManager
from tau_coding.session_usage import SessionUsage
from tau_personal.runtime import usage_commands
from tau_personal.runtime.direct_queries import USAGE_HELP
from tau_personal.runtime.host import HostSettings
from tau_personal.tests.approval_p5_fixture import until
from tau_personal.tests.test_telegram_mcp import _done, _settings, _update
from tau_personal.tests.test_telegram_mcp_commands import _app, _idle, _local, _main, _result

pytestmark = pytest.mark.anyio


def _session(
    settings: HostSettings,
    name: str,
    entries: Sequence[SessionEntry],
    *,
    updated: float = 100,
    cwd: Path | None = None,
) -> CodingSessionRecord:
    manager = SessionManager(settings.tau_paths)
    record = manager.prepare_session(cwd=cwd or settings.cwd, model="fake", session_id=name)
    record.path.write_text("".join(map(entry_to_json_line, entries)), encoding="utf-8")
    return manager.index_session(replace(record, updated_at=updated))


def _reply(usage: Usage, *, ident: str = "assistant", parent: str | None = None) -> MessageEntry:
    return MessageEntry(
        id=ident,
        parent_id=parent,
        timestamp=5,
        message=AssistantMessage(content=[TextContent(text="SYNTHETIC_ASSISTANT")], usage=usage),
    )


async def test_usage_parse_queue_and_no_cold_host(tmp_path: Path) -> None:
    provider = FakeProvider([])
    async with _app(_settings(tmp_path), provider) as app:
        assert app.store is not None and app.worker is not None
        for mid, command in enumerate(("/usage", "/usage 10", "/usage@TEST_BOT 3", "/usage 20"), 1):
            assert "尚无会话记录；未调用模型。" in await _local(app, mid, command)
            row = app.store.db.execute("SELECT kind FROM requests WHERE id=?", (mid,)).fetchone()
            assert row == ("usage",)
        for mid, command in enumerate(
            (
                "/usage 0",
                "/usage 21",
                "/usage abc",
                "/usage 1 2",
                "/usage -1",
                "/usage 01",
                "/usage 9999999999999999",
                "/usage\n5",
                "/usage 5\n",
                "/usage １",
            ),
            5,
        ):
            assert await _local(app, mid, command) == USAGE_HELP
        assert not await _local(app, 20, "/usage@other_bot 3")
        assert app.worker.host is None and not provider.calls


async def test_cold_usage_counts_native_branch_and_filters_newer_hidden_sessions(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = _settings(tmp_path)
    entries: list[SessionEntry] = [
        MessageEntry(id="user", timestamp=1, message=UserMessage(content="SYNTHETIC_USER")),
        MessageEntry(
            id="first",
            parent_id="user",
            timestamp=2,
            message=AssistantMessage(
                content=[
                    TextContent(text="SYNTHETIC_FIRST"),
                    ThinkingContent(thinking="SYNTHETIC_THINKING"),
                    *[
                        ToolCall(
                            id=f"call-{index}", name=name, arguments={"hidden": "SYNTHETIC_ARGS"}
                        )
                        for index, name in enumerate(("mcp", "memory_save", "mcp"))
                    ],
                ],
                stop_reason="toolUse",
                usage=Usage(input=100, output=20, cache_read=100, reasoning=4),
            ),
        ),
        MessageEntry(
            id="result",
            parent_id="first",
            timestamp=2.5,
            message=ToolResultMessage(
                tool_call_id="call-0",
                tool_name="mcp",
                content=[TextContent(text="SYNTHETIC_RESULT")],
            ),
        ),
        CompactionEntry(
            id="summary",
            parent_id="result",
            timestamp=3,
            summary="SYNTHETIC_SUMMARY",
            first_kept_entry_id="first",
            usage=Usage(input=20, output=5, cache_write=20),
        ),
        _reply(Usage(input=99999), ident="other-branch", parent="user"),
        _reply(Usage(input=40, output=7), ident="latest", parent="summary"),
    ]
    record = _session(settings, "visible-session", entries)
    _session(settings, "hidden-session", [_reply(Usage(input=12345))], updated=200)
    elsewhere = tmp_path / "other-workspace"
    elsewhere.mkdir()
    _session(settings, "other-session", [_reply(Usage(input=321))], updated=300, cwd=elsewhere)
    before = record.path.read_bytes()
    provider = FakeProvider([])
    async with _app(settings, provider) as app:
        assert app.store is not None and app.worker is not None
        assert app.store.legacy_session_visible("hidden-session")
        monkeypatch.setattr(
            app.store, "legacy_session_visible", lambda ident: ident != "hidden-session"
        )
        text = await _local(app, 1, "/usage 2")
        assert "会话 visible-｜最近保存" in text
        assert "模型请求/步骤 3｜工具调用 3｜压缩 1" in text
        assert "工具频次：mcp×2, memory_save×1" in text
        assert "Prompt 280：fresh=160 cached=100 cache_write=20" in text
        assert "Output 32｜推理 reasoning=4" in text
        assert "整体 35.7%｜最近一轮 未上报/不适用" in text
        assert "#3 00:00:05 [对话] in=40 cached=0 out=7 hit=未上报/不适用 stop=stop" in text
        assert "#2 00:00:03 [压缩摘要] in=20 cached=0 out=5 hit=0.0% stop=-" in text
        assert "\n#1 " not in text and "SYNTHETIC_" not in text
        full = await _local(app, 2, "/usage")
        assert "#1 00:00:02 [对话] in=100 cached=100 out=20 reason=4 hit=50.0%" in full
        assert "SYNTHETIC_" not in full
        assert "99999" not in text and "12345" not in text
        assert app.worker.host is None and not provider.calls and record.path.read_bytes() == before
        assert app.store.db.execute("SELECT COUNT(*) FROM session_numbers").fetchone() == (0,)


@pytest.mark.parametrize(("cache_read", "rate"), [(0, "未上报/不适用"), (10, "50.0%")])
async def test_usage_cache_rate_and_default_round_limit(
    tmp_path: Path, cache_read: int, rate: str
) -> None:
    settings = _settings(tmp_path)
    entries = [
        _reply(
            Usage(input=10, output=2, cache_read=cache_read),
            ident=f"a{i}",
            parent=f"a{i - 1}" if i else None,
        )
        for i in range(7)
    ]
    _session(settings, "sample", entries)
    async with _app(settings, FakeProvider([])) as app:
        text = await _local(app, 1, "/usage")
        assert f"整体 {rate}｜最近一轮 {rate}" in text
        assert f"hit={rate}" in text and "hit=0.0%" not in text
        assert "最近 5 轮" in text and "\n#3 " in text and "\n#2 " not in text


@pytest.mark.parametrize("case", ["outside", "symlink", "missing", "damaged", "oversize"])
async def test_bad_transcript_fails_closed_without_diagnostics_leak(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    case: str,
) -> None:
    settings = _settings(tmp_path)
    record = _session(settings, "unsafe-example", [_reply(Usage(input=10))])
    private = tmp_path / "SYNTHETIC_PRIVATE.jsonl"
    if case in {"outside", "symlink"}:
        record.path.replace(private)
        if case == "outside":
            SessionManager(settings.tau_paths).index_session(replace(record, path=private))
        else:
            record.path.symlink_to(private)
    elif case == "missing":
        record.path.unlink()
    elif case == "damaged":
        record.path.write_text("{SYNTHETIC_PRIVATE", encoding="utf-8")
    else:
        monkeypatch.setattr(usage_commands, "MAX_USAGE_BYTES", 4)
    provider = FakeProvider([])
    async with _app(settings, provider) as app:
        text = await _local(app, 1, "/usage")
        assert "超过本地统计上限" in text if case == "oversize" else "无法读取会话记录" in text
        assert "SYNTHETIC" not in text and str(tmp_path) not in text and "Prompt" not in text
        assert app.worker is not None and app.worker.host is None and not provider.calls


async def test_usage_during_model_and_cancel_does_not_cancel_local_read(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = _settings(tmp_path)
    blocked, reading, release = asyncio.Event(), Event(), Event()

    class Blocking(FakeProvider):
        def stream_response(self, **kwargs: Any) -> AsyncIterator[AssistantMessageEvent]:
            source = super().stream_response(**kwargs)
            if len(self.calls) == 1:
                return source

            async def stream() -> AsyncIterator[AssistantMessageEvent]:
                blocked.set()
                await asyncio.Event().wait()
                async for item in source:
                    yield item

            return stream()

    original = usage_commands._read_active_usage

    def slow_read(settings: HostSettings, record: CodingSessionRecord) -> SessionUsage:
        reading.set()
        release.wait(timeout=5)
        return original(settings, record)

    monkeypatch.setattr(usage_commands, "_read_active_usage", slow_read)
    provider = Blocking([[_done("initial reply")]])
    async with _app(settings, provider) as app:
        await _main(app, 1, "Open native session")
        assert (
            app.worker is not None and app.worker.host is not None and app.query_worker is not None
        )
        current = app.worker.host.session.session_id
        assert current is not None
        _session(settings, "not-current", [_reply(Usage(input=98765))], updated=10**12)
        await app.handle(_update(2, "Keep model in flight"))
        await asyncio.wait_for(blocked.wait(), 3)
        await app.handle(_update(3, "/usage"))
        try:
            await until(reading.is_set)
            assert app.worker.active is not None and not app.worker.active.done()
            await _main(app, 4, "/cancel")
            assert app.query_worker.active is not None and not app.query_worker.active.done()
        finally:
            release.set()
        await _idle(app)
        output = _result(app, 3)
        assert f"会话 {current[:8]}｜当前活跃" in output and "98765" not in output
        assert len(provider.calls) == 2


async def test_usage_obeys_outbox_backpressure(tmp_path: Path) -> None:
    provider = FakeProvider([])
    async with _app(_settings(tmp_path), provider) as app:
        assert app.sender is not None and app.store is not None and app.worker is not None
        app.sender.cancel()
        await asyncio.gather(app.sender, return_exceptions=True)
        for index in range(32):
            app.store.queue(f"synthetic:{index}", "queued")
        assert "发送积压" in await _local(app, 1, "/usage")
        assert app.worker.host is None and not provider.calls


async def test_usage_recovery_is_not_replayed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = _settings(tmp_path)
    provider = FakeProvider([])
    async with _app(settings, provider) as app:
        assert app.store is not None
        assert app.store.claim(1, "usage", "5") == "new"
        app.store.started(1)
        assert app.store.claim(2, "usage", "5") == "new"

    def forbid(*args: Any, **kwargs: Any) -> None:
        pytest.fail("Recovery must not read sessions")

    monkeypatch.setattr(usage_commands, "_list_records", forbid)
    async with _app(settings, provider) as app:
        for mid in (1, 2):
            assert "未自动重新读取，未调用模型" in await _local(app, mid, "/usage")
        assert app.worker is not None and app.worker.host is None and not provider.calls
