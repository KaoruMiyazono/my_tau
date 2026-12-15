"""The Telegram owner operations, separate from MCP tool and native slash dispatch."""

from __future__ import annotations

import asyncio
import re
from importlib.util import find_spec
from typing import TYPE_CHECKING

from tau_personal.runtime.direct_queries import MCP_USAGE, parse_mcp_command
from tau_personal.runtime.host import CodingSessionHost, HostSettings, RunResult

if TYPE_CHECKING:
    from extensions.tau_mcp.manager import McpServerManager
    from extensions.tau_mcp.types import McpConfig

_DISABLED = "未启用隔离只读 MCP。"
_NO_SESSION = "当前尚未打开会话，无活跃 MCP 连接可重连；发送普通消息后按需连接。"
_UNAVAILABLE = "MCP 配置不可用。"
_STATE = {
    "idle": "disconnected",
    "connected": "connected",
    "connecting": "connecting",
    "error": "error",
    "blocked": "blocked",
    "disabled": "disabled",
}


def _mcp_available() -> bool:
    try:
        return find_spec("mcp") is not None
    except (ImportError, ValueError):
        return False


def _read_config(settings: HostSettings) -> McpConfig | None:
    # Optional distribution. Do not import the adapter until the explicit command needs it.
    try:
        from extensions.tau_mcp.extension import load_headless_profile

        return load_headless_profile(
            settings.tau_paths.home, settings.tau_paths.agents_home, settings.cwd
        )
    except ImportError:
        return None


def _label(value: str) -> str:
    # Render only bounded identifiers; never emit an arbitrary label that resembles a URL,
    # environment assignment, or a multiline message.
    return value if re.fullmatch(r"[A-Za-z0-9_-]{1,128}", value) else "（名称不可显示）"


def _status(config: McpConfig | None, manager: McpServerManager | None) -> RunResult:
    header = "隔离只读 MCP 已启用。"
    if manager is None:
        header += "\n当前未打开会话（未建立连接）。"
    if config is None or not config.servers:
        return RunResult(False, f"{header}\n{_UNAVAILABLE}")
    lines = [header, "已配置服务和工具："]
    for name, server in sorted(config.servers.items()):
        state = _STATE.get(manager.get_status(name), "error") if manager else "disconnected"
        lines.append(f"- {_label(name)} [{state}]：" + "、".join(map(_label, server.include_tools)))
    return RunResult(True, "\n".join(lines))


async def run_mcp_command(
    settings: HostSettings,
    host: CodingSessionHost | None,
    text: str,
) -> RunResult:
    command = parse_mcp_command(text)
    if command is None:
        return RunResult(False, MCP_USAGE)
    if not settings.headless_mcp_enabled or not _mcp_available():
        return RunResult(False, _DISABLED)
    action, selected = command
    binding = host.mcp_binding if host is not None else None
    manager = binding.manager if binding is not None else None
    if action == "status":
        if host is None:
            return _status(_read_config(settings), None)
        if manager is None:
            return RunResult(False, _UNAVAILABLE)
        return _status(manager.config, manager)
    if host is None:
        return RunResult(False, _NO_SESSION)
    if binding is None or manager is None:
        return RunResult(False, _UNAVAILABLE)
    async with binding.refresh_lock:
        if binding.manager is not manager or host.mcp_binding is not binding:
            return RunResult(False, "当前会话已切换或关闭；未重连。")
        config = _read_config(settings)
        if config is None or not config.servers or not manager.config.servers:
            return RunResult(False, _UNAVAILABLE)
        if selected is not None and (
            selected not in config.servers or selected not in manager.config.servers
        ):
            return RunResult(False, "未知 MCP 服务；未重连。")
        if config != manager.config:
            return RunResult(False, "MCP 配置与当前会话不一致；请先重新打开会话，未重连。")
        lines = ["隔离只读 MCP 刷新结果（未调用模型）："]
        ok = True
        for name in [selected] if selected is not None else sorted(config.servers):
            if binding.manager is not manager or host.mcp_binding is not binding:
                lines.append("当前会话已切换或关闭；未继续重连。")
                ok = False
                break
            try:
                # Reuse the manager's per-server lock and owner-task transport. A live
                # connection refreshes metadata without disconnecting in-flight tool calls.
                async with asyncio.timeout(15):
                    connection = await manager.connect(
                        name, force_refresh=True, interactive_oauth=False
                    )
                lines.append(f"- {_label(name)}：成功（目录工具 {len(connection.tools)} 个）。")
            except Exception:
                lines.append(f"- {_label(name)}：失败（工具数未确认）。")
                ok = False
        return RunResult(ok, "\n".join(lines))
