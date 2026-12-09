"""Read-only command handlers: same domain functions as tools, without an Agent turn."""

from __future__ import annotations

import asyncio
import re
from collections.abc import Callable
from datetime import date
from pathlib import Path
from typing import Literal

from tau_personal.extensions.health_summary import health_summary
from tau_personal.extensions.watch_data import NO_ROOT, READ_ERROR, UID, watch_status
from tau_personal.runtime.diagnostics import Diagnostic, Reason, Stage
from tau_personal.runtime.host import RunResult

QueryOperation = Literal["watch", "health", "waiting", "memory"]
WATCH_USAGE = "用法：/watch（无参数）；直接查看采集状态，不调用模型。"
WAITING_USAGE = "用法：/waiting 或 /waiting cancel t3（或 m12）；本地操作，不调用模型。"
HEALTH_USAGE = "用法：/health YYYY-MM-DD [用户编号]；多用户时需指定编号，不调用模型。"
QUERY_NOTICE = (
    "本地只读查询（未调用模型、不进入原生对话；结果经 Telegram 发送并保留在渠道记录中）。\n"
)


def health_arguments(text: str) -> tuple[str, str | None] | None:
    parts = text.split()
    if not 1 <= len(parts) <= 2 or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", parts[0]):
        return None
    try:
        date.fromisoformat(parts[0])
    except ValueError:
        return None
    if len(parts) == 2 and not UID.fullmatch(parts[1]):
        return None
    return parts[0], parts[1] if len(parts) == 2 else None


async def _read(function: Callable[[], str]) -> str:
    reading = asyncio.create_task(asyncio.to_thread(function))
    try:
        return await asyncio.shield(reading)
    except asyncio.CancelledError:
        # Cancellation cannot kill a thread. Drain it before admitting another read.
        while not reading.done():
            try:
                await asyncio.shield(reading)
            except asyncio.CancelledError:
                continue
            except Exception:
                break
        if not reading.cancelled():
            reading.exception()
        raise


async def execute_query(root: Path | None, kind: QueryOperation, text: str) -> RunResult:
    invalid = Diagnostic(Stage.REQUEST, Reason.INVALID)
    if kind not in {"watch", "health"}:
        return RunResult(False, "不支持此本地查询。", invalid)
    if kind == "watch" and text:
        return RunResult(False, WATCH_USAGE, invalid)
    args = health_arguments(text) if kind == "health" else None
    if kind == "health" and args is None:
        return RunResult(False, HEALTH_USAGE, invalid)
    if root is None:
        return RunResult(True, QUERY_NOTICE + NO_ROOT)
    try:
        if kind == "watch":
            result = await _read(lambda: watch_status(root))
        elif kind == "health" and args is not None:
            day, uid = args
            result = await _read(lambda: health_summary(root, day, uid))
        else:
            return RunResult(False, "不支持此本地查询。")
    except Exception:
        result = READ_ERROR
    return RunResult(
        result != READ_ERROR,
        QUERY_NOTICE + result,
        Diagnostic(Stage.REQUEST, Reason.QUERY_DATA) if result == READ_ERROR else None,
    )
