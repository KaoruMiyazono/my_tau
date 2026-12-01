"""Cache usage: explicit zeros, unknown old records, weighted partial coverage."""

import json
from pathlib import Path

import httpx
import pytest

from pi_event_helpers import assistant_done, assistant_start
from tau_agent.messages import (
    AssistantMessage,
    AssistantMessageDiagnostic,
    ToolResultMessage,
    Usage,
    UserMessage,
)
from tau_agent.session import JsonlSessionStorage
from tau_ai import FakeProvider, OpenAICompatibleConfig, OpenAICompatibleProvider
from tau_personal import PersonalAgent, PersonalAgentConfig
from tau_personal.channels.telegram.app import TelegramApplication, TelegramSettings
from tau_personal.runtime.context import ContextBudget
from tau_personal.runtime.usage import CacheUsageRecord, collect_cache_usage
from test_telegram_app import FakeTelegram, no_sleep, update, wait_text


def _reported(total=100, output=10, read=None, write=None):
    return AssistantMessage(
        content="PRIVATE_REPLY_MARKER",
        usage=Usage(
            input=max(0, (total or 0) - (read or 0) - (write or 0)),
            output=output or 0,
            cache_read=read or 0,
            cache_write=write or 0,
        ),
        diagnostics=[
            AssistantMessageDiagnostic(
                type="usage_reporting",
                details={
                    "version": 1,
                    "input_tokens": total,
                    "output_reported": output is not None,
                    "cache_read_reported": read is not None,
                    "cache_write_reported": write is not None,
                },
            )
        ],
    )


def test_explicit_zero_is_known_but_default_or_missing_zero_is_unknown():
    known = collect_cache_usage([_reported(output=0, read=0, write=0)])
    assert known.records[-1].cache_read == known.cache_read == 0
    assert known.cache_write == known.hit_rate == 0
    assert known.known_reads == known.known_writes == 1
    assert "命中率 0.0%" in known.status_text() and "输出 0" in known.status_text()

    unknown = collect_cache_usage([_reported(read=None, write=None)])
    assert unknown.records[-1].cache_read is unknown.cache_read is None
    assert unknown.hit_rate is None and unknown.known_reads == 0
    assert "读取 未报告" in unknown.status_text()
    assert "0.0%" not in unknown.status_text()

    old = collect_cache_usage([AssistantMessage(content="old", usage=Usage())])
    assert old.cache_read is old.cache_write is old.hit_rate is None
    assert old.records[-1].source == "legacy"
    assert "读取 未知" in old.status_text() and "零值未知" in old.status_text()


def test_weighted_rate_uses_input_not_output_and_unknown_records_are_excluded():
    messages = [
        _reported(total=100, output=10_000, read=50, write=20),
        _reported(total=900, output=1, read=90),
        _reported(total=10_000, read=None),
        AssistantMessage(content="legacy", usage=Usage(input=80, cache_read=20, output=4)),
    ]
    before = [message.model_dump_json() for message in messages]
    summary = collect_cache_usage(messages)
    assert summary.cache_read == 160  # includes positive evidence from the legacy record
    assert summary.cache_write == 20
    assert summary.known_reads == 3 and summary.known_writes == 1
    assert len(summary.rate_records) == 2
    assert summary.hit_rate == pytest.approx(140 / 1000)  # not mean(50%, 10%), not /output
    assert "14.0%（2/4 条）" in summary.status_text()
    assert summary.records[-1].hit_rate is None  # original input presence is unprovable
    assert "无上报标记，零值未知" in summary.status_text()
    assert [message.model_dump_json() for message in messages] == before


@pytest.mark.parametrize(
    "total,read,write",
    [
        (None, 40, None),
        (0, 0, 0),
        (100, 120, None),
        (100, 80, 30),
    ],
)
def test_missing_zero_or_inconsistent_input_does_not_invent_a_rate(total, read, write):
    summary = collect_cache_usage([_reported(total=total, read=read, write=write)])
    assert summary.hit_rate is None and not summary.rate_records
    assert "不可确认" in summary.status_text() and "100.0%" not in summary.status_text()


