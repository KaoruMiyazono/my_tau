"""Bounded one-shot summary material and safe outcomes; never run business tools."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from tau_personal.persistence.evidence import digest_text
from tau_personal.persistence.material import SUMMARY_SYSTEM as SUMMARY_SYSTEM
from tau_personal.persistence.material import MaterialError, serialize_material
from tau_personal.persistence.material import summary_system as summary_system
from tau_personal.persistence.projection import CompactionPlan
from tau_personal.runtime.diagnostics import FailureCategory

MAX_SUMMARY_INPUT_TOKENS = 32_000
MAX_SUMMARY_INPUT_CHARS = 128_000


class CompactionRejected(ValueError):
    def __init__(
        self,
        reason: Literal[
            "no_boundary", "input_budget", "evidence_budget", "output", "not_smaller", "unsupported"
        ],
    ):
        self.reason = reason
        super().__init__(
            {
                "no_boundary": "没有可摘要的完整旧轮次；近期/未完成内容必须保留。",
                "input_budget": "摘要材料超过本地输入预算；未裁切原文，未调用摘要模型。",
                "evidence_budget": "异常证据提示超过摘要预算；未裁切证据，未调用摘要模型。",
                "output": "摘要响应为空、截断、含工具调用或超过输出限制；未发布。",
                "not_smaller": "摘要未缩小输入或保留内容仍超预算；未发布。",
                "unsupported": "摘要材料包含暂不支持的非文本内容；未调用模型。",
            }[reason]
        )


class SummaryModelError(RuntimeError):
    def __init__(self, category: FailureCategory, http_status: int | None = None):
        self.category = category
        self.http_status = http_status
        super().__init__("Summary model failed; no raw provider details forwarded")


@dataclass(frozen=True, slots=True)
class CompactionResult:
    checkpoint_id: str
    attempt_id: str
    tokens_before: int
    tokens_after: int
    covered_messages: int
    retained_messages: int
    omitted_thinking: int

    def status_text(self) -> str:
        return (
            f"手动压缩完成：模型输入粗估 {self.tokens_before} → {self.tokens_after} tokens；"
            f"摘要覆盖 {self.covered_messages} 条投影消息，保留 {self.retained_messages} 条原文；"
            f"省略 thinking {self.omitted_thinking} 条。完整历史保留，工具未重放；"
            "摘要用量已登记，摘要正文不在聊天回显。"
        )


def digest(text: str) -> str:
    return digest_text(text)


def summary_material(plan: CompactionPlan) -> tuple[str, tuple[str, ...]]:
    try:
        return serialize_material(plan)
    except MaterialError:
        raise CompactionRejected("unsupported") from None
