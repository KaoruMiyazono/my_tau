"""Read native session metadata without opening a CodingSession or transcript."""

from __future__ import annotations

import math
import re
from datetime import UTC, datetime

from tau_coding.session_manager import SessionManager
from tau_personal.runtime.host import HostSettings

SESSIONS_PER_PAGE = 10


def _timestamp(value: float) -> float:
    return value if type(value) in {int, float} and math.isfinite(value) else float("-inf")


def _date(value: float) -> str:
    try:
        return datetime.fromtimestamp(value, UTC).strftime("%Y-%m-%d %H:%M")
    except (OSError, ValueError, OverflowError):
        return "时间未知"


def list_sessions_text(
    settings: HostSettings, *, page: int = 1, current_id: str | None = None
) -> str:
    if type(page) is not int or not 1 <= page <= 999999:
        return "用法：/session 或 /session 正整数页码；这里只列出，不切换/删除。"
    manager = SessionManager(settings.tau_paths)
    rows = {record.id: (record, False) for record in manager.list_sessions(cwd=settings.cwd)}
    for record in manager.list_archived_sessions(cwd=settings.cwd):
        rows.setdefault(record.id, (record, True))
    records = sorted(rows.values(), key=lambda row: _timestamp(row[0].updated_at), reverse=True)
    count = len(records)
    if not count:
        return "本 Bot 当前工作目录尚无已索引会话；未打开 Agent 或扫描对话文件。"
    pages = (count + SESSIONS_PER_PAGE - 1) // SESSIONS_PER_PAGE
    if page > pages:
        return f"页码超出范围；共 {count} 个会话、{pages} 页。用 /session 1 查看。"
    result = [
        f"原生会话列表：共 {count} 个，第 {page}/{pages} 页（更新时间 UTC）。",
        "范围：本 Bot 独立数据目录 + 当前工作目录，包含归档；仅列表，不切换/删除。",
    ]
    start = (page - 1) * SESSIONS_PER_PAGE
    for index, (record, archived) in enumerate(
        records[start : start + SESSIONS_PER_PAGE], start=start + 1
    ):
        # Our host generates UUIDs; arbitrary native custom IDs may contain private aliases.
        identifier = (
            record.id if re.fullmatch(r"[0-9a-f]{32}", record.id) else "原生自定义 ID（未展示）"
        )
        flags = ("当前，" if record.id == current_id else "") + ("归档" if archived else "已索引")
        result.append(f"{index}. {identifier} [{flags}]\n   {_date(record.updated_at)}")
    if page > 1:
        result.append(f"上一页：/session {page - 1}")
    if page < pages:
        result.append(f"下一页：/session {page + 1}")
    if current_id is None:
        result.append("当前尚未打开原生会话。")
    return "\n".join(result)
