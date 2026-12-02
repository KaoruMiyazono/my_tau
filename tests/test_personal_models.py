"""Model information resolution is separate from model requests and session history."""

import asyncio
import json
import time
from dataclasses import replace
from pathlib import Path

import httpx
import pytest

from tau_ai import FakeProvider
from tau_ai.model_catalog import RuntimeModel, RuntimeModelCatalog
from tau_ai.model_limits import RuntimeModelLimits
from tau_ai.openai_model_limits import OpenAICompatibleModelLimitsProvider
from tau_coding.catalog_loader import builtin_catalog
from tau_personal.application.cli import main, run_bot
from tau_personal.application.config import load_config_file, load_environment
from tau_personal.channels.telegram.app import TelegramApplication, TelegramSettings
from tau_personal.runtime.models import (
    ModelBudgetError,
    ModelInfo,
    catalog_model_info,
    discover_model_info,
    public_model_rows,
    token_size,
)
from test_personal_config import _CONTENT, _write
from test_telegram_app import FakeTelegram, no_sleep, update, wait_text
from test_telegram_cli import environment


@pytest.mark.parametrize(
    "endpoint",
    [
        "https://api.openai.com/v1",
        "https://API.OPENAI.COM:443/v1/",
    ],
)
def test_exact_official_binding_reads_the_shared_catalog(endpoint: str) -> None:
    info = catalog_model_info("gpt-4.1", base_url=endpoint)
    provider = next(p for p in builtin_catalog() if p.name == "openai")
    assert info.context_window_tokens == provider.context_windows["gpt-4.1"]
    assert info.max_output_tokens == provider.model_metadata["gpt-4.1"].max_tokens
    assert info.public_model_id == "gpt-4.1" and info.source == "catalog"
    assert info.max_output_source == "catalog"


@pytest.mark.parametrize(
    "endpoint,model",
    [
        ("https://gateway.invalid/v1", "gpt-4.1"),
        ("https://api.openai.com.attacker.invalid/v1", "gpt-4.1"),
        ("https://api.openai.com/v1-extra", "gpt-4.1"),
        ("https://api.openai.com/v1?key=TEST_ONLY_SECRET", "gpt-4.1"),
        ("\nhttps://api.openai.com/v1", "gpt-4.1"),
        ("https://api.openai.com/v1\n", "gpt-4.1"),
        ("https://api.openai.com/v1", "GPT-4.1"),
        ("https://api.openai.com/v1", "gpt-4.1-private-alias"),
        (None, "gpt-4.1"),
    ],
)
def test_no_model_name_only_or_endpoint_prefix_inference(endpoint: str | None, model: str) -> None:
    info = catalog_model_info(model, base_url=endpoint)
    assert info.source == "unknown" and info.context_window_tokens is None
    assert info.public_model_id is None
    assert "TEST_ONLY_SECRET" not in info.status_text(4096)


