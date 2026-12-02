"""No real HTTP or credentials: optional metadata adapter and its exact wire boundary."""

import asyncio
from dataclasses import replace

import httpx
import pytest

from tau_ai.env import OpenAICompatibleConfig, RuntimeProviderAuth
from tau_ai.model_limits import ModelLimitsDiscoveryError, ModelLimitsProvider
from tau_ai.openai_compatible import OpenAICompatibleProvider
from tau_ai.openai_model_limits import OpenAICompatibleModelLimitsProvider

CONFIG = OpenAICompatibleConfig(api_key="TEST_ONLY_SECRET", base_url="https://private.invalid/v1")


def test_existing_generation_adapter_does_not_suddenly_opt_into_discovery() -> None:
    assert not isinstance(OpenAICompatibleProvider(CONFIG), ModelLimitsProvider)


@pytest.mark.anyio
@pytest.mark.parametrize("field", ["context_window", "context_length", "max_model_len"])
async def test_explicit_token_fields_and_smallest_serving_route_limit(field: str) -> None:
    calls = []

    def handle(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        assert request.method == "GET" and request.url.path == "/v1/models"
        assert request.headers["Authorization"] == "Bearer TEST_ONLY_SECRET"
        return httpx.Response(
            200,
            json={
                "data": [
                    {"id": "other", "context_length": 2_000_000},
                    {
                        "id": "chosen",
                        field: 1_000_000,
                        "max_output_tokens": 16384,
                        "top_provider": {"context_length": 500_000, "max_completion_tokens": 8192},
                    },
                ]
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        provider = OpenAICompatibleModelLimitsProvider(CONFIG, client=client)
        limits = await provider.discover_model_limits("chosen")
        assert limits is not None and limits.context_window == 500_000
        assert limits.max_output_tokens == 8192 and len(calls) == 1
        await provider.aclose()
        assert not client.is_closed  # borrowed ownership unchanged


@pytest.mark.anyio
@pytest.mark.parametrize(
    "row",
    [
        {"id": "chosen", "max_tokens": 500000},
        {"id": "chosen", "max_input_tokens": 500000},
        {"id": "chosen", "context_length": "500K"},
        {"id": "chosen", "context_length": True},
        {"id": "chosen", "context_length": 500000.0},
        {"id": "chosen", "context_length": 0},
        {"id": "chosen", "context_length": -1},
        {"id": "chosen", "context_length": 10**15},
        {"id": "CHOSEN", "context_length": 500000},
        {"id": "chosen-latest", "context_length": 500000},
    ],
)
async def test_no_guessing_from_ambiguous_fields_or_model_names(row: dict) -> None:
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _: httpx.Response(200, json={"data": [row]}))
    ) as client:
        provider = OpenAICompatibleModelLimitsProvider(CONFIG, client=client)
        assert await provider.discover_model_limits("chosen") is None


@pytest.mark.anyio
@pytest.mark.parametrize(
    "payload",
    [
        [],
        {},
        {"data": {}},
        {
            "data": [
                {"id": "chosen", "context_length": 10000},
                {"id": "chosen", "context_length": 20000},
            ]
        },
    ],
)
async def test_invalid_shape_or_duplicate_model_ids_fail_safely(payload: object) -> None:
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _: httpx.Response(200, json=payload))
    ) as client:
        with pytest.raises(ModelLimitsDiscoveryError, match="discovery unavailable") as caught:
            await OpenAICompatibleModelLimitsProvider(CONFIG, client=client).discover_model_limits(
                "chosen"
            )
        assert caught.value.kind == "invalid_response"


@pytest.mark.anyio
@pytest.mark.parametrize("status", [302, 401, 403, 429, 500])
async def test_no_redirect_or_retry_and_no_raw_error_or_endpoint(status: int) -> None:
    calls = []

    def handle(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(
            status,
            headers={"location": "https://elsewhere.invalid/stolen"},
            text="TEST_ONLY_SECRET /private/prompt/path",
        )

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handle), follow_redirects=True
    ) as client:
        provider = OpenAICompatibleModelLimitsProvider(
            replace(CONFIG, max_retries=3), client=client
        )
        with pytest.raises(ModelLimitsDiscoveryError) as caught:
            await provider.discover_model_limits("chosen")
        assert len(calls) == 1 and caught.value.status_code == status
        assert not any(
            word in str(caught.value) for word in ["SECRET", "private", "stolen", "prompt"]
        )


@pytest.mark.anyio
async def test_runtime_auth_surface_and_alias_follow_the_generation_contract() -> None:
    async def auth() -> RuntimeProviderAuth:
        return RuntimeProviderAuth(
            "CURRENT_SECRET",
            base_url="https://active.invalid/v2",
            headers={"authorization": "Custom EXPLICIT_SECRET"},
        )

    def handle(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == "https://active.invalid/v2/models"
        assert request.headers.get_list("authorization") == ["Custom EXPLICIT_SECRET"]
        return httpx.Response(200, json={"data": [{"id": "served", "context_length": 500000}]})

    config = replace(CONFIG, credential_resolver=auth, model_aliases={"friendly": "served"})
    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        result = await OpenAICompatibleModelLimitsProvider(
            config, client=client
        ).discover_model_limits("friendly")
        assert result is not None and result.context_window == 500000


@pytest.mark.anyio
@pytest.mark.parametrize(
    "error,kind", [(httpx.ConnectTimeout, "timeout"), (httpx.ConnectError, "network_error")]
)
async def test_transport_failure_has_a_safe_envelope(error: type[Exception], kind: str) -> None:
    def fail(_: httpx.Request) -> httpx.Response:
        raise error("TEST_ONLY_SECRET https://private.invalid/private-prompt")

    async with httpx.AsyncClient(transport=httpx.MockTransport(fail)) as client:
        with pytest.raises(ModelLimitsDiscoveryError) as caught:
            await OpenAICompatibleModelLimitsProvider(CONFIG, client=client).discover_model_limits(
                "chosen"
            )
        assert caught.value.kind == kind and "SECRET" not in str(caught.value)


@pytest.mark.anyio
async def test_whole_probe_deadline_includes_auth_resolution(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    timeout = asyncio.timeout
    monkeypatch.setattr("tau_ai.openai_model_limits.asyncio.timeout", lambda seconds: timeout(0.01))
    finished = asyncio.Event()

    async def slow_auth() -> RuntimeProviderAuth:
        try:
            await asyncio.Event().wait()
        finally:
            finished.set()
        return RuntimeProviderAuth("UNUSED_SECRET")

    provider = OpenAICompatibleModelLimitsProvider(replace(CONFIG, credential_resolver=slow_auth))
    with pytest.raises(ModelLimitsDiscoveryError) as caught:
        await provider.discover_model_limits("chosen")
    assert caught.value.kind == "timeout" and finished.is_set()
    await provider.aclose()


@pytest.mark.anyio
async def test_oversized_and_non_json_inventories_are_rejected() -> None:
    for content in [b"not json TEST_ONLY_SECRET", b"x" * (8 * 1024 * 1024 + 1)]:
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(
                lambda _, content=content: httpx.Response(200, content=content)
            )
        ) as client:
            with pytest.raises(ModelLimitsDiscoveryError) as caught:
                await OpenAICompatibleModelLimitsProvider(
                    CONFIG, client=client
                ).discover_model_limits("chosen")
            assert caught.value.kind == "invalid_response" and "SECRET" not in str(caught.value)
