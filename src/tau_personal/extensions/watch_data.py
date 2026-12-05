"""Read-only watch data contract. Never imports collector code or opens its config/DB."""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

UID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}")
NO_ROOT = "尚未配置腕表数据根目录，请设置 runtime.watch_data_root。"
READ_ERROR = "腕表数据读取失败或格式不可用，请检查本地采集状态。"
_STATES = {
    "running": "运行中",
    "starting": "启动中",
    "connecting": "连接中",
    "connected": "已连接",
    "collecting": "采集中",
    "receiving": "接收中",
    "retained_received": "收到保留消息",
    "subscribed": "已订阅",
    "reconnecting": "重连中",
    "retrying": "重试中",
    "disconnected": "已断开",
    "stopping": "停止中",
    "stopped": "已停止",
    "stop_unconfirmed": "停止未确认",
    "error": "错误状态",
    "failed": "失败",
    "missing": "缺失",
    "not_started": "未启动",
    "waiting": "等待中",
    "disabled": "未启用",
}


def data_file(root: Path, *parts: str) -> Path:
    base = root.expanduser().resolve()
    candidate = base
    for part in parts:
        if not part or part in {".", ".."} or "/" in part or "\\" in part:
            raise ValueError("Invalid data component")
        candidate = candidate / part
        if candidate.is_symlink():
            raise ValueError("Symlink data is not supported")
    if not candidate.resolve().is_relative_to(base):
        raise ValueError("Data path escapes root")
    return candidate


def _json(root: Path, *parts: str) -> dict[str, Any] | None:
    try:
        path = data_file(root, *parts)
        if not path.is_file() or path.stat().st_size > 2 * 1024 * 1024:
            return None
        with path.open("r", encoding="utf-8-sig") as stream:
            result = json.load(stream)
        return result if isinstance(result, dict) else None
    except (OSError, ValueError, UnicodeError):
        return None


def _time(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        result = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return result.astimezone(UTC) if result.tzinfo is not None else None
    except ValueError:
        return None


def _age(value: object, now: datetime) -> str:
    parsed = _time(value)
    if parsed is None:
        return "更新时间未报告"
    minutes = (now - parsed).total_seconds() / 60
    if minutes < 0:
        return "更新时间在未来，时钟可能不一致"
    return f"{parsed.isoformat(timespec='seconds')}，距今 {minutes:.1f} 分钟" + (
        "（心跳/更新陈旧，不能确认仍在运行）" if minutes > 5 else ""
    )


def _state(value: object) -> str:
    return _STATES.get(value, "状态未识别") if isinstance(value, str) else "状态未报告"


def watch_status(root: Path | None, *, now: datetime | None = None) -> str:
    if root is None:
        return NO_ROOT
    now = now or datetime.now(UTC)
    try:
        process = _json(root, "state", "process.json")
        directory = data_file(root, "state")
        devices = (
            sorted(
                p.stem
                for p in directory.iterdir()
                if p.suffix == ".json" and p.name != "process.json" and UID.fullmatch(p.stem)
            )
            if directory.is_dir()
            else []
        )
        if process is None and not devices:
            return "当前没有采集进程或尚无数据（没有可用状态记录）。"
        result = ["腕表采集状态（仅依据状态记录，不探测 PID，不执行启停）："]
        if process is None:
            result.append("主进程：无可用状态文件，不能确认采集正常。")
        else:
            result.append(
                f"主进程：{_state(process.get('state'))}；"
                f"心跳{_age(process.get('heartbeat_utc'), now)}。"
            )
        for uid in devices[:512]:
            state = _json(root, "state", uid + ".json")
            if state is None:
                result.append(f"设备 {uid}：状态文件缺失/损坏，无法判断。")
                continue
            messages = state.get("messages")
            count = str(messages) if type(messages) is int and 0 <= messages <= 10**15 else "未报告"
            result.append(
                f"设备 {uid}：{_state(state.get('state'))}；消息 {count} 条；"
                f"{_age(state.get('updated_utc'), now)}。"
            )
        if len(devices) > 512:
            result.append("设备状态超过只读展示上限，未展示全部。")
        return "\n".join(result)
    except Exception:
        return READ_ERROR
