"""Read-only Telegram projection of Tau's persisted active-branch usage."""

from __future__ import annotations

import math
import os
import re
import stat
from collections.abc import Callable
from contextlib import ExitStack
from pathlib import Path

from tau_agent.session import SessionState, entries_from_json_lines
from tau_coding.session_manager import CodingSessionRecord, SessionManager, validate_session_id
from tau_coding.session_usage import RequestUsage, SessionUsage, collect_session_usage
from tau_personal.runtime.direct_queries import USAGE_HELP, parse_usage_limit
from tau_personal.runtime.host import HostSettings, RunResult
from tau_personal.runtime.memory_runtime import in_thread

MAX_USAGE_BYTES = 16 * 1024 * 1024
MAX_USAGE_ENTRIES = 20000
_MAX_TOOL_NAMES = 32
_TOOL_NAME = re.compile(r"[a-zA-Z0-9_.-]{1,64}")
_UNAVAILABLE = "无法读取会话记录（缺失、损坏或路径不安全）；未调用模型。"
_NO_HISTORY = "尚无会话记录；未调用模型。"
_NO_RATE = "未上报/不适用"
_KINDS = {"assistant": "对话", "compaction summary": "压缩摘要", "branch summary": "分支摘要"}
_STOPS = frozenset({"stop", "length", "toolUse", "error", "aborted", "-"})


class _UsageLimit(ValueError):
    pass


def _locations(settings: HostSettings) -> tuple[Path, Path]:
    data = settings.data_dir.resolve()
    sessions = data / "tau" / "sessions"
    project = sessions / settings.tau_paths.project_session_dir(settings.cwd).name
    if sessions.resolve() != sessions or project.resolve() != project:
        raise ValueError("Unsafe session directory")
    return sessions, project


def _list_records(settings: HostSettings) -> list[CodingSessionRecord]:
    sessions, project = _locations(settings)
    for path in (project / "index.jsonl", sessions / "index.jsonl", sessions / "archive.jsonl"):
        if path.is_symlink() or path.exists() and not path.is_file():
            raise ValueError("Unsafe session index")
    manager = SessionManager(settings.tau_paths)
    records = {row.id: row for row in manager.list_sessions(cwd=settings.cwd)}
    for row in manager.list_archived_sessions(cwd=settings.cwd):
        records.setdefault(row.id, row)
    return sorted(
        records.values(),
        key=lambda row: (row.updated_at if math.isfinite(row.updated_at) else -math.inf, row.id),
        reverse=True,
    )


def _read_active_usage(settings: HostSettings, record: CodingSessionRecord) -> SessionUsage:
    validate_session_id(record.id)
    sessions, project = _locations(settings)
    path = project / f"{record.id}.jsonl"
    # No alternate filename, project, or symlink is allowed by the transcript lookup.
    if record.cwd.resolve() != settings.cwd.resolve() or record.path.resolve() != path:
        raise ValueError("Unexpected transcript")
    if record.path.is_symlink():
        raise ValueError("Unsafe transcript")
    with ExitStack() as stack:
        dir_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        directory = os.open(sessions.parent.parent, dir_flags)
        stack.callback(os.close, directory)
        for name in ("tau", "sessions", project.name):
            directory = os.open(name, dir_flags, dir_fd=directory)
            stack.callback(os.close, directory)

        def open_at(name: str, flags: int) -> int:
            return os.open(name, flags | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)

        with open(path.name, "rb", opener=open_at) as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode):
                raise ValueError("Not a transcript file")
            if info.st_size > MAX_USAGE_BYTES:
                raise _UsageLimit
            data = stream.read(MAX_USAGE_BYTES + 1)
    if len(data) > MAX_USAGE_BYTES or data.count(b"\n") > MAX_USAGE_ENTRIES:
        raise _UsageLimit
    entries = entries_from_json_lines(data.decode("utf-8").split("\n"))
    return collect_session_usage(SessionState.from_entries(entries).entries)