def test_ambiguous_endpoint_model_binding_is_not_chosen_arbitrarily(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    provider = next(p for p in builtin_catalog() if p.name == "openai")
    monkeypatch.setattr(
        "tau_personal.runtime.models.builtin_catalog",
        lambda: (provider, replace(provider, name="other-public-provider")),
    )
    info = catalog_model_info("gpt-4.1", base_url="https://api.openai.com/v1")
    assert info.source == "unknown" and info.context_window_tokens is None


def test_explicit_catalog_mapping_and_manual_budget_have_distinct_provenance() -> None:
    mapped = catalog_model_info(
        "gpt-4.1", base_url="https://gateway.invalid/v1", catalog_provider="openai"
    )
    assert mapped.source == "catalog_mapping" and mapped.context_window_tokens is not None
    manual = catalog_model_info(
        "gpt-4.1",
        base_url="https://gateway.invalid/v1",
        configured_window=500000,
        catalog_provider="openai",
    )
    assert manual.source == "configured" and manual.context_window_tokens == 500000
    assert "500K" in manual.status_text(4096) and "495904" in manual.status_text(4096)
    assert "不一致" in manual.status_text(4096)
    with pytest.raises(ValueError) as caught:
        catalog_model_info("x", base_url=None, catalog_provider="TEST_ONLY_SECRET")
    assert "TEST_ONLY_SECRET" not in str(caught.value)


class LiveProvider(FakeProvider):
    def __init__(
        self, limits: RuntimeModelLimits | None = None, *, error: Exception | None = None
    ) -> None:
        super().__init__([])
        self.limits = limits
        self.error = error
        self.probes = 0

    async def discover_model_limits(self, model: str) -> RuntimeModelLimits | None:
        self.probes += 1
        if self.error is not None:
            raise self.error
        return self.limits


@pytest.mark.anyio
async def test_live_can_correct_a_catalog_window_that_is_too_small_for_reserve() -> None:
    old = ModelInfo(context_window_tokens=4096, source="catalog", catalog_context_window=4096)
    found = await discover_model_info(
        LiveProvider(RuntimeModelLimits(500000)), "selected", old, enabled=True, output_reserve=4096
    )
    assert found.source == "provider_live" and found.context_window_tokens == 500000
    with pytest.raises(ModelBudgetError):
        await discover_model_info(
            LiveProvider(), "selected", old, enabled=True, output_reserve=4096
        )


@pytest.mark.anyio
async def test_live_precedence_and_provider_headroom_do_not_enable_auto_compaction() -> None:
    static = catalog_model_info("gpt-4.1", base_url="https://api.openai.com/v1")
    provider = LiveProvider(RuntimeModelLimits(500000, 8192, 90, 300000))
    info = await discover_model_info(provider, "gpt-4.1", static, enabled=True, output_reserve=4096)
    assert info.source == "provider_live" and info.context_window_tokens == 450000
    assert info.advertised_context_window == 500000 and info.max_output_source == "provider_live"
    text = info.status_text(4096)
    assert "模型总窗口：500000（500K）" in text and "450000" in text and "445904" in text
    assert provider.probes == 1 and not provider.calls


@pytest.mark.anyio
@pytest.mark.parametrize(
    "mode", ["manual", "disabled", "unsupported", "missing", "failed", "timeout"]
)
async def test_no_discovery_or_nonfatal_fallback_preserves_source(mode: str) -> None:
    static = catalog_model_info(
        "gpt-4.1",
        base_url="https://api.openai.com/v1",
        configured_window=500000 if mode == "manual" else None,
    )
    error = (
        TimeoutError("TEST_ONLY_SECRET")
        if mode == "timeout"
        else RuntimeError("TEST_ONLY_SECRET")
        if mode == "failed"
        else None
    )
    provider = FakeProvider([]) if mode == "unsupported" else LiveProvider(error=error)
    info = await discover_model_info(
        provider, "gpt-4.1", static, enabled=mode != "disabled", output_reserve=4096
    )
    assert (
        info.context_window_tokens == static.context_window_tokens and info.source == static.source
    )
    assert info.discovery == {"missing": "not_advertised"}.get(mode, mode)
    assert "TEST_ONLY_SECRET" not in info.status_text(4096)
    if isinstance(provider, LiveProvider):
        assert provider.probes == (0 if mode in {"manual", "disabled"} else 1)


@pytest.mark.anyio
async def test_account_catalog_interface_uses_only_exact_selected_model_limits() -> None:
    class CatalogProvider(FakeProvider):
        async def discover_models(self) -> RuntimeModelCatalog:
            return RuntimeModelCatalog(
                models=(
                    RuntimeModel(
                        id="selected",
                        name="TEST_ONLY_PRIVATE_ACCOUNT_NAME",
                        limits=RuntimeModelLimits(500000),
                    ),
                )
            )

    provider = CatalogProvider([])
    found = await discover_model_info(
        provider, "selected", ModelInfo(), enabled=True, output_reserve=4096
    )
    assert found.context_window_tokens == 500000 and "PRIVATE" not in found.status_text(4096)
    missing = await discover_model_info(
        provider, "Selected", ModelInfo(), enabled=True, output_reserve=4096
    )
    assert missing.context_window_tokens is None and missing.discovery == "not_advertised"


@pytest.mark.anyio
@pytest.mark.parametrize("limits", [RuntimeModelLimits(4096), RuntimeModelLimits(500000, 2048)])
async def test_valid_server_limit_conflicting_with_reserve_does_not_fall_back_to_larger_catalog(
    limits: RuntimeModelLimits,
) -> None:
    static = catalog_model_info("gpt-4.1", base_url="https://api.openai.com/v1")
    with pytest.raises(ModelBudgetError):
        await discover_model_info(
            LiveProvider(limits), "gpt-4.1", static, enabled=True, output_reserve=4096
        )


@pytest.mark.anyio
@pytest.mark.parametrize(
    "limits",
    [
        RuntimeModelLimits(True),
        RuntimeModelLimits(500000, True),
        RuntimeModelLimits(500000, effective_context_window_percent=True),
    ],
)
async def test_invalid_sdk_limit_numbers_are_not_silently_accepted(
    limits: RuntimeModelLimits,
) -> None:
    result = await discover_model_info(
        LiveProvider(limits), "selected", ModelInfo(), enabled=True, output_reserve=4096
    )
    assert result.source == "unknown" and result.discovery == "failed"


@pytest.mark.anyio
async def test_caller_cancellation_is_not_a_discovery_fallback() -> None:
    entered = asyncio.Event()
    finished = asyncio.Event()

    class SlowProvider(FakeProvider):
        async def discover_model_limits(self, model: str) -> RuntimeModelLimits | None:
            entered.set()
            try:
                await asyncio.Event().wait()
            finally:
                finished.set()
            return None

    task = asyncio.create_task(
        discover_model_info(
            SlowProvider([]), "selected", ModelInfo(), enabled=True, output_reserve=4096
        )
    )
    await entered.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert finished.is_set()


@pytest.mark.anyio
async def test_status_reuses_startup_snapshot_without_agent_load_model_request_or_private_echo(
    tmp_path: Path,
) -> None:
    peer, provider = FakeTelegram(), LiveProvider(RuntimeModelLimits(500000, 8192))
    app = TelegramApplication(
        TelegramSettings(
            user_id=7,
            chat_id=7,
            model="TEST_ONLY_PRIVATE_MODEL",
            cwd=tmp_path,
            data_dir=tmp_path / "state",
            model_base_url="https://private-gateway.invalid/v1",
            discover_limits=True,
        ),
        client=peer,
        provider=provider,
        clock=lambda: 1000,
        sleep=no_sleep,
    )
    await app.start()
    try:
        for message_id in [1, 2]:
            await app.handle_update(update(message_id, "/status"))
            text = await wait_text(peer, "上下文尚未载入")
            assert "500000（500K）" in text and "495904" in text and "Provider 能力声明" in text
            assert (
                "TEST_ONLY" not in text
                and "private-gateway" not in text
                and str(tmp_path) not in text
            )
        assert app.agent is None and not provider.calls and provider.probes == 1
        assert not (tmp_path / "state" / "sessions").exists()
    finally:
        await app.aclose()


@pytest.mark.anyio
async def test_resolved_window_is_used_by_real_worker_preflight_not_only_status(
    tmp_path: Path,
) -> None:
    peer, provider = FakeTelegram(), LiveProvider(RuntimeModelLimits(100))
    app = TelegramApplication(
        TelegramSettings(
            user_id=7,
            chat_id=7,
            model="selected",
            cwd=tmp_path,
            data_dir=tmp_path / "state",
            max_output_tokens=10,
            discover_limits=True,
        ),
        client=peer,
        provider=provider,
        clock=lambda: 1000,
        sleep=no_sleep,
    )
    await app.start()
    try:
        await app.handle_update(update(1, "hello"))
        await wait_text(peer, "上下文估算或字符保护已超限")
        assert app.agent is not None and app.agent.context_usage.context_window_tokens == 100
        assert not provider.calls and provider.probes == 1
    finally:
        await app.aclose()


@pytest.mark.anyio
@pytest.mark.parametrize("webhook", [False, True])
async def test_cli_bootstrap_selects_metadata_adapter_and_enables_configured_probe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, webhook: bool
) -> None:
    probes = []

    def handle(request: httpx.Request) -> httpx.Response:
        probes.append(request.method)
        assert request.url.path == "/v1/models"
        return httpx.Response(200, json={"data": [{"id": "fake", "context_length": 500000}]})

    class Peer(FakeTelegram):
        async def get_me(self):
            assert not probes  # authenticate Telegram before touching the model endpoint
            return await super().get_me()

        async def aclose(self):
            pass

    peer = Peer()
    peer.webhook = webhook
    monkeypatch.setattr("tau_personal.application.cli.TelegramClient", lambda token: peer)

    async def finish(app: TelegramApplication) -> None:
        assert probes == ["GET"]
        await app.handle_update(update(1, "/status", date=int(time.time())))
        assert "500K" in await wait_text(peer, "上下文尚未载入")

    monkeypatch.setattr(TelegramApplication, "run", finish)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        monkeypatch.setattr(
            "tau_personal.application.cli.OpenAICompatibleProvider",
            lambda config: OpenAICompatibleModelLimitsProvider(config, client=client),
        )
        settings = TelegramSettings(
            user_id=7, chat_id=7, model="fake", cwd=tmp_path, data_dir=tmp_path / "data"
        )
        if webhook:
            with pytest.raises(RuntimeError, match="webhook"):
                await run_bot(load_environment(environment()), settings)
        else:
            await run_bot(load_environment(environment()), settings)
        assert probes == ([] if webhook else ["GET"]) and not client.is_closed


