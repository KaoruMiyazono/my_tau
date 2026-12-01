"""D1: correlate failures without disclosing raw provider/tool/transport content."""

import asyncio
import json
from pathlib import Path

import httpx
import pytest

from tau_agent.events import ToolExecutionStartEvent
from tau_agent.messages import AssistantMessage, AssistantMessageDiagnostic
from tau_agent.session import InMemorySessionStorage
from tau_ai import FakeProvider, OpenAICompatibleConfig, OpenAICompatibleProvider
from tau_personal.application.cli import _safe_failure
from tau_personal.channels.telegram.app import TelegramApplication, TelegramSettings
from tau_personal.channels.telegram.client import TelegramClient, TelegramError
from tau_personal.runtime.diagnostics import (
    DiagnosticError,
    RequestDiagnostic,
    model_diagnostic,
    recovered_diagnostic,
)
from tau_personal.runtime.diagnostics import (
    FailureCategory as Category,
)
from tau_personal.runtime.diagnostics import (
    FailureStage as Stage,
)
from tau_personal.runtime.requests import OutcomeStatus, RequestIdentity
from test_personal_worker import (
    BrokenHistory,
    BrokenReceipts,
    _reply,
    _request,
    _tool,
    _wait,
    _worker,
)
from test_telegram_app import FakeTelegram, no_sleep, update, wait_text

IDENTITY = RequestIdentity("telegram:123", "telegram:123:7", "message:1")
SECRET = "PRIVATE_ERROR_KEY_URL_PROMPT_SENTINEL"


def _application(tmp_path, peer, provider):
    return TelegramApplication(
        TelegramSettings(
            user_id=7, chat_id=7, model="gateway-model", cwd=tmp_path, data_dir=tmp_path / "data"
        ),
        client=peer,
        provider=provider,
        clock=lambda: 1000,
        sleep=no_sleep,
    )


async def _until(predicate):
    async def wait():
        while not predicate():
            await asyncio.sleep(0)

    await asyncio.wait_for(wait(), 5)


@pytest.mark.parametrize(
    "code,category",
    [
        (401, Category.AUTHENTICATION),
        (403, Category.PERMISSION),
        (429, Category.RATE_LIMIT),
        (500, Category.UPSTREAM),
        (True, Category.UNKNOWN),
        ("403", Category.UNKNOWN),
        (200, Category.UNKNOWN),
        (999, Category.UNKNOWN),
        (None, Category.UNKNOWN),
    ],
)
def test_only_structured_valid_http_codes_are_used(code, category):
    message = AssistantMessage(
        content=SECRET,
        error_message=f"HTTP 403 {SECRET}",
        diagnostics=[
            AssistantMessageDiagnostic(
                type="provider_error",
                details={
                    "status_code": code,
                    "body": SECRET,
                    "url": SECRET,
                },
            )
        ],
    )
    diagnostic = model_diagnostic(IDENTITY.token, message)
    assert diagnostic.category == category
    assert diagnostic.request_id == IDENTITY.token
    assert SECRET not in diagnostic.status_text()
    assert IDENTITY.token == RequestIdentity("telegram:123", "telegram:123:7", "message:1").token
    assert IDENTITY.token != RequestIdentity("telegram:123", "telegram:123:7", "message:2").token


@pytest.mark.parametrize(
    "kwargs",
    [
        {"request_id": SECRET},
        {"stage": SECRET},
        {"category": SECRET},
        {"http_status": True},
        {"http_status": 99},
        {"api_code": 200},
        {"api_code": True},
        {"api_code": 600},
        {"http_status": "403"},
        {"terminal": "false"},
        {"uncertain_delivery": "false"},
    ],
)
def test_diagnostic_values_are_bounded_and_whitelisted(kwargs):
    values = {"request_id": IDENTITY.token, "stage": Stage.MODEL, "category": Category.UNKNOWN}
    values.update(kwargs)
    with pytest.raises(ValueError):
        RequestDiagnostic(**values)


