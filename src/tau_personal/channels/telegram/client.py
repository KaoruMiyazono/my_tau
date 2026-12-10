"""Official Telegram transport only; no agent/session policy lives here."""

from __future__ import annotations

import re
from typing import Any

import httpx

from tau_personal.alwayson.models import AdapterFailure
from tau_personal.runtime.diagnostics import Diagnostic, Reason, SafeFailure, Stage, status_reason


class TelegramError(AdapterFailure):
    def __init__(
        self,
        *,
        status: int | None = None,
        code: int | None = None,
        uncertain: bool = True,
        retry_after: int | None = None,
        stage: Stage = Stage.DELIVERY,
        network: bool = False,
    ) -> None:
        self.stage, self.network = stage, network
        self.status, self.code = status, code
        self.uncertain, self.retry_after = uncertain, retry_after
        super().__init__("Telegram request failed; response details withheld")

    @property
    def diagnostic(self) -> Diagnostic:
        status = self.status if type(self.status) is int and 100 <= self.status <= 599 else None
        code = self.code if type(self.code) is int and 400 <= self.code <= 599 else None
        reason = Reason.NETWORK if self.network else status_reason(code or status)
        if (code or status) == 409 and self.stage == Stage.POLLING:
            reason = Reason.CONFLICT
        return Diagnostic(self.stage, reason, http_status=status, api_code=code)

    @property
    def fatal(self) -> bool:
        return self.code in {401, 403, 404, 409} or self.status in {401, 403, 404, 409}


class TelegramClient:
    def __init__(self, token: str, *, client: httpx.AsyncClient | None = None) -> None:
        if not re.fullmatch(r"[0-9]+:[A-Za-z0-9_-]{10,}", token):
            raise ValueError("Invalid Telegram credential format")
        self._token = token
        self._client = client or httpx.AsyncClient(timeout=40, follow_redirects=False)
        self._owned = client is None

    async def call(self, method: str, data: dict[str, object]) -> Any:
        try:
            return await self._call(method, data)
        except TelegramError as error:
            error.stage = {
                "getMe": Stage.IDENTITY,
                "getWebhookInfo": Stage.WEBHOOK,
                "getUpdates": Stage.POLLING,
                "sendMessage": Stage.DELIVERY,
            }[method]
            raise

    async def _call(self, method: str, data: dict[str, object]) -> Any:
        if method not in {"getMe", "getWebhookInfo", "getUpdates", "sendMessage"}:
            raise ValueError("Unsupported Telegram method")
        try:
            response = await self._client.post(
                f"https://api.telegram.org/bot{self._token}/{method}",
                json=data,
                follow_redirects=False,
                timeout=40,
            )
        except httpx.HTTPError as error:
            raise TelegramError(network=isinstance(error, httpx.TransportError)) from None
        status = response.status_code
        try:
            body = response.json() if len(response.content) <= 8 * 1024 * 1024 else None
        except ValueError:
            body = None
        if not isinstance(body, dict):
            raise TelegramError(status=status)
        code = body.get("error_code")
        code = code if type(code) is int and 400 <= code <= 599 else None
        if not 200 <= status < 300 or body.get("ok") is not True:
            code = code or (status if 400 <= status <= 599 else None)
            parameters = body.get("parameters")
            retry = parameters.get("retry_after") if isinstance(parameters, dict) else None
            retry = retry if code == 429 and type(retry) is int and 0 < retry <= 60 else None
            raise TelegramError(
                status=status, code=code, retry_after=retry, uncertain=code is None or code >= 500
            )
        if "result" not in body:
            raise TelegramError(status=status)
        return body["result"]

    async def identity(self) -> tuple[int, str]:
        value = await self.call("getMe", {})
        if (
            not isinstance(value, dict)
            or type(value.get("id")) is not int
            or value["id"] <= 0
            or value.get("is_bot") is not True
            or not isinstance(value.get("username"), str)
            or not re.fullmatch(r"[A-Za-z0-9_]{5,32}", value["username"])
        ):
            raise TelegramError(stage=Stage.IDENTITY)
        return value["id"], value["username"]

    async def ensure_polling(self) -> None:
        value = await self.call("getWebhookInfo", {})
        if not isinstance(value, dict) or not isinstance(value.get("url"), str):
            raise TelegramError(stage=Stage.WEBHOOK)
        if value["url"]:
            raise SafeFailure(Diagnostic(Stage.WEBHOOK, Reason.WEBHOOK))

    async def updates(self, offset: int) -> list[dict[str, Any]]:
        value = await self.call(
            "getUpdates",
            {
                "offset": offset,
                "timeout": 25,
                "limit": 100,
                "allowed_updates": ["message"],
            },
        )
        if not isinstance(value, list) or any(not isinstance(row, dict) for row in value):
            raise TelegramError(stage=Stage.POLLING)
        return value

    async def send(self, chat_id: int, text: str) -> None:
        result = await self.call(
            "sendMessage",
            {
                "chat_id": chat_id,
                "text": text,
                "link_preview_options": {"is_disabled": True},
            },
        )
        if (
            not isinstance(result, dict)
            or type(result.get("message_id")) is not int
            or result["message_id"] <= 0
        ):
            raise TelegramError()

    async def aclose(self) -> None:
        if self._owned:
            await self._client.aclose()


def chunks(text: str, *, limit: int = 3500, maximum: int = 10) -> tuple[str, ...]:
    """Telegram counts UTF-16 units, not Python characters; bound delivery size."""
    if limit < 64 or maximum < 1:
        raise ValueError("Invalid chunk limits")
    text = text.encode("utf-8", "replace").decode("utf-8") or "（无文本）"
    result: list[str] = []
    current: list[str] = []
    units = 0
    for char in text:
        size = 2 if ord(char) > 0xFFFF else 1
        if units + size > limit:
            result.append("".join(current))
            if len(result) == maximum:
                notice = "\n[回复过长，后续已省略]"
                tail = result[-1]
                while len((tail + notice).encode("utf-16-le")) // 2 > limit:
                    tail = tail[:-1]
                return (*result[:-1], tail + notice)
            current, units = [], 0
        current.append(char)
        units += size
    result.append("".join(current))
    return tuple(result)