@pytest.mark.parametrize(
    "change",
    [
        {"version": 2},
        {"version": True},
        {"input_tokens": -1},
        {"input_tokens": "100"},
        {"cache_read_reported": "true"},
        {"output_reported": None},
    ],
)
def test_unknown_or_malformed_metadata_is_not_truthy_permission_to_count(change):
    message = _reported(read=40)
    message.diagnostics[0].details.update(change)
    summary = collect_cache_usage([message])
    assert summary.records[-1] == CacheUsageRecord()
    assert summary.cache_read is summary.hit_rate is None
    assert "元数据不可确认" in summary.status_text()


def test_duplicate_markers_or_missing_flags_are_unknown_and_nonassistant_messages_are_ignored():
    message = _reported(read=40)
    message.diagnostics *= 2
    assert collect_cache_usage([message]).records[-1] == CacheUsageRecord()
    message = _reported(read=40)
    del message.diagnostics[0].details["cache_write_reported"]
    assert collect_cache_usage([message]).records[-1] == CacheUsageRecord()
    message = _reported(read=40)
    message.usage.cache_read = -1
    assert collect_cache_usage([message]).records[-1] == CacheUsageRecord()
    summary = collect_cache_usage(
        [
            UserMessage(content="PRIVATE_PROMPT_MARKER"),
            ToolResultMessage(tool_call_id="x", tool_name="read", content="PRIVATE_TOOL_MARKER"),
        ]
    )
    assert not summary.records and "尚无助手响应记录" in summary.status_text()


def test_reporting_metadata_does_not_inflate_model_context_estimate_or_expose_content():
    message = _reported(read=40, write=10)
    message.diagnostics.append(
        AssistantMessageDiagnostic(
            type="provider_error",
            details={"secret": "PRIVATE_RAW_ERROR_MARKER", "url": "https://PRIVATE_URL_MARKER"},
        )
    )
    plain = message.model_copy(deep=True, update={"diagnostics": None})
    budget = ContextBudget(20_000, 128)
    assert budget.estimate(system="system", messages=[message], tools=()) == budget.estimate(
        system="system", messages=[plain], tools=()
    )
    text = collect_cache_usage([message]).status_text()
    assert "40.0%" in text
    for secret in ("PRIVATE_REPLY_MARKER", "PRIVATE_RAW_ERROR_MARKER", "PRIVATE_URL_MARKER"):
        assert secret not in text


@pytest.mark.anyio
async def test_legacy_session_load_and_repeated_metrics_do_not_rewrite_old_rows(tmp_path: Path):
    path = tmp_path / "legacy.jsonl"
    config = PersonalAgentConfig(model="fake", cwd=tmp_path)
    provider = FakeProvider(
        [
            [
                assistant_start(),
                assistant_done(
                    AssistantMessage(content="old", usage=Usage(input=100, output=5, cache_read=0))
                ),
            ]
        ]
    )
    original = await PersonalAgent.load(
        config, provider=provider, storage=JsonlSessionStorage(path)
    )
    await original.run("old prompt")
    old_bytes = path.read_bytes()
    restored_provider = FakeProvider([])
    restored = await PersonalAgent.load(
        config, provider=restored_provider, storage=JsonlSessionStorage(path)
    )
    for _ in range(3):
        assert restored.cache_usage.cache_read is None
        assert "读取 未知" in restored.cache_usage.status_text()
    assert path.read_bytes() == old_bytes and not restored_provider.calls


