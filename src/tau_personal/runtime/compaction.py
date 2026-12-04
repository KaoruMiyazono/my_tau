"""Bounded one-shot summary material and safe outcomes; never run business tools."""

from __future__ import annotations

import re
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


RejectReason = Literal[
    "no_boundary",
    "no_old_prefix",
    "summary_only",
    "unsettled_tool_batch",
    "invalid_history",
    "input_budget",
    "evidence_budget",
    "output",
    "not_smaller",
    "unsupported",
    "source_changed",
]
RejectPhase = Literal["before_attempt", "attempt_started", "response_received"]
_REJECTIONS: dict[RejectReason, str] = {
    "no_boundary": "没有可摘要的旧消息前缀；最近用户跨度仍保留。",
    "no_old_prefix": "没有可摘要的旧消息前缀；最近用户跨度仍保留。",
    "summary_only": "只有旧摘要、没有新的可覆盖原文；不重复压缩摘要。",
    "unsettled_tool_batch": "工具调用与结果未完整配对，不能切开或掩盖工具批次。",
    "invalid_history": "历史结构不满足安全摘要条件；原记录保留。",
    "input_budget": "摘要材料超过本地输入预算；未裁切原文。",
    "evidence_budget": "异常证据提示超过摘要预算；未裁切证据。",
    "output": "摘要响应为空、截断、含工具调用或超过输出限制；未发布。",
    "not_smaller": "摘要未缩小输入或合成投影仍超预算；未发布。",
    "unsupported": "摘要材料包含暂不支持的非文本内容。",
    "source_changed": "摘要来源在生成后无法保持一致；未发布，未自动重试。",
}


class CompactionRejected(ValueError):
    def __init__(self, reason: RejectReason, *, phase: RejectPhase = "before_attempt"):
        self.reason = reason
        self.phase = phase
        super().__init__(_REJECTIONS[reason])

    def status_text(self, request_id: str) -> str:
        if re.fullmatch(r"[0-9a-f]{64}", request_id) is None:
            raise ValueError("Invalid request identity")
        stage = {
            "before_attempt": "摘要模型：未调用；本次无摘要生成用量。",
            "attempt_started": "摘要尝试已登记并进入调用流程；可能产生用量，以实际上报为准。",
            "response_received": "摘要响应：已收到；未发布，可能已有用量，请用 /status 核对。",
        }[self.phase]
        return (
            f"未压缩：{_REJECTIONS[self.reason]}\n请求编号：{request_id}\n"
            f"执行结果：预期拒绝；原因代码：{self.reason}。\n{stage}"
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
