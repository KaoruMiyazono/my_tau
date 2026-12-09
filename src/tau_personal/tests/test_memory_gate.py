"""M3 gate parsing/transport is local-only; auxiliary payload has no conversation."""

import asyncio
import json
from dataclasses import replace

import httpx
import pytest

from tau_agent.messages import AssistantMessage, TextContent, ThinkingContent, ToolCall, Usage
from tau_agent.provider_events import AssistantDoneEvent
from tau_ai import FakeProvider
from tau_ai.openai_compatible import OpenAICompatibleProvider
from tau_personal.application import cli
from tau_personal.application.config import load_config
from tau_personal.runtime.memory_gate import GATE_PROMPT, GateClient, parse_gate
from tau_personal.tests.test_config_cli import config_file
from tau_personal.tests.test_host import done
from tau_personal.tests.test_memory_adapters import memory_settings


@pytest.mark.parametrize(
    "body",
    [
        "no json",
        "{}",
        '{"retrieve":"true","query":"alpha"}',
        '{"retrieve":1,"query":"alpha"}',
        '{"retrieve":true,"query":[]}',
        '{"retrieve":true}',
        '{"retrieve":true,"query":"alpha","unknown":true}',
    ],
)
def test_gate_strict_fail_open(body):
    result = parse_gate(body, "alpha project")
    assert result.retrieve and result.status == "invalid" and result.query == "alpha project"


def test_gate_false_empty_query_and_bounded_reason():
    assert not parse_gate('{"retrieve":false,"query":""}', "2+2").retrieve
    assert parse_gate('prefix {"retrieve":true,"query":""} suffix', "alpha").query == "alpha"
    result = parse_gate('{"retrieve":true,"query":"alpha","reason":"PRIVATE prose"}', "alpha")
    assert result.status == "retrieve" and "PRIVATE" not in repr(result)
    assert "alpha" not in repr(result)


@pytest.mark.anyio
async def test_gate_only_current_input_no_history_tools_or_thinking():
    response = AssistantMessage(
        content=[
            ThinkingContent(thinking="PRIVATE reasoning"),
            TextContent(text='{"retrieve":true,"query":"alpha"}'),
        ],
        usage=Usage(input=21, output=9),
    )
    provider = FakeProvider([[AssistantDoneEvent(reason="stop", message=response)]])
    gate = GateClient(provider, "same-main-model")
    decision = await gate.decide("current alpha question")
    assert (decision.input_tokens, decision.output_tokens) == (21, 9)
    model, system, messages, tools = provider.calls[0]
    assert model == "same-main-model" and system == GATE_PROMPT
    assert len(messages) == 1 and messages[0].text == "current alpha question"
    assert not tools and provider.session_ids == [None]
    assert "PRIVATE" not in repr(decision)


@pytest.mark.anyio
@pytest.mark.parametrize("reason", ["length", "toolUse"])
async def test_gate_rejects_truncation_and_never_executes_tools(reason):
    provider = FakeProvider([[done('{"retrieve":false,"query":""}', reason=reason)]])
    result = await GateClient(provider, "fake").decide("alpha")
    assert result.retrieve and result.status == "invalid"
    calls = FakeProvider(
        [
            [
                done(
                    calls=[ToolCall(id="bad", name="bash", arguments={"command": "forbidden"})],
                    reason="toolUse",
                )
            ]
        ]
    )
    assert (await GateClient(calls, "fake").decide("alpha")).status == "invalid"
    assert not calls.calls[0][3]


class BlockingProvider:
    def __init__(self):
        self.closed = asyncio.Event()

    async def stream_response(self, **kwargs):
        try:
            await asyncio.Event().wait()
            yield done("unreachable")
        finally:
            self.closed.set()


@pytest.mark.anyio
async def test_timeout_closes_stream_no_retry_and_cancel_is_not_fail_open():
    provider = BlockingProvider()
    decision = await GateClient(provider, "fake", timeout=0.01).decide("alpha")
    assert decision.status == "timeout" and decision.retrieve and provider.closed.is_set()
    provider = BlockingProvider()
    operation = asyncio.create_task(GateClient(provider, "fake").decide("alpha"))
    await asyncio.sleep(0)
    operation.cancel()
    with pytest.raises(asyncio.CancelledError):
        await operation
    assert provider.closed.is_set()


@pytest.mark.anyio
async def test_same_main_config_wire_cap_600_no_retry_no_ambient_merge(tmp_path, monkeypatch):
    path = config_file(tmp_path)
    cfg = load_config(path)
    host = memory_settings(tmp_path)
    cfg = replace(cfg, host=replace(host, memory=replace(host.memory, auto_recall=True)))
    captured = []

    def handle(request):
        body = json.loads(request.content)
        captured.append(body)
        assert request.headers["Authorization"] == "Bearer SYNTHETIC_SECRET"
        assert body["model"] == cfg.host.model
        assert body.get("max_completion_tokens", body.get("max_tokens")) == 600
        assert not body.get("tools")
        assert [message["role"] for message in body["messages"]] == ["system", "user"]
        assert body["messages"][1]["content"] == "current alpha"
        packets = [
            {
                "id": "synthetic",
                "model": "fake",
                "choices": [
                    {
                        "index": 0,
                        "delta": {"content": '{"retrieve":true,"query":"alpha"}'},
                        "finish_reason": None,
                    }
                ],
            },
            {
                "id": "synthetic",
                "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 20, "completion_tokens": 8},
            },
        ]
        return httpx.Response(
            200,
            text="".join("data: " + json.dumps(packet) + "\n\n" for packet in packets)
            + "data: [DONE]\n\n",
            headers={"content-type": "text/event-stream"},
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        configurations = []

        def factory(configuration):
            configurations.append(configuration)
            return OpenAICompatibleProvider(configuration, client=client)

        monkeypatch.setattr(cli, "OpenAICompatibleProvider", factory)
        provider = cli.create_gate_provider(cfg)
        assert configurations[0].base_url == cfg.base_url
        assert configurations[0].max_retries == 0 and configurations[0].timeout_seconds == 8
        result = await GateClient(provider, cfg.host.model).decide("current alpha")
        assert result.status == "retrieve" and len(captured) == 1
        await provider.aclose()
        assert cli.create_gate_provider(replace(cfg, host=host)) is None
        assert len(configurations) == 1
