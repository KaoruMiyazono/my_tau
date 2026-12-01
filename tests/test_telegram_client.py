import json

import httpx
import pytest

from tau_personal.channels.telegram.client import TelegramClient, TelegramError, split_message

TOKEN = "123:TEST_ONLY_NOT_A_CREDENTIAL"


@pytest.mark.anyio
async def test_official_http_methods_and_plain_text_payloads() -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        method = request.url.path.rsplit("/", 1)[-1]
        result = {
            "getMe": {"id": 123, "is_bot": True, "username": "tau_test_bot"},
            "getWebhookInfo": {"url": ""},
            "getUpdates": [{"update_id": 4}],
            "sendMessage": {"message_id": 9},
        }[method]
        return httpx.Response(200, json={"ok": True, "result": result})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        client = TelegramClient(TOKEN, client=http)
        assert (await client.get_me()).id == 123
        assert not await client.webhook_active()
        assert await client.get_updates(offset=4, timeout=25) == [{"update_id": 4}]
        assert await client.send_message(7, "<b>plain</b> & code") == 9
        await client.aclose()
        assert not http.is_closed  # injected client remains caller-owned
    assert all(request.url.host == "api.telegram.org" for request in requests)
    assert all(request.method == "POST" for request in requests)
    updates = json.loads(requests[2].content)
    assert updates == {"offset": 4, "timeout": 25, "limit": 20, "allowed_updates": ["message"]}
    send = json.loads(requests[3].content)
    assert send["text"] == "<b>plain</b> & code"
    assert "parse_mode" not in send
    assert send["link_preview_options"] == {"is_disabled": True}


@pytest.mark.anyio
@pytest.mark.parametrize("code", [400, 401, 403, 409, 429, 500])
async def test_errors_are_sanitized_and_rate_limits_are_structured(code: int) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            code,
            json={
                "ok": False,
                "error_code": code,
                "description": f"secret {TOKEN}",
                "parameters": {"retry_after": 2},
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        client = TelegramClient(TOKEN, client=http)
        with pytest.raises(TelegramError) as caught:
            await client.send_message(7, "hi")
    assert TOKEN not in str(caught.value) and TOKEN not in repr(caught.value)
    assert caught.value.code == code
    assert caught.value.retry_after == (2 if code == 429 else None)
    assert caught.value.uncertain == (code >= 500)


@pytest.mark.anyio
@pytest.mark.parametrize("failure", ["timeout", "bad-json", "missing-result", "wrong-bot"])
async def test_ambiguous_transport_and_protocol_errors_do_not_expose_token(failure: str) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if failure == "timeout":
            raise httpx.ReadTimeout(f"secret URL: {request.url}", request=request)
        if failure == "bad-json":
            return httpx.Response(200, text=TOKEN)
        if failure == "missing-result":
            return httpx.Response(200, json={"ok": True})
        return httpx.Response(
            200, json={"ok": True, "result": {"id": 456, "is_bot": True, "username": "other"}}
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        with pytest.raises(TelegramError) as caught:
            await TelegramClient(TOKEN, client=http).get_me()
    assert TOKEN not in str(caught.value)


@pytest.mark.anyio
async def test_even_borrowed_clients_never_follow_token_bearing_redirects() -> None:
    visited: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        visited.append(str(request.url.host))
        return httpx.Response(302, headers={"location": "https://untrusted.invalid/"})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), follow_redirects=True
    ) as http:
        with pytest.raises(TelegramError):
            await TelegramClient(TOKEN, client=http).get_me()
    assert visited == ["api.telegram.org"]


def test_message_chunks_respect_utf16_and_limit_spam() -> None:
    text = "代码😀<&>\n" * 10000
    chunks = split_message(text)
    assert 1 <= len(chunks) <= 10
    assert all(len(chunk.encode("utf-16-le")) // 2 <= 3500 for chunk in chunks)
    assert "截断" in chunks[-1]
    short = "<b>not HTML</b>😀"
    assert split_message(short) == [short]
    assert split_message("\ud800") == ["�"]


@pytest.mark.parametrize("token", ["", "bad", "0:x", "123:with space", "123:bad\n"])
def test_invalid_token_rejected_without_http(token: str) -> None:
    with pytest.raises(ValueError):
        TelegramClient(token)
