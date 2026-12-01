"""Bounded, content-free request diagnostics; never classify raw error prose."""

from __future__ import annotations

import re
from dataclasses import dataclass
from enum import StrEnum

from tau_agent.messages import AssistantMessage


class FailureStage(StrEnum):
    MODEL = "model"
    COMPACTION = "compaction"
    TOOL = "tool"
    STORAGE = "storage"
    DELIVERY = "delivery"
    REQUEST = "request"


class FailureCategory(StrEnum):
    AUTHENTICATION = "authentication"
    PERMISSION = "permission"
    RATE_LIMIT = "rate_limit"
    CONTEXT_LIMIT = "context_limit"
    OUTPUT_LIMIT = "output_limit"
    NETWORK = "network"
    UPSTREAM = "upstream"
    STORAGE = "storage"
    TOOL = "tool"
    TIMEOUT = "timeout"
    CANCELLED = "cancelled"
    INTERRUPTED = "interrupted"
    NOT_RUN = "not_run"
    UNKNOWN = "unknown"


_STAGES = {
    FailureStage.MODEL: "模型调用/请求前检查",
    FailureStage.COMPACTION: "上下文摘要/发布",
    FailureStage.TOOL: "工具执行",
    FailureStage.STORAGE: "状态读取/保存",
    FailureStage.DELIVERY: "Telegram 发送",
    FailureStage.REQUEST: "请求调度",
}
_CATEGORIES = {
    FailureCategory.AUTHENTICATION: "身份认证失败",
    FailureCategory.PERMISSION: "权限或访问限制",
    FailureCategory.RATE_LIMIT: "请求限流",
    FailureCategory.CONTEXT_LIMIT: "上下文超限",
    FailureCategory.OUTPUT_LIMIT: "输出达到上限/被截断",
    FailureCategory.NETWORK: "网络传输异常",
    FailureCategory.UPSTREAM: "上游 HTTP 异常",
    FailureCategory.STORAGE: "状态存储异常",
    FailureCategory.TOOL: "工具返回错误",
    FailureCategory.TIMEOUT: "请求超时",
    FailureCategory.CANCELLED: "任务取消",
    FailureCategory.INTERRUPTED: "执行结果不确定",
    FailureCategory.NOT_RUN: "请求未运行",
    FailureCategory.UNKNOWN: "原因未知",
}


def http_category(code: int | None) -> FailureCategory:
    if code is None or code < 400:
        return FailureCategory.UNKNOWN
    return {
        401: FailureCategory.AUTHENTICATION,
        403: FailureCategory.PERMISSION,
        429: FailureCategory.RATE_LIMIT,
    }.get(code, FailureCategory.UPSTREAM)


def safe_http_status(value: object) -> int | None:
    return value if type(value) is int and 100 <= value <= 599 else None


@dataclass(frozen=True, slots=True)
class RequestDiagnostic:
    request_id: str
    stage: FailureStage
    category: FailureCategory
    http_status: int | None = None
    terminal: bool = True
    uncertain_delivery: bool | None = None
    api_code: int | None = None

    def __post_init__(self) -> None:
        if (
            not isinstance(self.request_id, str)
            or re.fullmatch(r"[0-9a-f]{64}", self.request_id) is None
        ):
            raise ValueError("Invalid diagnostic request ID")
        if not isinstance(self.stage, FailureStage) or not isinstance(
            self.category, FailureCategory
        ):
            raise ValueError("Invalid diagnostic category or stage")
        if self.http_status is not None and safe_http_status(self.http_status) is None:
            raise ValueError("Invalid diagnostic HTTP status")
        if self.api_code is not None and (
            type(self.api_code) is not int or not 400 <= self.api_code <= 599
        ):
            raise ValueError("Invalid diagnostic API code")
        if type(self.terminal) is not bool or (
            self.uncertain_delivery is not None and type(self.uncertain_delivery) is not bool
        ):
            raise ValueError("Invalid diagnostic flags")

    def status_text(self) -> str:
        code = str(self.http_status) if self.http_status is not None else "未报告/不可确认"
        text = (
            f"请求编号：{self.request_id}\n"
            f"阶段（最近可确认）：{_STAGES[self.stage]}；类别：{_CATEGORIES[self.category]}；HTTP：{code}。"
        )
        if self.api_code is not None:
            text += f"API 错误码：{self.api_code}。"
        if not self.terminal:
            text += "工具返回错误，任务仍可能恢复或继续，不代表整个任务失败。"
        if self.uncertain_delivery is not None:
            text += "投递状态不代表任务执行结果。"
            text += (
                "送达结果未确认；未自动重发不明结果。"
                if self.uncertain_delivery
                else "本段投递失败；后续分段已停止。"
            )
        return text


class DiagnosticError(RuntimeError):
    """Known-safe CLI envelope; the original cause is never printed."""

    def __init__(self, diagnostic: RequestDiagnostic) -> None:
        self.diagnostic = diagnostic
        super().__init__(diagnostic.status_text())


def model_diagnostic(request_id: str, message: AssistantMessage | None) -> RequestDiagnostic:
    code = None
    kind = None
    if message is not None:
        # Only structured metadata owned by the adapter. No body/message/URL parsing.
        for item in message.diagnostics or ():
            if item.type == "provider_error" and isinstance(item.details, dict):
                code = safe_http_status(item.details.get("status_code"))
                raw_kind = item.details.get("failure_kind")
                if raw_kind in ("context_limit", "network"):
                    kind = raw_kind
                break
    category = http_category(code)
    if code not in (401, 403, 429):
        if kind == "context_limit":
            category = FailureCategory.CONTEXT_LIMIT
        elif kind == "network":
            category = FailureCategory.NETWORK
        elif message is not None and message.stop_reason == "length":
            category = FailureCategory.OUTPUT_LIMIT
        elif message is not None and message.stop_reason == "aborted":
            category = FailureCategory.CANCELLED
    return RequestDiagnostic(request_id, FailureStage.MODEL, category, code)


def recovered_diagnostic(request_id: str, status: str) -> RequestDiagnostic | None:
    """Status-only recovery deliberately cannot recreate HTTP details."""
    pair = {
        "model_error": (FailureStage.MODEL, FailureCategory.UNKNOWN),
        "compaction_rejected": (FailureStage.COMPACTION, FailureCategory.UNKNOWN),
        "storage_error": (FailureStage.STORAGE, FailureCategory.STORAGE),
        "context_limit": (FailureStage.MODEL, FailureCategory.CONTEXT_LIMIT),
        "timeout": (FailureStage.REQUEST, FailureCategory.TIMEOUT),
        "cancelled": (FailureStage.REQUEST, FailureCategory.CANCELLED),
        "failed": (FailureStage.REQUEST, FailureCategory.UNKNOWN),
        "interrupted": (FailureStage.REQUEST, FailureCategory.INTERRUPTED),
        "not_run": (FailureStage.REQUEST, FailureCategory.NOT_RUN),
    }.get(status)
    return RequestDiagnostic(request_id, *pair) if pair is not None else None
