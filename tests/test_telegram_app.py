import asyncio
import json
from collections.abc import Sequence
from pathlib import Path

import httpx
import pytest

from pi_event_helpers import assistant_done, assistant_start, tool_call_end
from tau_agent.events import AgentEvent, ToolExecutionStartEvent
from tau_agent.messages import AssistantMessage, ToolCall
from tau_agent.session import JsonlSessionStorage, MessageEntry, SessionEntry
from tau_agent.types import JSONValue
from tau_ai import FakeProvider
from tau_ai.env import OpenAICompatibleConfig
from tau_ai.openai_compatible import OpenAICompatibleProvider
from tau_personal.channels.telegram.app import TelegramApplication, TelegramSettings
from tau_personal.channels.telegram.client import BotIdentity, TelegramClient, TelegramError
from tau_personal.channels.telegram.state import SendAttempt


def update(
    message_id: int,
    text: str = "hello",
    *,
    sender: int = 7,
    chat: int = 7,
    private: bool = True,
    date: int = 1000,
) -> dict[str, JSONValue]:
    return {
        "update_id": message_id,
        "message": {
            "message_id": message_id,
            "date": date,
            "from": {"id": sender, "is_bot": False},
            "chat": {"id": chat, "type": "private" if private else "group"},
            "text": text,
        },
    }


class FakeTelegram:
    def __init__(self) -> None:
        self.sent: list[str] = []
        self.notifications: asyncio.Queue[str] = asyncio.Queue()
        self.offsets: list[int | None] = []
        self.batches: list[list[dict[str, JSONValue]] | TelegramError] = []
        self.webhook = False
        self.send_errors: list[TelegramError] = []

    async def get_me(self) -> BotIdentity:
        return BotIdentity(123, "tau_test_bot")

    async def webhook_active(self) -> bool:
        return self.webhook

    async def get_updates(
        self, *, offset: int | None, timeout: int = 25
    ) -> list[dict[str, JSONValue]]:
        self.offsets.append(offset)
        if self.batches:
            batch = self.batches.pop(0)
            if isinstance(batch, TelegramError):
                raise batch
            return batch
        await asyncio.Event().wait()
        return []

    async def send_message(self, chat_id: int, text: str) -> int:
        assert chat_id == 7
        if self.send_errors:
            raise self.send_errors.pop(0)
        self.sent.append(text)
        self.notifications.put_nowait(text)
        return len(self.sent)


async def no_sleep(seconds: float) -> None:
    await asyncio.sleep(0)


async def wait_text(client: FakeTelegram, fragment: str) -> str:
    async def wait() -> str:
        while True:
            text = await client.notifications.get()
            if fragment in text:
                return text

    return await asyncio.wait_for(wait(), timeout=5)


def make_app(tmp_path: Path, client: FakeTelegram, provider: FakeProvider) -> TelegramApplication:
    return TelegramApplication(
        TelegramSettings(
            user_id=7, chat_id=7, model="fake", cwd=tmp_path, data_dir=tmp_path / "data"
        ),
        client=client,
        provider=provider,
        clock=lambda: 1000,
        sleep=no_sleep,
    )


@pytest.mark.anyio
async def test_unauthorized_group_old_and_edited_messages_never_open_session(
    tmp_path: Path,
) -> None:
    client, provider = FakeTelegram(), FakeProvider([])
    app = make_app(tmp_path, client, provider)
    await app.start()
    try:
        for item in [
            update(1, sender=99),
            update(2, chat=99),
            update(3, private=False),
            update(4, date=999),
            {"update_id": 5, "edited_message": update(5)["message"]},
        ]:
            await app.handle_update(item)
        assert not provider.calls
        assert not (tmp_path / "data" / "sessions").exists()
        assert not client.sent
    finally:
        await app.aclose()


@pytest.mark.anyio
async def test_prompt_reply_and_duplicate_do_not_rerun_model(tmp_path: Path) -> None:
    client = FakeTelegram()
    provider = FakeProvider(
        [[assistant_start(), assistant_done(AssistantMessage(content="read Harness first"))]]
    )
    app = make_app(tmp_path, client, provider)
    await app.start()
    try:
        await app.handle_update(update(1))
        assert "read Harness first" in await wait_text(client, "read Harness first")
        await app.handle_update(update(1))
        assert len(provider.calls) == 1
        assert app.failure is None
        assert app.session_id is not None
    finally:
        await app.aclose()
    restarted_provider = FakeProvider([])
    restarted = make_app(tmp_path, client, restarted_provider)
    await restarted.start()
    try:
        await restarted.handle_update(update(1))
        assert not restarted_provider.calls
    finally:
        await restarted.aclose()


