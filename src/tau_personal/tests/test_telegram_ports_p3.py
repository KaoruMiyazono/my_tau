"""Telegram protocol boundaries with MockTransport only, no real credentials/network."""

from __future__ import annotations

import ast
import asyncio
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx
import pytest

from tau_ai.fake import FakeProvider
from tau_personal.alwayson.models import Delivery, SendOutcome
from tau_personal.channels.telegram.app import Application
from tau_personal.channels.telegram.client import TelegramClient, TelegramError
from tau_personal.channels.telegram.sender import TelegramSender
from tau_personal.channels.telegram.source import TelegramSource
from tau_personal.runtime.diagnostics import SafeFailure
from tau_personal.runtime.host import HostSettings


def message(text: str = "synthetic") -> dict[str, Any]:
    return {
        "message_id": 1,
        "date": 1000,
        "from": {"id": 7, "is_bot": False},
        "chat": {"id": 7, "type": "private"},
        "text": text,
    }


@pytest.fixture
async def synthetic_client() -> AsyncIterator[httpx.AsyncClient]:
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _: httpx.Response(500))
    ) as client:
        yield client


@pytest.mark.anyio
@pytest.mark.parametrize(
    "change",
    [
        {"from": {"id": 8, "is_bot": False}},
        {"from": {"id": 7, "is_bot": True}},
        {"from": {"id": True, "is_bot": False}},
        {"chat": {"id": 7, "type": "group"}},
        {"chat": {"id": True, "type": "private"}},
        {"date": 999},
        {"date": True},
        {"message_id": True},
        {"message_id": 0},
        {"text": None},
    ],
)
async def test_source_rejects_untrusted_protocol_fields_before_ingress(
    change: dict[str, Any],
    synthetic_client: httpx.AsyncClient,
) -> None:
    # Construction does not issue requests; the client is explicitly borrowed.
    client = synthetic_client
    source = TelegramSource(
        TelegramClient("123:SYNTHETIC_TOKEN", client=client),
        user_id=7,
        chat_id=7,
        workspace="synthetic",
        clock=lambda: 1000,
    )
    raw = message()
    raw.update(change)
    assert source.parse(raw) is None


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("text", "operation", "normalized"),
    [
        ("plain", "prompt", "plain"),
        ("/watch@Test_Bot", "unsupported", "/watch@Test_Bot"),
        ("/health 2026-03-27 u1", "unsupported", "/health 2026-03-27 u1"),
        ("/waiting", "waiting", ""),
        ("/waiting cancel t1", "waiting", "cancel t1"),
        ("/memory stats", "memory", "stats"),
        ("/resume 9", "resume", "9"),
        ("/skill:development-workflow  test", "prompt", "/skill:development-workflow test"),
        ("/compact argument", "unsupported", "/compact argument"),
    ],
)
async def test_command_parser_is_protocol_only(
    text: str,
    operation: str,
    normalized: str,
    synthetic_client: httpx.AsyncClient,
) -> None:
    client = synthetic_client
    source = TelegramSource(
        TelegramClient("123:SYNTHETIC_TOKEN", client=client),
        user_id=7,
        chat_id=7,
        workspace="synthetic",
        clock=lambda: 1000,
    )
    source.username = "test_bot"
    parsed = source.parse(message(text))
    assert parsed is not None and parsed.operation == operation and parsed.text == normalized
    assert source.parse(message("/help@another_bot")) is None


