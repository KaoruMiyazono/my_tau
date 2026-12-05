import asyncio

import httpx
import pytest

from tau_agent.messages import AssistantMessage, AssistantMessageDiagnostic
from tau_ai.env import OpenAICompatibleConfig
from tau_ai.openai_compatible import OpenAICompatibleProvider
from tau_personal.application import cli
from tau_personal.application.config import ConfigError, load_config
from tau_personal.channels.telegram.client import TelegramError
from tau_personal.runtime.diagnostics import (
    Diagnostic,
    Reason,
    SafeFailure,
    Stage,
    model_diagnostic,
)
from tau_personal.tests.test_config_cli import config_file
from tau_personal.tests.test_frontend import idle, opened, update


@pytest.mark.parametrize(
    "status,reason",
    [
        (401, Reason.AUTH),
        (403, Reason.PERMISSION),
        (404, Reason.NOT_FOUND),
        (429, Reason.RATE),
        (500, Reason.UPSTREAM),
    ],
)
def test_native_structured_model_http_is_classified_without_body(status, reason):
    msg = AssistantMessage(
        stop_reason="error",
        error_message="SECRET_401_TOKEN_URL",
        diagnostics=[
            AssistantMessageDiagnostic(
                type="provider_error", details={"status_code": status, "body": "SECRET_BODY"}
            )
        ],
    )
    diag = model_diagnostic(msg)
    assert diag.reason == reason and diag.http_status == status
    assert "SECRET" not in diag.status_text()


@pytest.mark.parametrize("status", [True, "401", 401.0, 99, 600, None])
def test_no_prose_or_invalid_status_guessing(status):
    msg = AssistantMessage(
        stop_reason="error",
        error_message="HTTP 403 context length SECRET_TOKEN",
        diagnostics=[
            AssistantMessageDiagnostic(
                type="provider_error",
                details={"status_code": status, "body": '{"code":"context_length_exceeded"}'},
            )
        ],
    )
    diag = model_diagnostic(msg)
    assert diag.reason == Reason.UNKNOWN and diag.http_status is None


def test_known_event_code_and_output_stop_reason_are_preserved():
    msg = AssistantMessage(
        stop_reason="error",
        diagnostics=[
            AssistantMessageDiagnostic(
                type="provider_error",
                details={
                    "status_code": 400,
                    "event": {"error": {"code": "context_length_exceeded", "message": "SECRET"}},
                },
            )
        ],
    )
    assert model_diagnostic(msg).reason == Reason.CONTEXT
    assert model_diagnostic(AssistantMessage(stop_reason="length")).reason == Reason.OUTPUT
    assert model_diagnostic(AssistantMessage(stop_reason="aborted")).reason == Reason.CANCELLED
    with pytest.raises(ValueError):
        Diagnostic(Stage.MODEL, Reason.UNKNOWN, http_status=True)
    with pytest.raises(ValueError):
        Diagnostic(Stage.CONFIG, Reason.INVALID, field="SECRET_UNTRUSTED_FIELD")


@pytest.mark.parametrize(
    "old,new,field,reason",
    [
        ('token = "123:SYNTHETIC_TOKEN"', 'token = ""', "telegram.token", Reason.EMPTY),
        ('name = "fake"', 'name = ""', "model.name", Reason.EMPTY),
        ('api_key = "SYNTHETIC_SECRET"', 'api_key = ""', "model.api_key", Reason.EMPTY),
        (
            "max_output_tokens = 16384",
            "max_output_tokens = 1000000",
            "model.max_output_tokens",
            Reason.BUDGET,
        ),
        (
            "user_id = 9000000007",
            'user_id = "SYNTHETIC_SECRET"',
            "telegram.user_id",
            Reason.INVALID,
        ),
        ('cwd = "work"', 'cwd = "absent"', "runtime.cwd", Reason.INVALID),
        (
            'base_url = "https://model.invalid/v1"',
            'base_url = "https://u:SYNTHETIC_SECRET@model.invalid"',
            "model.base_url",
            Reason.INVALID,
        ),
    ],
)
def test_config_error_reports_only_safe_field_and_label(tmp_path, old, new, field, reason):
    path = config_file(tmp_path)
    path.write_text(path.read_text().replace(old, new))
    with pytest.raises(ConfigError) as caught:
        load_config(path)
    assert caught.value.diagnostic.field == field and caught.value.diagnostic.reason == reason
    assert "SYNTHETIC" not in caught.value.diagnostic.status_text()