@pytest.mark.anyio
async def test_commands_do_not_leak_into_model_and_new_is_idempotent(tmp_path: Path) -> None:
    client, provider = FakeTelegram(), FakeProvider([])
    app = make_app(tmp_path, client, provider)
    await app.start()
    try:
        await app.handle_update(update(1, "/start"))
        await wait_text(client, "/new")
        assert app.session_id is None and not provider.calls
        await app.handle_update(update(2, "/new@OtherBot"))
        assert app.session_id is None
        await app.handle_update(update(3, "/login"))
        await wait_text(client, "不支持")
        await app.handle_update(update(4, "/new@tau_test_bot"))
        await wait_text(client, "已新建")
        first = app.session_id
        await app.handle_update(update(4, "/new@tau_test_bot"))
        assert app.session_id == first
        await app.handle_update(update(5, "/new"))
        await wait_text(client, "已新建")
        assert app.session_id != first
        assert len(list((tmp_path / "data" / "sessions").glob("*.jsonl"))) == 2
        await app.handle_update(update(6, "/status"))
        await wait_text(client, "发送")
        assert not provider.calls
    finally:
        await app.aclose()


@pytest.mark.anyio
async def test_rate_limit_is_retried_but_ambiguous_send_never_retries_model(tmp_path: Path) -> None:
    client = FakeTelegram()
    client.send_errors = [TelegramError("sendMessage", code=429, retry_after=1, uncertain=False)]
    provider = FakeProvider(
        [[assistant_start(), assistant_done(AssistantMessage(content="answer"))]]
    )
    app = make_app(tmp_path, client, provider)
    await app.start()
    try:
        await app.handle_update(update(1))
        await wait_text(client, "answer")
        assert len(provider.calls) == 1
        client.send_errors = [TelegramError("sendMessage", uncertain=True)]
        await app.handle_update(update(2, "/help"))
        # Wait for a subsequent successful status reply, not wall-clock sleeps.
        await app.handle_update(update(3, "/status"))
        await wait_text(client, "发送")
        await app.handle_update(update(2, "/help"))
        assert len(provider.calls) == 1
        assert app.failure is None
    finally:
        await app.aclose()


@pytest.mark.anyio
async def test_polling_advances_only_after_handling_and_retries_safe_poll_errors(
    tmp_path: Path,
) -> None:
    client = FakeTelegram()
    client.batches = [
        TelegramError("getUpdates", code=429, retry_after=1, uncertain=False),
        [update(2, sender=99)],
        [update(3)],
    ]
    provider = FakeProvider(
        [[assistant_start(), assistant_done(AssistantMessage(content="poll answer"))]]
    )
    app = make_app(tmp_path, client, provider)
    task = asyncio.create_task(app.run())
    await wait_text(client, "poll answer")
    assert client.offsets[:4] == [None, None, 3, 4]
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, timeout=5)
    assert len(provider.calls) == 1


@pytest.mark.anyio
async def test_active_webhook_is_not_deleted_or_replaced(tmp_path: Path) -> None:
    client = FakeTelegram()
    client.webhook = True
    provider = FakeProvider([])
    app = make_app(tmp_path, client, provider)
    with pytest.raises(RuntimeError, match="webhook"):
        await app.start()
    await app.aclose()
    assert not provider.calls
    assert not (tmp_path / "data").exists()


@pytest.mark.anyio
async def test_cancel_and_new_wait_for_old_agent_cleanup(tmp_path: Path) -> None:
    client = FakeTelegram()
    call = ToolCall(id="read", name="read", arguments={"path": "unused"})
    provider = FakeProvider(
        [
            [
                assistant_start(),
                tool_call_end(call),
                assistant_done(AssistantMessage(content=[call])),
            ],
            [assistant_start(), assistant_done(AssistantMessage(content="new answer"))],
        ]
    )
    app = make_app(tmp_path, client, provider)
    await app.start()
    started, cleaning, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    try:
        # Initialize one worker without running the model.
        await app.handle_update(update(1, "/new"))
        assert app.agent is not None

        async def block(event: AgentEvent) -> None:
            if isinstance(event, ToolExecutionStartEvent):
                started.set()
                try:
                    await asyncio.Event().wait()
                finally:
                    cleaning.set()
                    await release.wait()

        app.agent.subscribe(block)
        await app.handle_update(update(2))
        await asyncio.wait_for(started.wait(), timeout=5)
        old = app.session_id
        await app.handle_update(update(3, "/cancel"))
        await asyncio.wait_for(cleaning.wait(), timeout=5)
        changing = asyncio.create_task(app.handle_update(update(4, "/new")))
        await asyncio.sleep(0)
        assert app.session_id == old
        release.set()
        await asyncio.wait_for(changing, timeout=5)
        assert app.session_id != old
        await app.handle_update(update(5, "new question"))
        await wait_text(client, "new answer")
    finally:
        release.set()
        await app.aclose()