def _rate(value: float | None) -> str:
    return _NO_RATE if value is None else f"{value:.1%}"


def _request_rate(request: RequestUsage) -> str:
    # RequestUsage.hit_rate alone returns 0 for unreported caching; use the
    # SessionUsage activity guard for a one-request display as well.
    observed = request.prompt > 0 and bool(request.cached or request.cache_write)
    return _rate(request.hit_rate if observed else None)


def _tool_counts(usage: SessionUsage) -> str:
    safe: list[tuple[str, int]] = []
    other = 0
    for name, count in sorted(usage.tool_calls):
        if len(safe) < _MAX_TOOL_NAMES and _TOOL_NAME.fullmatch(name):
            safe.append((name, count))
        else:
            other += count
    if other:
        safe.append(("其他", other))
    return ", ".join(f"{name}×{count}" for name, count in safe) or "无"


def _format_usage(
    usage: SessionUsage, *, short_id: str, current: bool, limit: int, memory: bool
) -> str:
    requests = usage.requests
    status = "当前活跃" if current else "最近保存"
    reasoning = sum(row.reasoning for row in requests)
    tools = sum(count for _, count in usage.tool_calls)
    recent = _request_rate(requests[-1]) if requests else _NO_RATE
    lines = [
        "本地会话统计（未调用模型、不写入原生对话；结果保留在 Telegram 渠道记录）。",
        f"会话 {short_id}｜{status}｜已保存的当前分支",
        f"模型请求/步骤 {len(requests)}｜工具调用 {tools}｜压缩 {usage.compactions}",
        f"工具频次：{_tool_counts(usage)}",
        f"Prompt {usage.total_prompt}：fresh={usage.total_fresh} cached={usage.total_cached} "
        f"cache_write={usage.total_cache_write}",
        f"Output {usage.total_output}" + (f"｜推理 reasoning={reasoning}" if reasoning else ""),
        f"缓存命中率：整体 {_rate(usage.hit_rate)}｜最近一轮 {recent}",
    ]
    if requests:
        lines.append(f"最近 {min(limit, len(requests))} 轮（UTC）：")
        for row in reversed(requests[-limit:]):
            kind = _KINDS.get(row.kind, "其他")
            stop = row.stop_reason if row.stop_reason in _STOPS else "-"
            detail = f"reason={row.reasoning} " if row.reasoning else ""
            lines.append(
                f"#{row.number} {row.timestamp} [{kind}] in={row.fresh} cached={row.cached} "
                f"out={row.output} {detail}hit={_request_rate(row)} stop={stop}"
            )
    else:
        lines.append("暂无已保存的模型请求。")
    if memory:
        lines.append("记忆门控/巩固辅助用量见 /memory stats。")
    return "\n".join(lines)


async def read_usage(
    settings: HostSettings, text: str, *, current_id: str | None, visible: Callable[[str], bool]
) -> RunResult:
    limit = parse_usage_limit(text)
    if limit is None:
        return RunResult(False, USAGE_HELP)
    try:
        records = await in_thread(lambda: _list_records(settings))
        record = next(
            (
                row
                for row in records
                if (current_id is None or row.id == current_id) and visible(row.id)
            ),
            None,
        )
        if record is None:
            return RunResult(
                current_id is None, _NO_HISTORY if current_id is None else _UNAVAILABLE
            )
        usage = await in_thread(lambda: _read_active_usage(settings, record))
        if not visible(record.id):
            return RunResult(False, _UNAVAILABLE)
        return RunResult(
            True,
            _format_usage(
                usage,
                short_id=record.id[:8],
                current=current_id is not None,
                limit=limit,
                memory=settings.memory is not None,
            ),
        )
    except _UsageLimit:
        return RunResult(False, "会话记录超过本地统计上限；未调用模型。")
    except Exception:
        # Native JSONL/index errors can contain paths or raw transcript text.
        return RunResult(False, _UNAVAILABLE)