@pytest.mark.anyio
@pytest.mark.parametrize(
    "code,error_code,category",
    [
        (401, None, Category.AUTHENTICATION),
        (403, None, Category.PERMISSION),
        (429, None, Category.RATE_LIMIT),
        (503, None, Category.UPSTREAM),
        (400, "context_length_exceeded", Category.CONTEXT_LIMIT),
        (400, "context_window_exceeded", Category.CONTEXT_LIMIT),
        (400, None, Category.UPSTREAM),
    ],
)
async def test_http_failures_reach_worker_outbox_and_status_without_retries_or_secrets(
    tmp_path: Path,
    code,
    error_code,
    category,
):
    calls = []

    def handler(request):
        calls.append(request)
        return httpx.Response(
            code,
            json={
                "error": {
                    "code": error_code,
                    "message": f"HTTP 403 context_length_exceeded {SECRET}",
                }
            },
        )

    peer = FakeTelegram()
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = OpenAICompatibleProvider(
            OpenAICompatibleConfig(
                api_key=SECRET,
                base_url="https://model.invalid/v1",
                max_retries=0,
            ),
            client=client,
        )
        app = _application(tmp_path, peer, provider)
        await app.start()
        try:
            await app.handle_update(update(1, SECRET))
            failure = await wait_text(peer, "请求编号：")
            diagnostic = app._worker.last_diagnostic
            assert diagnostic.category == category and diagnostic.http_status == code
            assert diagnostic.request_id == IDENTITY.token
            assert str(code) in failure and SECRET not in failure
            path = tmp_path / "data" / "sessions" / f"{app.session_id}.jsonl"
            history = path.read_bytes()
            await app.handle_update(update(2, "/status"))
            status = await wait_text(peer, "最近执行诊断")
            assert IDENTITY.token in status and SECRET not in status
            assert len(calls) == 1 and path.read_bytes() == history
            # Private session may contain original errors; newly rendered diagnostic
            # and the status-only request ledger must not duplicate those secrets.
            ledger = app._store.request_storage("telegram:123:7").path.read_text()
            platform = (tmp_path / "data" / "telegram" / "123.jsonl").read_text()
            assert SECRET not in ledger and SECRET not in platform
            assert '"version":1' in ledger.replace(" ", "")
            assert '"diagnostic"' not in ledger
        finally:
            await app.aclose()
        before = (tmp_path / "data" / "telegram" / "123.jsonl").read_bytes()
        replay = _application(tmp_path, FakeTelegram(), FakeProvider([]))
        await replay.start()
        try:
            assert replay.agent is None
            assert (tmp_path / "data" / "telegram" / "123.jsonl").read_bytes() == before
            await replay.handle_update(update(1, SECRET))
            assert replay.agent is None  # no automatic execution/delivery of duplicate input
        finally:
            await replay.aclose()


