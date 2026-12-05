"""Native Tau extension entry point: domain tools are never injected as builtins."""

from __future__ import annotations

import asyncio
import os
from collections.abc import Mapping
from pathlib import Path

from tau_agent.messages import TextContent
from tau_agent.tools import AgentTool, AgentToolResult, ToolCancellationToken, ToolUpdateCallback
from tau_agent.types import JSONValue
from tau_coding.extensions import ExtensionAPI
from tau_personal.extensions.watch_data import READ_ERROR, watch_status
from tau_personal.runtime.watch_environment import WATCH_ROOT_ENV


def _result(text: str) -> AgentToolResult:
    return AgentToolResult(content=[TextContent(text=text)])


def setup(tau: ExtensionAPI) -> None:
    configured = os.environ.get(WATCH_ROOT_ENV, "").strip()
    root = Path(configured) if configured else None

    async def status_execute(
        tool_call_id: str,
        arguments: Mapping[str, JSONValue],
        signal: ToolCancellationToken | None = None,
        on_update: ToolUpdateCallback | None = None,
    ) -> AgentToolResult:
        del tool_call_id, on_update
        if arguments:
            return _result("watch_status 不接受参数。")
        if signal is not None and signal.is_cancelled():
            return _result("只读查询已取消。")
        try:
            return _result(await asyncio.to_thread(watch_status, root))
        except Exception:
            return _result(READ_ERROR)

    tau.register_tool(
        AgentTool(
            name="watch_status",
            label="腕表采集状态",
            description=(
                "查询本地腕表采集状态与心跳；回答采集是否正常、今天状态等问题前先调用。"
                "不启停进程，不探测 PID，不读取原始数据库或凭证。"
            ),
            parameters={"type": "object", "properties": {}, "additionalProperties": False},
            execute_fn=status_execute,
            prompt_snippet="只读查询腕表采集心跳和设备状态",
        )
    )