@pytest.mark.anyio
async def test_real_provider_tool_roundtrip_status_and_restore_share_usage_without_replay(
    tmp_path: Path,
):
    (tmp_path / "owned.txt").write_text("PRIVATE_TOOL_MARKER")
    http_calls = []

    def handler(request):
        http_calls.append(json.loads(request.content))
        if len(http_calls) == 1:
            choice = {
                "delta": {
                    "tool_calls": [
                        {
                            "index": 0,
                            "id": "call_1",
                            "type": "function",
                            "function": {
                                "name": "read",
                                "arguments": json.dumps({"path": "owned.txt"}),
                            },
                        }
                    ]
                },
                "finish_reason": "tool_calls",
            }
            raw = {
                "prompt_tokens": 100,
                "completion_tokens": 8,
                "prompt_tokens_details": {"cached_tokens": 40, "cache_write_tokens": 10},
            }
        else:
            assert len(http_calls) == 2  # /status and restore must never issue a third call
            assert "usage_reporting" not in request.content.decode()
            assert "PRIVATE_TOOL_MARKER" in request.content.decode()
            choice = {"delta": {"content": "public reply"}, "finish_reason": "stop"}
            raw = {
                "prompt_tokens": 150,
                "completion_tokens": 6,
                "prompt_tokens_details": {"cached_tokens": 90},
            }
        chunks = [{"choices": [choice]}, {"choices": [], "usage": raw}]
        return httpx.Response(
            200,
            text="".join(f"data: {json.dumps(chunk)}\n\n" for chunk in chunks) + "data: [DONE]\n\n",
            headers={"content-type": "text/event-stream"},
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = OpenAICompatibleProvider(
            OpenAICompatibleConfig(
                api_key="PRIVATE_KEY_MARKER", base_url="https://example.test/v1"
            ),
            client=client,
        )
        peer = FakeTelegram()
        app = TelegramApplication(
            TelegramSettings(
                user_id=7,
                chat_id=7,
                model="gateway-model",
                cwd=tmp_path,
                data_dir=tmp_path / "data",
                context_window_tokens=20_000,
                max_output_tokens=128,
            ),
            client=peer,
            provider=provider,
            clock=lambda: 1000,
            sleep=no_sleep,
        )
        await app.start()
        try:
            await app.handle_update(update(1, "PRIVATE_PROMPT_MARKER"))
            await wait_text(peer, "public reply")
            assert app.agent is not None
            assert any(isinstance(message, ToolResultMessage) for message in app.agent.messages)
            usage = app.agent.cache_usage
            assert len(usage.records) == 2  # two model responses, only one Telegram task
            assert usage.cache_read == 130 and usage.cache_write == 10
            assert usage.hit_rate == pytest.approx(130 / 250)
            assert usage.records[-1].input_tokens == 150
            assert usage.records[-1].output_tokens == 6
            path = tmp_path / "data" / "sessions" / f"{app.session_id}.jsonl"
            before = path.read_bytes()
            await app.handle_update(update(2, "/status"))
            text = await wait_text(peer, "用量/缓存（当前助手响应记录")
            assert "读取 130（2/2 条可判定）" in text
            assert "写入 10（1/2 条可判定）" in text
            assert "52.0%（2/2 条）" in text
            assert "Tau 字符粗估" in text  # C1 and cache remain separate sections
            for secret in (
                "PRIVATE_PROMPT_MARKER",
                "PRIVATE_TOOL_MARKER",
                "PRIVATE_KEY_MARKER",
                str(tmp_path),
            ):
                assert secret not in text
            for _ in range(3):
                assert app.agent.cache_usage == usage
            assert path.read_bytes() == before and len(http_calls) == 2
            restored_provider = FakeProvider([])
            restored = await PersonalAgent.load(
                PersonalAgentConfig(model="gateway-model", cwd=tmp_path),
                provider=restored_provider,
                storage=JsonlSessionStorage(path),
            )
            assert restored.cache_usage == usage
            assert restored.messages == app.agent.messages
            assert path.read_bytes() == before and not restored_provider.calls
            fresh = PersonalAgent(
                PersonalAgentConfig(model="gateway-model", cwd=tmp_path), provider=FakeProvider([])
            )
            assert not fresh.cache_usage.records  # session-local, no shared mutable counter
        finally:
            await app.aclose()


@pytest.mark.anyio
async def test_provider_error_without_usage_is_unknown_not_a_zero_hit():
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda request: httpx.Response(403, json={"error": {"message": "PRIVATE_ERROR_MARKER"}})
        )
    ) as client:
        provider = OpenAICompatibleProvider(
            OpenAICompatibleConfig(
                api_key="PRIVATE_KEY_MARKER", base_url="https://example.test/v1"
            ),
            client=client,
        )
        events = [
            event
            async for event in provider.stream_response(
                model="gateway-model",
                system="system",
                messages=[UserMessage(content="hello")],
                tools=[],
            )
        ]
    summary = collect_cache_usage([events[-1].error])
    assert len(summary.records) == 1
    assert summary.cache_read is summary.cache_write is summary.hit_rate is None
    text = summary.status_text()
    assert "0.0%" not in text
    assert "PRIVATE_ERROR_MARKER" not in text and "PRIVATE_KEY_MARKER" not in text
