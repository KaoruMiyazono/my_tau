"""Small Telegram Bot API transport; no Agent policy or credential discovery."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Literal, cast

import httpx

from tau_agent.types import JSONValue
from tau_ai.http import create_async_client


def positive_int(value: object) -> bool:
    return type(value) is int and value > 0


def split_message(text: str) -> list[str]:
    """Plain text, at most ten 3500-UTF-16-unit chunks; replace lone surrogates."""
    text = "".join("�" if 0xD800 <= ord(char) <= 0xDFFF else char for char in text)
    # Reserve the final chunk's suffix before clipping, without splitting codepoints.
    suffix = "\n[回复过长，已截断；完整结果保留在本地会话历史中。]"
    chunks: list[str] = []
    current: list[str] = []
    units = 0
    for char in text:
        size = 2 if ord(char) > 0xFFFF else 1
        limit = 3500 if len(chunks) < 9 else 3500 - len(suffix)
        if units + size > limit:
            if len(chunks) == 9:
                return [*chunks, "".join(current) + suffix]
            chunks.append("".join(current))
            current, units = [], 0
        current.append(char)
        units += size
    if current:
        chunks.append("".join(current))
    return chunks


@dataclass(frozen=True, slots=True)
class BotIdentity:
    id: int
    username: str


class TelegramError(RuntimeError):
    """Only safe metadata; never include request URLs or server descriptions."""

    def __init__(
        self,
        method: str,
        *,
        code: int | None = None,
        retry_after: int | None = None,
        uncertain: bool = True,
        kind: Literal["unknown", "network"] = "unknown",
        http_status: int | None = None,
    ) -> None:
        super().__init__(f"Telegram {method} failed" + (f" (code {code})" if code else ""))
        self.code = code
        self.retry_after = retry_after
        self.uncertain = uncertain
        self.kind = kind
        self.http_status = http_status


def validate_token(token: str) -> int:
    if re.fullmatch(r"[1-9][0-9]*:[A-Za-z0-9_-]+", token) is None:
        raise ValueError("Invalid Telegram token format")
    return int(token.split(":", 1)[0])


class TelegramClient:
    def __init__(self, token: str, *, client: httpx.AsyncClient | None = None) -> None:
        self._bot_id = validate_token(token)
        self._url = f"https://api.telegram.org/bot{token}"
        self._client = client
        self._owns_client = client is None

    async def aclose(self) -> None:
        if self._client is not None and self._owns_client:
            await self._client.aclose()
            self._client = None

    async def get_me(self) -> BotIdentity:
        data = await self._call("getMe", {})
        if (
            not isinstance(data, dict)
            or not positive_int(data.get("id"))
            or data["id"] != self._bot_id
            or data.get("is_bot") is not True
            or not isinstance(data.get("username"), str)
        ):
            raise TelegramError("getMe")
        username = data["username"]
        if not isinstance(username, str) or re.fullmatch(r"[A-Za-z0-9_]+", username) is None:
            raise TelegramError("getMe")
        return BotIdentity(self._bot_id, username)

    async def webhook_active(self) -> bool:
        data = await self._call("getWebhookInfo", {})
        if not isinstance(data, dict) or not isinstance(data.get("url"), str):
            raise TelegramError("getWebhookInfo")
        return bool(data["url"])

    async def get_updates(
        self, *, offset: int | None, timeout: int = 25
    ) -> list[dict[str, JSONValue]]:
        payload: dict[str, JSONValue] = {
            "timeout": timeout,
            "limit": 20,
            "allowed_updates": ["message"],
        }
        if offset is not None:
            payload["offset"] = offset
        data = await self._call("getUpdates", payload, timeout=timeout + 10)
        if not isinstance(data, list) or any(not isinstance(item, dict) for item in data):
            raise TelegramError("getUpdates")
        return cast(list[dict[str, JSONValue]], data)

    async def send_message(self, chat_id: int, text: str) -> int:
        if not positive_int(chat_id) or not text or len(text.encode("utf-16-le")) // 2 > 4096:
            raise ValueError("Invalid Telegram chat or message length")
        data = await self._call(
            "sendMessage",
            {
                "chat_id": chat_id,
                "text": text,
                "link_preview_options": {"is_disabled": True},
            },
        )
        if not isinstance(data, dict) or not positive_int(data.get("message_id")):
            raise TelegramError("sendMessage")
        return cast(int, data["message_id"])

    # _call() 就是这个客户端里实际发起 Telegram API HTTP 请求的通用方法。 
    async def _call(
        self,
        method: str,
        payload: dict[str, JSONValue],
        *,
        timeout: float = 30,
    ) -> JSONValue:
        if self._client is None:
            self._client = create_async_client(follow_redirects=False)
        try:
            response = await self._client.post(
                f"{self._url}/{method}", json=payload, timeout=timeout, follow_redirects=False
            )
        except httpx.HTTPError:
            raise TelegramError(method, kind="network") from None
        try:
            data = response.json()
        except ValueError:
            code = response.status_code if response.status_code >= 400 else None
            raise TelegramError(
                method, code=code, uncertain=code is None or code >= 500,
                http_status=response.status_code,
            ) from None
        if (
            not isinstance(data, dict)
            or data.get("ok") is not True
            or not 200 <= response.status_code < 300
        ):
            code = data.get("error_code") if isinstance(data, dict) else None
            if type(code) is not int or not 400 <= code <= 599:
                code = response.status_code if response.status_code >= 400 else None
            retry = None
            if code == 429 and isinstance(data, dict):
                parameters = data.get("parameters")
                raw = parameters.get("retry_after") if isinstance(parameters, dict) else None
                if type(raw) is int and 0 < raw <= 86_400:
                    retry = raw
            raise TelegramError(
                method, code=code, retry_after=retry, uncertain=code is None or code >= 500,
                http_status=response.status_code,
            )
        if "result" not in data:
            raise TelegramError(method, http_status=response.status_code)
        return cast(JSONValue, data["result"])