@pytest.mark.anyio
@pytest.mark.parametrize("mode", ["length", "network"])
async def test_output_truncation_and_network_are_distinct(tmp_path: Path, mode):
    def handler(request):
        if mode == "network":
            raise httpx.ReadTimeout(SECRET, request=request)
        frame = {"choices": [{"delta": {"content": SECRET}, "finish_reason": "length"}]}
        return httpx.Response(
            200,
            text=f"data: {json.dumps(frame)}\n\ndata: [DONE]\n\n",
            headers={"content-type": "text/event-stream"},
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = OpenAICompatibleProvider(
            OpenAICompatibleConfig(
                api_key="fake",
                base_url="https://model.invalid/v1",
                max_retries=0,
            ),
            client=client,
        )
        peer = FakeTelegram()
        app = _application(tmp_path, peer, provider)
        await app.start()
        try:
            await app.handle_update(update(1))
            text = await wait_text(peer, "请求编号：")
            expected = Category.OUTPUT_LIMIT if mode == "length" else Category.NETWORK
            assert app._worker.last_diagnostic.category == expected
            assert SECRET not in text
        finally:
            await app.aclose()


@pytest.mark.anyio
async def test_storage_context_tool_and_timeout_keep_existing_execution_semantics(tmp_path: Path):
    history = BrokenHistory()
    provider = FakeProvider([_reply("ok")])
    _, worker = await _worker(tmp_path, provider, session_storage=history)
    history.fail = True
    async with worker:
        outcome = await _wait((await worker.submit(_request("1"))).ticket)
        assert outcome.status == OutcomeStatus.STORAGE_ERROR
        assert outcome.diagnostic.stage == Stage.STORAGE
        assert outcome.diagnostic.category == Category.STORAGE and not provider.calls
        duplicate = await _wait((await worker.submit(_request("1"))).ticket)
        assert duplicate.diagnostic == outcome.diagnostic
    _, limited = await _worker(tmp_path, FakeProvider([]), context_limit=1)
    async with limited:
        outcome = await _wait((await limited.submit(_request("1"))).ticket)
        assert outcome.status == OutcomeStatus.CONTEXT_LIMIT
        assert outcome.diagnostic.category == Category.CONTEXT_LIMIT
    _, tools = await _worker(tmp_path, FakeProvider([_tool(), _reply("recovered")]))
    async with tools:
        outcome = await _wait((await tools.submit(_request("1"))).ticket)
        assert outcome.status == OutcomeStatus.SUCCEEDED and outcome.reply == "recovered"
        assert outcome.diagnostic is None  # a recoverable tool error is not task failure
        assert tools.last_diagnostic.stage == Stage.TOOL
        assert tools.last_diagnostic.category == Category.TOOL
        assert tools.last_diagnostic.terminal is False
    agent, timed = await _worker(tmp_path, FakeProvider([_tool()]), timeout=0.02)

    async def hang(event):
        if isinstance(event, ToolExecutionStartEvent):
            await asyncio.Event().wait()

    agent.subscribe(hang)
    async with timed:
        outcome = await _wait((await timed.submit(_request("1"))).ticket)
        assert outcome.status == OutcomeStatus.TIMEOUT
        assert outcome.diagnostic.stage == Stage.TOOL
        assert outcome.diagnostic.category == Category.TIMEOUT


@pytest.mark.anyio
async def test_recovered_duplicates_use_same_id_but_do_not_invent_http_details(tmp_path: Path):
    receipts = InMemorySessionStorage()
    provider = FakeProvider([_reply("")])  # no final text -> model_error
    agent, worker = await _worker(tmp_path, provider, receipts=receipts)
    async with worker:
        outcome = await _wait((await worker.submit(_request("1"))).ticket)
    from tau_personal.runtime.worker import ConversationWorker

    restarted = await ConversationWorker.load(
        agent, conversation_key="chat", receipt_storage=receipts
    )
    async with restarted:
        duplicate = await _wait((await restarted.submit(_request("1"))).ticket)
        assert duplicate.diagnostic.request_id == outcome.diagnostic.request_id
        assert duplicate.diagnostic.http_status is None
        assert duplicate.diagnostic.category == Category.UNKNOWN
        assert len(provider.calls) == 1
    assert recovered_diagnostic(IDENTITY.token, "succeeded") is None


@pytest.mark.anyio
@pytest.mark.parametrize("kind", ["lost_ack", "rate_limit", "forbidden"])
async def test_delivery_diagnostics_do_not_rerun_model_and_restart_preserves_unknowns(
    tmp_path: Path, kind
):
    peer = FakeTelegram()
    if kind == "lost_ack":
        peer.send_errors = [TelegramError("sendMessage", kind="network", uncertain=True)]
    elif kind == "rate_limit":
        peer.send_errors = [
            TelegramError("sendMessage", code=429, retry_after=1, uncertain=False) for _ in range(3)
        ]
    else:
        peer.send_errors = [TelegramError("sendMessage", code=403, uncertain=False)]
    provider = FakeProvider([])
    app = _application(tmp_path, peer, provider)
    await app.start()
    try:
        await app.handle_update(update(1, "/help"))
        await _until(lambda: app.state.failed_count == 1)
        text = app._diagnostic_status()
        assert IDENTITY.token in text and "Telegram 发送" in text
        assert app.agent is None and not provider.calls
        assert not peer.send_errors  # 429 is still bounded to the original three attempts
        if kind == "forbidden":
            await _until(lambda: app.failure is not None)
            with pytest.raises(DiagnosticError) as exc:
                await app.run()
            assert "403" in _safe_failure(exc.value) and IDENTITY.token in _safe_failure(exc.value)
        else:
            await app.handle_update(update(2, "/status"))
            text = await wait_text(peer, "最近投递诊断")
            assert IDENTITY.token in text
    finally:
        await app.aclose()
    restored = _application(tmp_path, FakeTelegram(), FakeProvider([]))
    await restored.start()
    try:
        text = restored._diagnostic_status()
        assert IDENTITY.token in text and "HTTP：未报告/不可确认" in text
        assert ("送达结果未确认" in text) is (kind == "lost_ack")
        assert restored.agent is None
    finally:
        await restored.aclose()


@pytest.mark.anyio
async def test_later_poll_failure_is_not_misattributed_to_old_delivery(tmp_path: Path):
    peer = FakeTelegram()
    peer.send_errors = [TelegramError("sendMessage", kind="network")]
    app = _application(tmp_path, peer, FakeProvider([]))
    await app.start()
    await app.handle_update(update(1, "/help"))
    await _until(lambda: app.state.failed_count == 1)
    peer.batches = [TelegramError("getUpdates", code=409)]
    try:
        with pytest.raises(RuntimeError) as exc:
            await app.run()
        safe = _safe_failure(exc.value)
        assert "409" in safe and IDENTITY.token not in safe
    finally:
        await app.aclose()


@pytest.mark.anyio
async def test_real_telegram_transport_marks_network_but_never_exposes_token_or_body():
    def handler(request):
        raise httpx.ReadTimeout(SECRET, request=request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        client = TelegramClient("123:TEST_ONLY_TOKEN", client=http)
        with pytest.raises(TelegramError) as exc:
            await client.send_message(7, "hello")
        assert exc.value.kind == "network" and exc.value.uncertain is True
        assert SECRET not in str(exc.value) and "TEST_ONLY_TOKEN" not in str(exc.value)


@pytest.mark.anyio
@pytest.mark.parametrize("event_type", ["response.failed", "error"])
async def test_responses_stream_context_codes_are_normalized_below_frontend(event_type):
    error = {"code": "context_length_exceeded", "message": SECRET}
    frame = {"type": event_type}
    frame["response" if event_type == "response.failed" else "error"] = (
        {"error": error} if event_type == "response.failed" else error
    )
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda request: httpx.Response(
                200,
                text=f"data: {json.dumps(frame)}\n\n",
                headers={"content-type": "text/event-stream"},
            )
        )
    ) as client:
        provider = OpenAICompatibleProvider(
            OpenAICompatibleConfig(
                api_key="fake",
                base_url="https://model.invalid/v1",
                max_retries=0,
            ),
            client=client,
        )
        events = [
            event
            async for event in provider.stream_response(
                model="gpt-5.4",
                system="system",
                messages=[],
                tools=[],
            )
        ]
    diagnostic = model_diagnostic(IDENTITY.token, events[-1].error)
    assert diagnostic.category == Category.CONTEXT_LIMIT and diagnostic.http_status is None
    assert SECRET not in diagnostic.status_text()


