"""Read-only rough context accounting and a borrowed Provider admission guard."""

from __future__ import annotations

from collections.abc import AsyncIterator, Sequence
from dataclasses import dataclass
from typing import Literal

from tau_agent.messages import AgentMessage
from tau_agent.provider import CancellationToken, ModelProvider
from tau_agent.provider_events import AssistantMessageEvent
from tau_agent.tools import AgentTool
from tau_coding.context_window import (
    estimate_message_tokens,
    estimate_text_tokens,
    estimate_tool_tokens,
)

DEFAULT_MAX_OUTPUT_TOKENS = 4096


class ContextLimitError(ValueError):
    """A configured local context guard refused further execution."""


@dataclass(frozen=True, slots=True)
class ContextUsage:
    """Approximate input breakdown, never a billing/tokenizer measurement."""

    system_tokens: int
    message_tokens: int
    tool_tokens: int
    message_count: int
    tool_count: int
    context_window_tokens: int | None
    output_reserve_tokens: int

    @property
    def total_tokens(self) -> int:
        return self.system_tokens + self.message_tokens + self.tool_tokens

    @property
    def input_budget_tokens(self) -> int | None:
        if self.context_window_tokens is None:
            return None
        return self.context_window_tokens - self.output_reserve_tokens

    @property
    def remaining_tokens(self) -> int | None:
        budget = self.input_budget_tokens
        return None if budget is None else budget - self.total_tokens

    @property
    def state(self) -> Literal["unknown", "ok", "near_limit", "over_limit"]:
        budget = self.input_budget_tokens
        if budget is None:
            return "unknown"
        if self.total_tokens > budget:
            return "over_limit"
        if self.total_tokens * 5 >= budget * 4:
            return "near_limit"
        return "ok"

    def status_text(self) -> str:
        """Only numbers and fixed labels; no message/path/key/error content."""
        prefix = (
            f"模型输入投影粗估约 {self.total_tokens} tokens"
            f"（系统 {self.system_tokens} / 消息 {self.message_tokens}"
            f" / 工具 {self.tool_tokens}）。"
        )
        budget, remaining = self.input_budget_tokens, self.remaining_tokens
        if budget is None or remaining is None:
            return prefix + f"容量未知；回复预留 {self.output_reserve_tokens}。"
        label = {"ok": "正常", "near_limit": "接近上限", "over_limit": "估算超限"}[self.state]
        space = f"剩余约 {remaining}" if remaining >= 0 else f"超出约 {-remaining}"
        return (
            prefix + f"输入预算 {budget}，{space}；回复预留 {self.output_reserve_tokens}；{label}。"
        )


@dataclass(frozen=True, slots=True)
class ContextBudget:
    """An explicit conservative total window, with room reserved for the reply."""

    context_window_tokens: int | None = None
    max_output_tokens: int = DEFAULT_MAX_OUTPUT_TOKENS

    def __post_init__(self) -> None:
        if type(self.max_output_tokens) is not int or self.max_output_tokens <= 0:
            raise ValueError("max_output_tokens must be a positive integer")
        window = self.context_window_tokens
        if window is not None and (type(window) is not int or window <= self.max_output_tokens):
            raise ValueError("context_window_tokens must exceed max_output_tokens")

    def estimate(
        self,
        *,
        system: str,
        messages: Sequence[AgentMessage],
        tools: Sequence[AgentTool],
    ) -> ContextUsage:
        # Deliberately use Tau's character fallback, not historical provider usage:
        # old usage may describe a different model/system/configuration after restart.
        return ContextUsage(
            system_tokens=estimate_text_tokens(system),
            message_tokens=sum(estimate_message_tokens(message) for message in messages),
            tool_tokens=sum(estimate_tool_tokens(tool) for tool in tools),
            message_count=len(messages),
            tool_count=len(tools),
            context_window_tokens=self.context_window_tokens,
            output_reserve_tokens=self.max_output_tokens,
        )


class ContextBudgetProvider:
    """Guard every neutral request; forward untouched, never own/close Provider."""

    def __init__(self, provider: ModelProvider, budget: ContextBudget) -> None:
        self._provider = provider
        self._budget = budget
        self.last_request: ContextUsage | None = None

    def stream_response(
        self,
        *,
        model: str,
        system: str,
        messages: list[AgentMessage],
        tools: list[AgentTool],
        signal: CancellationToken | None = None,
        session_id: str | None = None,
    ) -> AsyncIterator[AssistantMessageEvent]:
        usage = self._budget.estimate(system=system, messages=messages, tools=tools)
        self.last_request = usage
        if usage.state == "over_limit":
            raise ContextLimitError(
                "Estimated input exceeds configured budget; history retained, no automatic retry"
            )
        return self._provider.stream_response(
            model=model,
            system=system,
            messages=messages,
            tools=tools,
            signal=signal,
            session_id=session_id,
        )