def test_config_and_offline_listing_do_not_read_credentials_or_use_network(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def forbidden(*args, **kwargs):
        pytest.fail("offline listing tried to load private configuration")

    monkeypatch.setattr("tau_personal.application.cli.load_config_file", forbidden)
    monkeypatch.setattr("tau_personal.application.cli.load_environment", forbidden)
    assert (
        main(["--list-models", "--provider", "openai", "--config", str(tmp_path / "missing")]) == 0
    )
    rows = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert rows and rows == public_model_rows("openai")
    assert all(row["provider"] == "openai" for row in rows)
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("value", ['"true"', "1", "[]"])
def test_file_discovery_switch_rejects_non_boolean_values(tmp_path: Path, value: str) -> None:
    path = _write(tmp_path, _CONTENT.replace("[model]", f"[model]\ndiscover_limits = {value}"))
    with pytest.raises(ValueError, match="boolean"):
        load_config_file(path)


def test_file_and_environment_capabilities_are_explicit_and_do_not_merge(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TAU_PERSONAL_CATALOG_PROVIDER", "openai")
    monkeypatch.setenv("TAU_PERSONAL_DISCOVER_MODEL_LIMITS", "false")
    config, _, _ = load_config_file(_write(tmp_path))
    assert config.catalog_provider is None and config.discover_limits is True
    content = _CONTENT.replace(
        "[model]", '[model]\ncatalog_provider = "openai"\ndiscover_limits = false'
    )
    config, _, _ = load_config_file(_write(tmp_path, content))
    assert config.catalog_provider == "openai" and config.discover_limits is False
    env = environment() | {
        "TAU_PERSONAL_CATALOG_PROVIDER": "openai",
        "TAU_PERSONAL_DISCOVER_MODEL_LIMITS": "false",
    }
    assert (
        load_environment(env).catalog_provider == "openai"
        and load_environment(env).discover_limits is False
    )
    with pytest.raises(ValueError):
        load_environment(env | {"TAU_PERSONAL_DISCOVER_MODEL_LIMITS": "yes"})


def test_display_uses_exact_decimal_k_m_and_handles_large_local_budgets() -> None:
    assert token_size(500000) == "500000（500K）"
    assert token_size(1047576) == "1047576（1.047576M）"
    assert str(10**400) in token_size(10**400)
