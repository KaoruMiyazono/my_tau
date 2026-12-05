"""Content-free progress labels derived from native CodingSession events."""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum

from tau_agent.events import MessageStartEvent, ToolExecutionEndEvent, ToolExecutionStartEvent
from tau_agent.messages import AssistantMessage
from tau_coding.events import AutoRetryStartEvent, CodingSessionEvent, CompactionStartEvent

MAX_PROGRESS_NOTICES = 8


class ProgressKind(StrEnum):
    STARTED = "已开始，准备原生会话"
    MODEL = "模型阶段，等待原生响应"
    TOOL = "正在执行工具"
    TOOL_ERROR = "工具报告错误，后续是否恢复以最终结果为准"
    COMPACTION = "原生压缩/上下文恢复准备，可能产生额外模型用量"
    RETRY = "原生恢复/重试阶段，可能产生额外模型用量"


class ToolLabel(StrEnum):
    READ = "read（读取文件）"
    WRITE = "write（写入文件）"
    EDIT = "edit（修改文件）"
    BASH = "bash（执行命令）"
    OTHER = "受信扩展/其他工具"


@dataclass(frozen=True, slots=True)
class Progress:
    kind: ProgressKind
    tool: ToolLabel | None = None

    def __post_init__(self) -> None:
        if (
            not isinstance(self.kind, ProgressKind)
            or self.tool is not None
            and not isinstance(self.tool, ToolLabel)
        ):
            raise ValueError("Only fixed progress labels may be displayed")

    def status_text(self) -> str:
        return self.kind.value + ("：" + self.tool.value if self.tool is not None else "") + "。"


def native_progress(event: CodingSessionEvent) -> Progress | None:
    if isinstance(event, MessageStartEvent) and isinstance(event.message, AssistantMessage):
        return Progress(ProgressKind.MODEL)
    if isinstance(event, (ToolExecutionStartEvent, ToolExecutionEndEvent)):
        if isinstance(event, ToolExecutionEndEvent) and not event.is_error:
            return None
        tool = {
            "read": ToolLabel.READ,
            "write": ToolLabel.WRITE,
            "edit": ToolLabel.EDIT,
            "bash": ToolLabel.BASH,
        }.get(event.tool_name, ToolLabel.OTHER)
        return Progress(
            ProgressKind.TOOL
            if isinstance(event, ToolExecutionStartEvent)
            else ProgressKind.TOOL_ERROR,
            tool,
        )
    if isinstance(event, CompactionStartEvent):
        return Progress(ProgressKind.COMPACTION)
    if isinstance(event, AutoRetryStartEvent):
        return Progress(ProgressKind.RETRY)
    return None