@pytest.mark.anyio
async def test_prepare_checks_identity_and_webhook_without_platform_state(tmp_path: Path) -> None:
    calls: list[str] = []

    def handle(request: httpx.Request) -> httpx.Response:
        method = request.url.path.rsplit("/", 1)[-1]
        calls.append(method)
        result = (
            {"id": 123, "username": "test_bot", "is_bot": True}
            if method == "getMe"
            else {"url": "synthetic-present-webhook"}
        )
        return httpx.Response(200, json={"ok": True, "result": result})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        source = TelegramSource(
            TelegramClient("123:SYNTHETIC_TOKEN", client=client),
            user_id=7,
            chat_id=7,
            workspace=str(tmp_path),
            clock=lambda: 1000,
        )
        with pytest.raises(SafeFailure):
            await source.prepare()
        assert calls == ["getMe", "getWebhookInfo"] and not list(tmp_path.iterdir())
        await source.aclose()
        assert not client.is_closed  # borrowed transport survives adapter shutdown


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("code", "retry", "expected"),
    [
        (429, 5, "retry_after"),
        (429, 61, "refused"),
        (500, None, "uncertain"),
        (403, None, "fatal"),
    ],
)
async def test_sender_maps_only_fixed_outcomes_and_never_exposes_raw_details(
    code: int,
    retry: int | None,
    expected: str,
) -> None:
    def handle(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "api.telegram.org"
        return httpx.Response(
            code,
            json={
                "ok": False,
                "error_code": code,
                "description": "SYNTHETIC_PRIVATE_DETAILS",
                "parameters": {"retry_after": retry},
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        sender = TelegramSender(TelegramClient("123:SYNTHETIC_TOKEN", client=client), 7)
        delivery = Delivery(1, "synthetic", "synthetic body", 1)
        result = await sender.send(delivery)
        assert result.status == expected and "SYNTHETIC_PRIVATE" not in repr(result)
        await sender.aclose()
        assert not client.is_closed


@pytest.mark.anyio
async def test_sender_refuses_arbitrary_peer_route_without_sending() -> None:
    def refuse(request: httpx.Request) -> httpx.Response:
        raise AssertionError("transport must not be called")

    async with httpx.AsyncClient(transport=httpx.MockTransport(refuse)) as client:
        sender = TelegramSender(TelegramClient("123:SYNTHETIC_TOKEN", client=client), 7)
        result = await sender.send(
            Delivery(1, "synthetic", "synthetic", 1, route_id="another-peer")
        )
        assert result == SendOutcome("refused", "route")


@pytest.mark.anyio
async def test_facade_run_preserves_fatal_telegram_delivery_classification(tmp_path: Path) -> None:
    delivered_update = False

    def handle(request: httpx.Request) -> httpx.Response:
        nonlocal delivered_update
        method = request.url.path.rsplit("/", 1)[-1]
        result: object
        if method == "getMe":
            result = {"id": 123, "username": "test_bot", "is_bot": True}
        elif method == "getWebhookInfo":
            result = {"url": ""}
        elif method == "getUpdates":
            result = [] if delivered_update else [{"update_id": 1, "message": message("/help")}]
            delivered_update = True
        else:
            return httpx.Response(
                403,
                json={
                    "ok": False,
                    "error_code": 403,
                    "description": "SYNTHETIC_PRIVATE_FATAL",
                },
            )
        return httpx.Response(200, json={"ok": True, "result": result})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        work = tmp_path / "work"
        work.mkdir()
        provider = FakeProvider([])
        app = Application(
            HostSettings(work, tmp_path / "state", "fake", 1_000_000),
            provider,
            TelegramClient("123:SYNTHETIC_TOKEN", client=client),
            user_id=7,
            chat_id=7,
            clock=lambda: 1000,
        )
        try:
            with pytest.raises(TelegramError) as caught:
                await asyncio.wait_for(app.run(), 2)
            assert caught.value.code == 403 and "SYNTHETIC_PRIVATE" not in str(caught.value)
            assert not provider.calls
            assert (
                app.worker is not None
                and app.worker.runner is not None
                and app.worker.runner.done()
            )
            assert app.sender is not None and app.sender.done()
        finally:
            await app.aclose()


def test_service_and_worker_do_not_depend_on_telegram_or_network_frontends() -> None:
    root = Path(__file__).parents[1]
    for relative in ("application/service.py", "application/dispatcher.py", "runtime/worker.py"):
        nodes = ast.walk(ast.parse((root / relative).read_text()))
        for node in nodes:
            if isinstance(node, ast.ImportFrom):
                assert not (node.module or "").startswith(("tau_personal.channels", "httpx"))
