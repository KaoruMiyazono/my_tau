"""Safe model information: explicit budget > endpoint discovery > exact bundled catalog."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, replace
from typing import Literal
from urllib.parse import urlsplit

from tau_agent.provider import ModelProvider
from tau_ai.model_catalog import ModelCatalogProvider
from tau_ai.model_limits import ModelLimitsDiscoveryError, ModelLimitsProvider
from tau_coding.catalog_loader import builtin_catalog
from tau_personal.runtime.context import ContextBudget

Source = Literal["configured", "provider_live", "catalog", "catalog_mapping", "unknown"]
Discovery = Literal[
    "disabled", "manual", "unsupported", "pending", "ok", "not_advertised", "failed", "timeout"
]


class ModelBudgetError(ValueError):
    """Resolved capabilities conflict with the configured output reserve."""


def token_size(value: int | None) -> str:
    if value is None:
        return "未知"
    suffix = ""
    if value >= 1000:
        divisor, unit, digits = (1_000_000, "M", 6) if value >= 1_000_000 else (1000, "K", 3)
        whole, remainder = divmod(value, divisor)
        fraction = f"{remainder:0{digits}d}".rstrip("0")
        suffix = f"（{whole}{'.' + fraction if fraction else ''}{unit}）"
    return f"{value}{suffix}"


def _endpoint(value: str | None) -> tuple[str, str, int | None, str] | None:
    if value is None or any(ord(char) <= 32 or ord(char) == 127 for char in value):
        return None
    try:
        url = urlsplit(value)
        if (
            url.scheme not in {"http", "https"}
            or not url.hostname
            or url.username
            or url.password
            or url.query
            or url.fragment
        ):
            return None
        port = url.port
        if port == (443 if url.scheme == "https" else 80):
            port = None
        return url.scheme, url.hostname.casefold(), port, url.path.rstrip("/")
    except ValueError:
        return None


@dataclass(frozen=True, slots=True)
class ModelInfo:
    context_window_tokens: int | None = None
    source: Source = "unknown"
    catalog_provider: str | None = None
    public_model_id: str | None = None
    catalog_context_window: int | None = None
    advertised_context_window: int | None = None
    max_output_tokens: int | None = None
    max_output_source: Literal["provider_live", "catalog", "unknown"] = "unknown"
    reasoning: bool | None = None
    input_modalities: tuple[str, ...] = ()
    discovery: Discovery = "pending"

    def status_text(self, output_reserve: int) -> str:
        sources = {
            "configured": "手动配置（本地预算，非服务端验证）",
            "provider_live": "当前 Provider 能力声明（启动时）",
            "catalog": "Tau 内置目录（非实时验证）",
            "catalog_mapping": "用户指定目录映射（非网关验证）",
            "unknown": "未可靠匹配/未声明",
        }
        total = (
            self.advertised_context_window
            if self.source == "provider_live"
            else self.context_window_tokens
        )
        text = f"模型总窗口：{token_size(total)} tokens；来源：{sources[self.source]}。"
        if (
            self.advertised_context_window is not None
            and self.advertised_context_window != self.context_window_tokens
        ):
            text += (
                f"本地输入预算按可用窗口 {token_size(self.context_window_tokens)} 扣除回复预留。"
            )
        if self.public_model_id is not None:
            text += f"\n目录模型：{self.catalog_provider}/{self.public_model_id}。"
        budget = (
            self.context_window_tokens - output_reserve
            if self.context_window_tokens is not None
            else None
        )
        output_source = {"provider_live": "端点声明", "catalog": "内置目录", "unknown": "未知"}[
            self.max_output_source
        ]
        text += (
            f"\n模型输出上限参考：{token_size(self.max_output_tokens)}（{output_source}）；"
            f"本地回复预留 {output_reserve}，输入预算 {token_size(budget)}。"
        )
        if self.reasoning is not None or self.input_modalities:
            reasoning = (
                "支持" if self.reasoning else "不支持" if self.reasoning is not None else "未知"
            )
            text += (
                f"目录能力：推理 {reasoning}；输入 {','.join(self.input_modalities) or '未知'}"
                "（本 Bot 仍仅文本）。"
            )
        if (
            self.source == "configured"
            and self.catalog_context_window is not None
            and self.context_window_tokens != self.catalog_context_window
        ):
            text += f"\n注意：手动窗口与目录参考 {token_size(self.catalog_context_window)} 不一致。"
        if budget is not None and budget <= 0:
            text += "\n注意：参考窗口不能容纳当前回复预留，需有效服务端更新或降低预留。"
        if self.max_output_tokens is not None and output_reserve > self.max_output_tokens:
            text += "\n注意：回复预留超过模型输出上限参考，需核对服务配置。"
        discovery = {
            "disabled": "未启用",
            "manual": "手动窗口优先，跳过",
            "unsupported": "Provider 不支持",
            "pending": "尚未请求",
            "ok": "已取得能力声明",
            "not_advertised": "未声明选中模型容量",
            "failed": "不可用，保留目录/未知",
            "timeout": "超时，保留目录/未知",
        }
        return (
            text + f"\n能力发现：{discovery[self.discovery]}。窗口/usage 不等于账号余额或完整账单。"
        )


def catalog_model_info(
    model: str,
    *,
    base_url: str | None,
    configured_window: int | None = None,
    catalog_provider: str | None = None,
    output_reserve: int = 4096,
) -> ModelInfo:
    ContextBudget(configured_window, output_reserve)
    catalog = builtin_catalog()  # bundled only: never load ~/.tau, credentials or network caches
    if catalog_provider is not None and catalog_provider not in {p.name for p in catalog}:
        raise ValueError("Unknown model.catalog_provider; use the offline model list")
    candidates = []
    for provider in catalog:
        if model not in provider.models:
            continue
        meta = provider.model_metadata.get(model)
        if catalog_provider is not None:
            matches = provider.name == catalog_provider
        else:
            matches = (
                provider.kind == "openai-compatible"
                and _endpoint(base_url) is not None
                and _endpoint(base_url)
                == _endpoint(meta.base_url if meta and meta.base_url else provider.base_url)
            )
        if matches:
            candidates.append((provider, meta))
    info = ModelInfo()
    if len(candidates) == 1:
        provider, meta = candidates[0]
        window = (provider.context_windows or {}).get(model)
        info = ModelInfo(
            context_window_tokens=window,
            source="catalog_mapping" if catalog_provider else "catalog",
            catalog_provider=provider.name,
            public_model_id=model,
            catalog_context_window=window,
            max_output_tokens=meta.max_tokens if meta else None,
            max_output_source="catalog" if meta and meta.max_tokens is not None else "unknown",
            reasoning=meta.reasoning if meta else None,
            input_modalities=meta.input if meta else (),
        )
    if configured_window is not None:
        info = replace(
            info, context_window_tokens=configured_window, source="configured", discovery="manual"
        )
    return info  # a catalog reference must not prevent a higher-priority live resolution


async def discover_model_info(
    provider: ModelProvider,
    model: str,
    info: ModelInfo,
    *,
    enabled: bool,
    output_reserve: int,
) -> ModelInfo:
    ContextBudget(None, output_reserve)
    resolved = await _discover_model_info(
        provider, model, info, enabled=enabled, output_reserve=output_reserve
    )
    try:
        ContextBudget(resolved.context_window_tokens, output_reserve)
    except ValueError:
        raise ModelBudgetError(
            "Reply reserve conflicts with resolved limits; lower max_output_tokens"
        ) from None
    return resolved


async def _discover_model_info(
    provider: ModelProvider,
    model: str,
    info: ModelInfo,
    *,
    enabled: bool,
    output_reserve: int,
) -> ModelInfo:
    if info.source == "configured":
        return replace(info, discovery="manual")
    if not enabled:
        return replace(info, discovery="disabled")
    if not isinstance(provider, (ModelLimitsProvider, ModelCatalogProvider)):
        return replace(info, discovery="unsupported")
    try:
        async with asyncio.timeout(5):
            if isinstance(provider, ModelLimitsProvider):
                limits = await provider.discover_model_limits(model)
            else:
                catalog = await provider.discover_models()
                selected = catalog.model(model) if catalog is not None else None
                limits = selected.limits if selected is not None else None
        if limits is None:
            return replace(info, discovery="not_advertised")
        if (
            type(limits.context_window) is not int
            or not 0 < limits.context_window <= 1_000_000_000
            or type(limits.effective_context_window_percent) is not int
            or not 1 <= limits.effective_context_window_percent <= 100
        ):
            return replace(info, discovery="failed")
        effective = limits.effective_context_window
        maximum = limits.max_output_tokens
        if maximum is not None and (type(maximum) is not int or not 0 < maximum <= 1_000_000_000):
            return replace(info, discovery="failed")
        if effective <= output_reserve or maximum is not None and output_reserve > maximum:
            raise ModelBudgetError(
                "Reply reserve conflicts with provider limits; lower max_output_tokens"
            )
        ContextBudget(effective, output_reserve)
        return replace(
            info,
            context_window_tokens=effective,
            advertised_context_window=limits.context_window,
            source="provider_live",
            max_output_tokens=limits.max_output_tokens or info.max_output_tokens,
            max_output_source="provider_live"
            if limits.max_output_tokens is not None
            else info.max_output_source,
            discovery="ok",
        )
    except ModelBudgetError:
        raise
    except (TimeoutError, ModelLimitsDiscoveryError) as exc:
        timed_out = (
            isinstance(exc, TimeoutError)
            or isinstance(exc, ModelLimitsDiscoveryError)
            and exc.kind == "timeout"
        )
        return replace(info, discovery="timeout" if timed_out else "failed")
    except Exception:
        return replace(info, discovery="failed")  # no raw exception, endpoint or server description


def public_model_rows(provider_name: str | None = None) -> list[dict[str, object]]:
    rows: list[dict[str, object]] = []
    for provider in builtin_catalog():
        if provider_name is not None and provider.name != provider_name:
            continue
        for model in provider.models:
            meta = provider.model_metadata.get(model)
            rows.append(
                {
                    "provider": provider.name,
                    "provider_kind": provider.kind,
                    "api": meta.api if meta and meta.api else provider.api,
                    "model": model,
                    "name": meta.name if meta and meta.name else model,
                    "context_window_tokens": (provider.context_windows or {}).get(model),
                    "max_output_tokens": meta.max_tokens if meta else None,
                    "reasoning": meta.reasoning if meta else None,
                    "input": list(meta.input) if meta else [],
                    "source": "tau_bundled_catalog",
                    "docs_url": provider.docs_url,
                }
            )
    return rows
