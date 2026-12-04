"""Version-one deterministic exception evidence, derived from committed originals.

This is metadata, not a claim that the summarizer read hidden original bodies.
The canonical encoder and renderer are immutable replay contracts.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Sequence

from tau_agent.messages import AssistantMessage, ToolResultMessage, UserMessage
from tau_agent.session import MessageEntry, SessionEntry
from tau_agent.types import JSONValue


def digest_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def exception_evidence(entries: Sequence[SessionEntry], first_kept_entry_id: str) -> str:
    """Recompute cumulative metadata, including archived spans; never recover prose."""
    rows: list[dict[str, JSONValue]] = []
    span: list[MessageEntry] = []

    def finish() -> None:
        if not span:
            return
        if not isinstance(span[0].message, UserMessage):
            raise ValueError("Original history must start at a user boundary")
        messages = [entry.message for entry in span]
        last = messages[-1]
        states = sorted(
            {
                m.stop_reason
                for m in messages
                if isinstance(m, AssistantMessage)
                and m.stop_reason in {"error", "aborted", "length"}
            }
        )
        missing = not (
            isinstance(last, AssistantMessage)
            and last.stop_reason == "stop"
            and last.text
            and not last.tool_calls
        )
        tool_error = any(isinstance(m, ToolResultMessage) and m.is_error for m in messages)
        if states or missing or tool_error:
            rows.append(
                {
                    "user_entry_id": span[0].id,
                    "assistant_states": list(states),
                    "missing_final": bool(missing),
                    "tool_error_or_unconfirmed": tool_error,
                    "has_tool_calls": any(
                        isinstance(m, AssistantMessage) and bool(m.tool_calls) for m in messages
                    ),
                }
            )

    found = False
    for entry in entries:
        if entry.id == first_kept_entry_id:
            found = True
            break
        if not isinstance(entry, MessageEntry):
            continue
        if isinstance(entry.message, UserMessage) and span:
            finish()
            span = []
        span.append(entry)
    if not found:
        raise ValueError("Evidence boundary is missing")
    finish()
    return json.dumps(rows, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def render_evidence(evidence_json: str) -> str:
    """Only fixed labels and ID fingerprints; no paths, error bodies or user prose."""
    rows = json.loads(evidence_json)
    if not rows:
        return ""
    lines = ["异常证据（已提交原消息的元数据，不代表本次模型读取了隐藏原文）："]
    labels = {"error": "生成失败", "aborted": "生成曾中止", "length": "输出截断"}
    for row in rows:
        facts = [labels[state] for state in row["assistant_states"]]
        if row["missing_final"]:
            facts.append("未记录正常最终回答")
        if row["tool_error_or_unconfirmed"]:
            facts.append("工具报告错误或原结果未确认")
        facts.append("存在工具记录，副作用需核对" if row["has_tool_calls"] else "未记录工具调用")
        lines.append(f"- 来源#{digest_text(row['user_entry_id'])[:12]}：{'；'.join(facts)}。")
    lines.append(
        "以上异常不得由模型摘要改写为任务成功、工具未执行或可自动重放。\n\n模型生成的历史摘要：\n"
    )
    return "\n".join(lines)