def test_cli_blank_token_and_missing_file_are_actionable_without_echo(tmp_path, capsys):
    path = config_file(tmp_path)
    path.write_text(path.read_text().replace('token = "123:SYNTHETIC_TOKEN"', 'token = ""'))
    assert cli.main(["--config", str(path), "--check-config"]) == 1
    output = capsys.readouterr().err
    assert "telegram.token" in output and "必填值为空" in output
    assert "SYNTHETIC" not in output and str(tmp_path) not in output
    assert cli.main(["--config", str(tmp_path / "absent-secret-path"), "--check-config"]) == 1
    assert "文件不可读" in capsys.readouterr().err


def test_cli_renders_diagnostic_not_exception_args(tmp_path, monkeypatch, capsys):
    path = config_file(tmp_path)

    async def failed(config):
        error = SafeFailure(Diagnostic(Stage.WEBHOOK, Reason.WEBHOOK))
        error.args = ("SECRET_RAW_EXCEPTION",)
        raise error

    monkeypatch.setattr(cli, "serve", failed)
    assert cli.main(["--config", str(path), "--allow-host-tools"]) == 1
    output = capsys.readouterr().err
    assert "已有 webhook" in output and "SECRET" not in output


def test_client_initialization_failure_closes_previously_created_client(tmp_path, monkeypatch):
    closed = []

    class Peer:
        def __init__(self, token):
            pass

        async def aclose(self):
            closed.append(True)

    def failed(*args, **kwargs):
        raise ValueError("SECRET_MODEL_CREDENTIAL")

    monkeypatch.setattr(cli, "TelegramClient", Peer)
    monkeypatch.setattr(cli, "OpenAICompatibleProvider", failed)
    with pytest.raises(SafeFailure) as caught:
        asyncio.run(cli.serve(load_config(config_file(tmp_path))))
    assert closed == [True] and caught.value.diagnostic.stage == Stage.INITIALIZE
    assert "SECRET" not in caught.value.diagnostic.status_text()


@pytest.mark.anyio
@pytest.mark.parametrize("network", [False, True])
async def test_actual_native_adapter_error_reaches_worker_and_status(tmp_path, network):
    calls = []

    def handler(request):
        calls.append(request)
        if network:
            raise httpx.ReadTimeout("SECRET_TRANSPORT_DETAILS", request=request)
        return httpx.Response(
            403, json={"error": {"message": "SECRET_UPSTREAM_TOKEN", "code": "private_alias"}}
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = OpenAICompatibleProvider(
            OpenAICompatibleConfig(
                api_key="SYNTHETIC_KEY", base_url="https://model.invalid/v1", max_retries=0
            ),
            client=client,
        )
        app, peer = await opened(tmp_path, provider)
        try:
            await app.handle(update(1, "synthetic"))
            await idle(app)
            diag = app.worker.last_diagnostic
            # Upstream core loses transport type in this error-event shape; do not guess.
            assert diag.reason == (Reason.UNKNOWN if network else Reason.PERMISSION)
            assert len(calls) == 1 and not app.worker.failed
            while await app.send_one():
                pass
            text = "".join(peer.sent) + app.status_text()
            assert "模型调用" in text and "SECRET" not in text and "SYNTHETIC" not in text
            if not network:
                assert "403" in text
        finally:
            await app.aclose()
            await peer.client.aclose()


@pytest.mark.anyio
async def test_close_failure_is_not_misattributed_to_model_or_initialization():
    async def close():
        raise RuntimeError("SECRET_CLOSE_BODY")

    with pytest.raises(SafeFailure) as caught:
        await cli._close_resource(close)
    assert caught.value.diagnostic.stage == Stage.SHUTDOWN
    assert "SECRET" not in caught.value.diagnostic.status_text()


def test_telegram_http_and_api_are_distinct_and_stage_is_not_guessed():
    error = TelegramError(status=200, code=403, stage=Stage.IDENTITY)
    assert error.diagnostic.http_status == 200 and error.diagnostic.api_code == 403
    assert error.diagnostic.reason == Reason.PERMISSION
    assert (
        TelegramError(status=409, code=409, stage=Stage.POLLING).diagnostic.reason
        == Reason.CONFLICT
    )
    assert TelegramError(network=True).diagnostic.reason == Reason.NETWORK