@pytest.mark.anyio
async def test_unknown_delivery_after_server_acceptance_is_not_resent_on_restart(
    tmp_path: Path,
) -> None:
    client = FakeTelegram()
    original = client.send_message
    attempted = asyncio.Event()
    attempts = 0

    async def lost_ack(chat_id: int, text: str) -> int:
        nonlocal attempts
        if text == "uncertain answer":
            attempts += 1
            attempted.set()
            raise TelegramError("sendMessage", uncertain=True)
        return await original(chat_id, text)

    client.send_message = lost_ack  # type: ignore[method-assign]
    provider = FakeProvider(
        [[assistant_start(), assistant_done(AssistantMessage(content="uncertain answer"))]]
    )
    app = make_app(tmp_path, client, provider)
    await app.start()
    await app.handle_update(update(1))
    await asyncio.wait_for(attempted.wait(), timeout=5)
    await app.aclose()
    assert len(provider.calls) == attempts == 1
    fresh_provider = FakeProvider([])
    restarted = make_app(tmp_path, client, fresh_provider)
    await restarted.start()
    try:
        await restarted.handle_update(update(1))
        await restarted.handle_update(update(2, "/status"))
        status = await wait_text(client, "发送")
        assert "失败或未确认 1" in status
        assert attempts == 1 and not fresh_provider.calls
    finally:
        await restarted.aclose()


