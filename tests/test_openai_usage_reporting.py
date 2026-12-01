"""Presence metadata travels through the real HTTP/SSE -> neutral message path."""

import json

import httpx
import pytest

from tau_agent.messages import AssistantMessage, UserMessage
from tau_ai import OpenAICompatibleConfig, OpenAICompatibleProvider
from tau_ai.events import AssistantDoneEvent


def _sse(*chunks: dict) -> str:
    return "".join(f"data: {json.dumps(chunk)}\n\n" for chunk in chunks) + "data: [DONE]\n\n"


@pytest.mark.anyio
@pytest.mark.parametrize("location", ["top", "choice"])
@pytest.mark.parametrize(
    "raw,expected",
    [
        (None, (None, False, False, False)),
        ({"prompt_tokens": 100, "completion_tokens": 10}, (100, True, False, False)),
        (
            {
                "prompt_tokens": 100,
                "completion_tokens": 0,
                "prompt_tokens_details": {"cached_tokens": 40, "cache_write_tokens": 10},
            },
            (100, True, True, True),
        ),
        (
            {
                "prompt_tokens": 100,
                "completion_tokens": 0,
                "prompt_tokens_details": {"cached_tokens": 0},
                "prompt_cache_hit_tokens": 16,
            },
            (100, True, True, False),
        ),
        ({"prompt_tokens": 100, "prompt_cache_hit_tokens": 16}, (100, False, True, False)),
        (
            {
                "prompt_tokens": 100,
                "prompt_tokens_details": {"cached_tokens": None},
                "prompt_cache_hit_tokens": 16,
            },
            (100, False, True, False),
        ),
        (
            {
                "prompt_tokens": "100",
                "completion_tokens": True,
                "prompt_tokens_details": {"cached_tokens": "4", "cache_write_tokens": False},
            },
            (None, False, False, False),
        ),
        (
            {
                "prompt_tokens": -1,
                "completion_tokens": -1,
                "prompt_tokens_details": {"cached_tokens": -1, "cache_write_tokens": -1},
            },
            (None, False, False, False),
        ),
        (
            {
                "prompt_tokens": 0,
                "completion_tokens": 0,
                "prompt_tokens_details": {"cached_tokens": 0, "cache_write_tokens": 0},
            },
            (0, True, True, True),
        ),
    ],
)
async def test_chat_usage_presence_is_safe_and_matches_selected_chunk(raw, expected, location):
    choice = {"delta": {"content": "public reply"}, "finish_reason": "stop"}
    chunk = {"choices": [choice]}
    if raw is not None:
        raw = {**raw, "unsafe_debug": "PRIVATE_USAGE_METADATA"}
        (chunk if location == "top" else choice)["usage"] = raw
    requests = []

    def handler(request):
        requests.append(json.loads(request.content))
        return httpx.Response(200, text=_sse(chunk), headers={"content-type": "text/event-stream"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = OpenAICompatibleProvider(
            OpenAICompatibleConfig(
                api_key="PRIVATE_KEY_SENTINEL", base_url="https://example.test/v1"
            ),
            client=client,
        )
        messages = [UserMessage(content="PRIVATE_PROMPT_SENTINEL")]
        events = [
            event
            async for event in provider.stream_response(
                model="gateway-model", system="private system", messages=messages, tools=[]
            )
        ]
        assert isinstance(events[-1], AssistantDoneEvent)
        message = events[-1].message
        total, output, read, write = expected
        assert message.diagnostics is not None
        assert message.diagnostics[0].type == "usage_reporting"
        assert message.diagnostics[0].details == {
            "version": 1,
            "input_tokens": total,
            "output_reported": output,
            "cache_read_reported": read,
            "cache_write_reported": write,
        }
        assert "PRIVATE_USAGE_METADATA" not in message.model_dump_json()
        assert "PRIVATE_KEY_SENTINEL" not in message.model_dump_json()
        assert AssistantMessage.model_validate_json(message.model_dump_json()) == message
        if raw is not None and raw.get("prompt_cache_hit_tokens") == 16:
            assert message.usage.cache_read == (
                0 if raw.get("prompt_tokens_details", {}).get("cached_tokens") == 0 else 16
            )
        # Metadata is storage/observation, never model context or prompt cache input.
        _ = [
            event
            async for event in provider.stream_response(
                model="gateway-model",
                system="private system",
                messages=[*messages, message, UserMessage(content="next")],
                tools=[],
            )
        ]
        assert "usage_reporting" not in json.dumps(requests[-1])
        assert "cache_read_reported" not in json.dumps(requests[-1])


@pytest.mark.anyio
@pytest.mark.parametrize("terminal", ["completed", "incomplete"])
@pytest.mark.parametrize(
    "raw,expected",
    [
        (None, (None, False, False, False)),
        ({"input_tokens": 100, "output_tokens": 2}, (100, True, False, False)),
        (
            {
                "input_tokens": 100,
                "output_tokens": 2,
                "input_tokens_details": {"cached_tokens": 40, "cache_write_tokens": 10},
            },
            (100, True, True, True),
        ),
        (
            {
                "input_tokens": 100,
                "output_tokens": 0,
                "input_tokens_details": {"cached_tokens": 0, "cache_write_tokens": 0},
            },
            (100, True, True, True),
        ),
        ({"input_tokens_details": {"cached_tokens": 40}}, (None, False, True, False)),
        (
            {
                "input_tokens": False,
                "output_tokens": "2",
                "input_tokens_details": {"cached_tokens": -1, "cache_write_tokens": "4"},
            },
            (None, False, False, False),
        ),
    ],
)
async def test_responses_usage_presence(raw, expected, terminal):
    response = {"status": terminal}
    if raw is not None:
        response["usage"] = raw
    if terminal == "incomplete":
        response["incomplete_details"] = {"reason": "max_output_tokens"}

    def handler(request):
        assert request.url.path == "/v1/responses"
        return httpx.Response(
            200,
            text=_sse(
                {"type": "response.output_text.delta", "delta": "public reply"},
                {"type": f"response.{terminal}", "response": response},
            ),
            headers={"content-type": "text/event-stream"},
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = OpenAICompatibleProvider(
            OpenAICompatibleConfig(api_key="test-key", base_url="https://example.test/v1"),
            client=client,
        )
        events = [
            event
            async for event in provider.stream_response(
                model="gpt-5.4", system="system", messages=[UserMessage(content="hello")], tools=[]
            )
        ]
    assert isinstance(events[-1], AssistantDoneEvent)
    total, output, read, write = expected
    assert events[-1].message.diagnostics[0].details == {
        "version": 1,
        "input_tokens": total,
        "output_reported": output,
        "cache_read_reported": read,
        "cache_write_reported": write,
    }
    if read and total == 100:
        usage = events[-1].message.usage
        assert usage.cache_read == raw["input_tokens_details"]["cached_tokens"]
        assert usage.input + usage.cache_read + usage.cache_write == 100


@pytest.mark.anyio
async def test_reporting_follows_last_usage_snapshot_and_top_level_wins_over_choice():
    chunks = [
        {
            "choices": [{"delta": {"content": "hello"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 100, "prompt_cache_hit_tokens": 40},
        },
        {
            "choices": [
                {"delta": {}, "usage": {"prompt_tokens": 200, "prompt_cache_hit_tokens": 80}}
            ],
            "usage": {
                "prompt_tokens": 60,
                "completion_tokens": 2,
                "prompt_tokens_details": {"cached_tokens": 0},
            },
        },
    ]
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda request: httpx.Response(
                200, text=_sse(*chunks), headers={"content-type": "text/event-stream"}
            )
        )
    ) as client:
        provider = OpenAICompatibleProvider(
            OpenAICompatibleConfig(api_key="test-key", base_url="https://example.test/v1"),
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
    final = events[-1].message
    assert final.usage.input == 60 and final.usage.cache_read == 0
    assert final.diagnostics[0].details["input_tokens"] == 60
    assert final.diagnostics[0].details["cache_read_reported"] is True
