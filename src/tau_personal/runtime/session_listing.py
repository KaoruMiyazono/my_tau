"""Read native session metadata without opening a CodingSession or transcript."""

from __future__ import annotations

import math
from collections.abc import Callable, Mapping
from datetime import UTC, datetime

from tau_coding.session_manager import SessionManager
from tau_personal.runtime.host import HostSettings
from tau_personal.runtime.session_preview import display_preview

SESSIONS_PER_PAGE = 10


def _timestamp(value: float) -> float:
    return value if type(value) in {int, float} and math.isfinite(value) else float("-inf")


def _date(value: float) -> str:
    try:
        return datetime.fromtimestamp(value, UTC).strftime("%Y-%m-%d %H:%M")
    except (OSError, ValueError, OverflowError):
        return "时间未知"


def list_sessions_text(
    settings: HostSettings,
    *,
    numbers_for: Callable[[list[str]], Mapping[str, int]],
    page: int = 1,
    current_id: str | None = None,
    visible: Callable[[str], bool] | None = None,
) -> str:
    if type(page) is not int or not 1 <= page <= 999999:
        return "用法：/session 或 /session 正整数页码；用 /resume 编号恢复。"
    manager = SessionManager(settings.tau_paths)
    rows = {record.id: (record, False) for record in manager.list_sessions(cwd=settings.cwd)}
    for record in manager.list_archived_sessions(cwd=settings.cwd):
        rows.setdefault(record.id, (record, True))
    records = sorted(
        (row for key, row in rows.items() if visible is None or visible(key)),
        key=lambda row: _timestamp(row[0].updated_at),
        reverse=True,
    )
    count = len(records)
    if not count:
        return "本 Bot 当前工作目录尚无已索引会话；未打开 Agent 或扫描对话文件。"
    pages = (count + SESSIONS_PER_PAGE - 1) // SESSIONS_PER_PAGE
    if page > pages:
        return f"页码超出范围；共 {count} 个会话、{pages} 页。用 /session 1 查看。"
    numbers = numbers_for(
        [
            r.id
            for r, _ in sorted(records, key=lambda row: (_timestamp(row[0].created_at), row[0].id))
        ]
    )
    result = [
        f"会话列表：共 {count} 个，第 {page}/{pages} 页（更新时间 UTC）。",
        "编号固定，不随排序变化。用 /resume 编号恢复；范围为本 Bot 当前工作目录。",
    ]
    start = (page - 1) * SESSIONS_PER_PAGE
    for record, archived in records[start : start + SESSIONS_PER_PAGE]:
        identifier = f"#{numbers[record.id]}"
        flags = ("当前，" if record.id == current_id else "") + ("归档" if archived else "已索引")
        result.append(
            f"{identifier} [{flags}]\n   {display_preview(record.title)}"
            f"\n   {_date(record.updated_at)}"
        )
    if page > 1:
        result.append(f"上一页：/session {page - 1}")
    if page < pages:
        result.append(f"下一页：/session {page + 1}")
    if current_id is None:
        result.append("当前尚未打开原生会话。")
    return "\n".join(result)