@pytest.mark.anyio
async def test_interrupted_new_command_never_switches_session_twice(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client, provider = FakeTelegram(), FakeProvider([])
    app = make_app(tmp_path, client, provider)
    await app.start()

    async def crash_before_completion(*args: object) -> None:
        raise OSError("simulate crash after session switch")

    monkeypatch.setattr(app.state, "finish", crash_before_completion)
    with pytest.raises(OSError):
        await app.handle_update(update(1, "/new"))
    first = app.session_id
    assert first is not None
    await app.aclose()
    restarted = make_app(tmp_path, client, FakeProvider([]))
    await restarted.start()
    try:
        await restarted.handle_update(update(1, "/new"))
        await wait_text(client, "未自动重跑")
        assert restarted.session_id is None  # no new worker or session was opened
        assert len(list((tmp_path / "data" / "sessions").glob("*.jsonl"))) == 1
        assert not provider.calls
    finally:
        await restarted.aclose()


@pytest.mark.anyio
async def test_send_commit_failure_stops_runtime_without_reexecuting_model(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = FakeTelegram()
    client.batches = [[update(1)]]
    provider = FakeProvider(
        [[assistant_start(), assistant_done(AssistantMessage(content="answer"))]]
    )
    app = make_app(tmp_path, client, provider)
    await app.start()
    original = app.state.sent

    async def fail_final(attempt: SendAttempt, telegram_id: int) -> None:
        if attempt.key.endswith(":final"):
            raise OSError("outbox receipt write failed")
        await original(attempt, telegram_id)

    monkeypatch.setattr(app.state, "sent", fail_final)
    with pytest.raises(RuntimeError, match="frontend stopped"):
        await asyncio.wait_for(app.run(), timeout=5)
    assert isinstance(app.failure, OSError)
    assert len(provider.calls) == 1
    assert "answer" in client.sent
    restarted_provider = FakeProvider([])
    restarted = make_app(tmp_path, client, restarted_provider)
    await restarted.start()
    try:
        await restarted.handle_update(update(1))
        assert restarted.state.failed_count == 1
        assert not restarted_provider.calls
    finally:
        await restarted.aclose()


@pytest.mark.anyio
async def test_outbound_backpressure_bounds_replies_but_does_not_block_new_control(
    tmp_path: Path,
) -> None:
    client = FakeTelegram()
    original = client.send_message
    sending, release = asyncio.Event(), asyncio.Event()

    async def blocked_send(chat_id: int, text: str) -> int:
        sending.set()
        await release.wait()
        return await original(chat_id, text)

    client.send_message = blocked_send  # type: ignore[method-assign]
    provider = FakeProvider([])
    app = make_app(tmp_path, client, provider)
    await app.start()
    try:
        await app.handle_update(update(1, "/help"))
        await asyncio.wait_for(sending.wait(), timeout=5)
        for mid in range(2, 60):
            await app.handle_update(update(mid, "/help"))
        assert app.state.pending_count <= 33
        await app.handle_update(update(60, "/new"))
        assert app.session_id is not None
        assert app.state.pending_count <= 33
        assert not provider.calls
    finally:
        release.set()
        await app.aclose()


@pytest.mark.anyio
async def test_session_flush_error_reaches_bot_as_safe_failure_without_stopping_poll_frontend(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    original = JsonlSessionStorage.append_batch
    fail = True

    async def broken(self: JsonlSessionStorage, entries: Sequence[SessionEntry]) -> None:
        if (
            fail
            and self.path.parent.name == "sessions"
            and any(isinstance(entry, MessageEntry) for entry in entries)
        ):
            raise OSError("PRIVATE session disk error")
        await original(self, entries)

    monkeypatch.setattr(JsonlSessionStorage, "append_batch", broken)
    client = FakeTelegram()
    provider = FakeProvider(
        [[assistant_start(), assistant_done(AssistantMessage(content="recovered answer"))]]
    )
    app = make_app(tmp_path, client, provider)
    await app.start()
    try:
        await app.handle_update(update(1))
        await wait_text(client, "会话保存失败")
        assert app.failure is None and not provider.calls
        assert not any("PRIVATE" in text for text in client.sent)
        await app.handle_update(update(2))
        await wait_text(client, "会话保存失败")
        assert app.failure is None and not provider.calls
        fail = False
        await app.handle_update(update(3, "new request"))
        await wait_text(client, "recovered answer")
        assert len(provider.calls) == 1 and app.failure is None
    finally:
        await app.aclose()


@pytest.mark.anyio
async def test_end_to_end_with_real_adapters_and_mock_http_streams(tmp_path: Path) -> None:
    model_requests: list[httpx.Request] = []
    delivered = asyncio.Event()
    telegram_calls: list[httpx.Request] = []
    sent: list[str] = []
    polls = 0

    def model_handler(request: httpx.Request) -> httpx.Response:
        model_requests.append(request)
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            text=(
                'data: {"choices":[{"delta":{"content":"offline HTTP answer"},'
                '"finish_reason":"stop"}]}\n\ndata: [DONE]\n\n'
            ),
        )

    async def telegram_handler(request: httpx.Request) -> httpx.Response:
        nonlocal polls
        telegram_calls.append(request)
        method = request.url.path.rsplit("/", 1)[-1]
        if method == "getMe":
            result: JSONValue = {"id": 123, "is_bot": True, "username": "tau_test_bot"}
        elif method == "getWebhookInfo":
            result = {"url": ""}
        elif method == "getUpdates":
            polls += 1
            if polls > 1:
                await asyncio.Event().wait()
            result = [update(1)]
        elif method == "sendMessage":
            payload = json.loads(request.content)
            sent.append(payload["text"])
            assert payload["chat_id"] == 7 and "parse_mode" not in payload
            if payload["text"] == "offline HTTP answer":
                delivered.set()
            result = {"message_id": len(sent)}
        else:
            pytest.fail(f"Unexpected method: {method}")
        return httpx.Response(200, json={"ok": True, "result": result})

    async with (
        httpx.AsyncClient(transport=httpx.MockTransport(model_handler)) as model_http,
        httpx.AsyncClient(transport=httpx.MockTransport(telegram_handler)) as telegram_http,
    ):
        provider = OpenAICompatibleProvider(
            OpenAICompatibleConfig(
                api_key="TEST_ONLY_KEY", base_url="https://model.invalid/v1", max_retries=0
            ),
            client=model_http,
        )
        app = TelegramApplication(
            TelegramSettings(
                user_id=7, chat_id=7, model="fake", cwd=tmp_path, data_dir=tmp_path / "data"
            ),
            client=TelegramClient("123:TEST_ONLY_TOKEN", client=telegram_http),
            provider=provider,
            clock=lambda: 1000,
            sleep=no_sleep,
        )
        running = asyncio.create_task(app.run())
        await asyncio.wait_for(delivered.wait(), timeout=5)
        running.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(running, timeout=5)
    assert len(model_requests) == 1
    payload = json.loads(model_requests[0].content)
    assert [tool["function"]["name"] for tool in payload["tools"]] == [
        "read",
        "write",
        "edit",
        "bash",
    ]
    assert all(request.url.host == "api.telegram.org" for request in telegram_calls)
    assert "offline HTTP answer" in sent


@pytest.mark.anyio
async def test_poll_conflict_is_fatal_not_an_infinite_retry(tmp_path: Path) -> None:
    client = FakeTelegram()
    client.batches = [TelegramError("getUpdates", code=409, uncertain=False)]
    provider = FakeProvider([])
    app = make_app(tmp_path, client, provider)
    with pytest.raises(RuntimeError, match="frontend stopped"):
        await asyncio.wait_for(app.run(), timeout=5)
    assert isinstance(app.failure, TelegramError)
    assert client.offsets == [None]
    assert not provider.calls
