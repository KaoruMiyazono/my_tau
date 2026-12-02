"""Opt-in OpenAI-compatible model metadata; the base adapter's I/O stays unchanged."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from json import loads

import httpx

from tau_ai.model_limits import ModelLimitsDiscoveryError, RuntimeModelLimits
from tau_ai.openai_compatible import OpenAICompatibleProvider


class OpenAICompatibleModelLimitsProvider(OpenAICompatibleProvider):
    """The regular generation adapter plus explicit model-limit discovery."""

    async def discover_model_limits(self, model: str) -> RuntimeModelLimits | None:
        """Five-second cooperative deadline including auth resolution and download."""
        try:
            async with asyncio.timeout(5):
                return await self._discover_model_limits_once(model)
        except TimeoutError:
            raise ModelLimitsDiscoveryError("timeout") from None

    async def _discover_model_limits_once(self, model: str) -> RuntimeModelLimits | None:
        """One GET to the current endpoint; never generate or follow redirects.

        Standard OpenAI inventories often have no limits: return None, not a
        guessed window. Only explicitly named token-limit fields are understood.
        """
        try:
            api_key = self._config.api_key
            base_url = self._config.base_url
            headers = dict(self._config.headers or {})
            if self._config.credential_resolver is not None:
                auth = await self._config.credential_resolver()
                api_key = auth.api_key
                base_url = auth.base_url if auth.base_url is not None else base_url
                headers.update(auth.headers or {})
            if not self._config.omit_authorization_header and not any(
                key.casefold() == "authorization" for key in headers
            ):
                headers["Authorization"] = f"Bearer {api_key}"
            async with self._get_client().stream(
                "GET",
                f"{base_url.rstrip('/')}/models",
                headers=headers,
                timeout=5,
                follow_redirects=False,
            ) as response:
                if not 200 <= response.status_code < 300:
                    raise ModelLimitsDiscoveryError("http_error", response.status_code)
                body = bytearray()
                async for chunk in response.aiter_bytes():
                    if len(body) + len(chunk) > 8 * 1024 * 1024:
                        raise ModelLimitsDiscoveryError("invalid_response")
                    body.extend(chunk)
            raw = loads(body)
            return _advertised_model_limits(raw, self._config.model_aliases.get(model, model))
        except ModelLimitsDiscoveryError:
            raise
        except httpx.TimeoutException:
            raise ModelLimitsDiscoveryError("timeout") from None
        except httpx.HTTPError:
            raise ModelLimitsDiscoveryError("network_error") from None
        except Exception:
            raise ModelLimitsDiscoveryError("invalid_response") from None


def _advertised_model_limits(raw: object, model: str) -> RuntimeModelLimits | None:
    if not isinstance(raw, Mapping) or not isinstance(raw.get("data"), list):
        raise ModelLimitsDiscoveryError("invalid_response")
    matches = [row for row in raw["data"] if isinstance(row, Mapping) and row.get("id") == model]
    if not matches:
        return None
    if len(matches) != 1:
        raise ModelLimitsDiscoveryError("invalid_response")
    row = matches[0]
    top = row.get("top_provider")
    candidates = [row, top] if isinstance(top, Mapping) else [row]

    def minimum(keys: tuple[str, ...]) -> int | None:
        values = [
            value
            for item in candidates
            for key in keys
            if type(value := item.get(key)) is int and 0 < value <= 1_000_000_000
        ]
        return min(values) if values else None

    window = minimum(("context_window", "context_length", "max_model_len"))
    if window is None:
        return None
    return RuntimeModelLimits(
        context_window=window,
        max_output_tokens=minimum(("max_output_tokens", "max_completion_tokens")),
    )