@pytest.mark.anyio
@pytest.mark.parametrize("phase", ["started", "finished"])
async def test_unsafe_ledger_commit_is_diagnosed_without_changing_unknown_execution_outcome(
    tmp_path: Path, phase
):
    receipts = BrokenReceipts()
    provider = FakeProvider([_reply("done")])
    _, worker = await _worker(tmp_path, provider, receipts=receipts)
    receipts.fail_phase = phase
    async with worker:
        outcome = await _wait((await worker.submit(_request("1"))).ticket)
        expected = OutcomeStatus.NOT_RUN if phase == "started" else OutcomeStatus.INTERRUPTED
        assert outcome.status == expected
        assert outcome.diagnostic.stage == Stage.STORAGE
        assert outcome.diagnostic.category == Category.STORAGE
        assert len(provider.calls) == (0 if phase == "started" else 1)
        assert worker.failure is not None


@pytest.mark.anyio
async def test_outbox_commit_failure_has_safe_cli_request_diagnostic(tmp_path: Path, monkeypatch):
    from tau_personal.persistence.session import SessionPersistenceError

    provider = FakeProvider([_reply("done")])
    app = _application(tmp_path, FakeTelegram(), provider)
    await app.start()

    async def broken_finish(*args, **kwargs):
        raise SessionPersistenceError(SECRET)

    monkeypatch.setattr(app.state, "finish", broken_finish)
    try:
        await app.handle_update(update(1))
        await _until(lambda: app.failure is not None)
        safe = _safe_failure(app.failure)
        assert IDENTITY.token in safe and "状态读取/保存" in safe
        assert SECRET not in safe and len(provider.calls) == 1
        assert app.last_diagnostic.category == Category.STORAGE
    finally:
        await app.aclose()


@pytest.mark.anyio
async def test_telegram_api_error_code_is_not_mislabeled_as_http_status(tmp_path: Path):
    def handler(request):
        method = request.url.path.rsplit("/", 1)[-1]
        if method == "getMe":
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "result": {
                        "id": 123,
                        "is_bot": True,
                        "username": "offline_test_bot",
                    },
                },
            )
        if method == "getWebhookInfo":
            return httpx.Response(200, json={"ok": True, "result": {"url": ""}})
        assert method == "sendMessage"
        return httpx.Response(200, json={"ok": False, "error_code": 403, "description": SECRET})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        client = TelegramClient("123:TEST_ONLY_TOKEN", client=http)
        app = _application(tmp_path, client, FakeProvider([]))
        await app.start()
        try:
            await app.handle_update(update(1, "/help"))
            await _until(lambda: app.state.failed_count == 1)
            text = app._diagnostic_status()
            assert "HTTP：200" in text and "API 错误码：403" in text
            assert "HTTP：403" not in text and SECRET not in text
            assert app._last_delivery_diagnostic.category == Category.PERMISSION
        finally:
            await app.aclose()
