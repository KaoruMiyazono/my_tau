"""Read-only usage/cache summaries; reported zeros are not missing fields."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal

from tau_agent.messages import AgentMessage, AssistantMessage


def _count(value: object) -> int | None:
    return value if type(value) is int and value >= 0 else None


def _number(value: int | None, missing: str = "未知/未报告") -> str:
    return missing if value is None else str(value)


def _percent(value: float | None) -> str:
    return "不可确认" if value is None else f"{value:.1%}"


@dataclass(frozen=True, slots=True)
class CacheUsageRecord:
    """One assistant history record, not a Telegram task or physical retry."""

    input_tokens: int | None = None
    output_tokens: int | None = None
    cache_read: int | None = None
    cache_write: int | None = None
    source: Literal["reported", "legacy", "unknown"] = "unknown"

    @property
    def hit_rate(self) -> float | None:
        total, read = self.input_tokens, self.cache_read
        if total is None or total <= 0 or read is None or read > total:
            return None
        if self.cache_write is not None and read + self.cache_write > total:
            return None
        return read / total


@dataclass(frozen=True, slots=True)
class SessionCacheUsage:
    records: tuple[CacheUsageRecord, ...] = ()
    summary_attempts: int = 0

    @property
    def known_reads(self) -> int:
        return sum(record.cache_read is not None for record in self.records)

    @property
    def known_writes(self) -> int:
        return sum(record.cache_write is not None for record in self.records)

    @property
    def cache_read(self) -> int | None:
        return sum(record.cache_read or 0 for record in self.records) if self.known_reads else None

    @property
    def cache_write(self) -> int | None:
        return (
            sum(record.cache_write or 0 for record in self.records) if self.known_writes else None
        )

    @property
    def rate_records(self) -> tuple[CacheUsageRecord, ...]:
        return tuple(record for record in self.records if record.hit_rate is not None)

    @property
    def hit_rate(self) -> float | None:
        eligible = self.rate_records
        if not eligible:
            return None
        return sum(record.cache_read or 0 for record in eligible) / sum(
            record.input_tokens or 0 for record in eligible
        )

    def status_text(self) -> str:
        if not self.records:
            return "用量/缓存：尚无助手响应记录。"
        last = self.records[-1]
        label = {
            "reported": "",
            "legacy": "（无上报标记，零值未知）",
            "unknown": "（元数据不可确认）",
        }[last.source]
        missing = "未报告" if last.source == "reported" else "未知"
        title = (
            f"用量/缓存（业务响应与摘要尝试，摘要已登记 {self.summary_attempts} 次）：\n"
            if self.summary_attempts
            else "用量/缓存（当前助手响应记录，独立于上下文粗估）：\n"
        )
        return (
            title + f"最近{label}：输入 {_number(last.input_tokens, missing)}"
            f" / 输出 {_number(last.output_tokens, missing)}；"
            f"缓存读取 {_number(last.cache_read, missing)}"
            f" / 写入 {_number(last.cache_write, missing)} tokens；"
            f"命中率 {_percent(last.hit_rate)}。\n"
            f"当前会话已知累计：读取 {_number(self.cache_read)}"
            f"（{self.known_reads}/{len(self.records)} 条可判定），"
            f"写入 {_number(self.cache_write)}"
            f"（{self.known_writes}/{len(self.records)} 条可判定）；"
            f"可统计部分命中率 {_percent(self.hit_rate)}"
            f"（{len(self.rate_records)}/{len(self.records)} 条）。"
        )


def _record(message: AssistantMessage) -> CacheUsageRecord:
    usage = message.usage
    markers = [item for item in message.diagnostics or [] if item.type == "usage_reporting"]
    if not markers:
        # Older records/adapters collapse absent fields to zero. A positive count
        # is evidence, but zero and the original total-input presence are unknown.
        return CacheUsageRecord(
            output_tokens=usage.output if usage.output > 0 else None,
            cache_read=usage.cache_read if usage.cache_read > 0 else None,
            cache_write=usage.cache_write if usage.cache_write > 0 else None,
            source="legacy",
        )
    details = markers[0].details
    flags = ("output_reported", "cache_read_reported", "cache_write_reported")
    if (
        len(markers) != 1
        or not isinstance(details, dict)
        or type(details.get("version")) is not int
        or details["version"] != 1
        or "input_tokens" not in details
        or (details["input_tokens"] is not None and _count(details["input_tokens"]) is None)
        or any(type(details.get(flag)) is not bool for flag in flags)
        or any(
            details[flag] and _count(value) is None
            for flag, value in zip(
                flags, (usage.output, usage.cache_read, usage.cache_write), strict=True
            )
        )
    ):
        return CacheUsageRecord()  # malformed/newer metadata is not permission to guess
    return CacheUsageRecord(
        source="reported",
        input_tokens=_count(details["input_tokens"]),
        output_tokens=_count(usage.output) if details["output_reported"] else None,
        cache_read=_count(usage.cache_read) if details["cache_read_reported"] else None,
        cache_write=_count(usage.cache_write) if details["cache_write_reported"] else None,
    )


def collect_cache_usage(messages: Sequence[AgentMessage]) -> SessionCacheUsage:
    """Rebuild from saved/live messages without counters, I/O, model calls or writes."""
    return SessionCacheUsage(
        tuple(_record(message) for message in messages if isinstance(message, AssistantMessage))
    )
