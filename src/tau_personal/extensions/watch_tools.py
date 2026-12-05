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
from tau_personal.extensions.health_summary import health_summary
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

    async def summary_execute(
        tool_call_id: str,
        arguments: Mapping[str, JSONValue],
        signal: ToolCancellationToken | None = None,
        on_update: ToolUpdateCallback | None = None,
    ) -> AgentToolResult:
        del tool_call_id, on_update
        day, uid = arguments.get("date"), arguments.get("user_id")
        if (
            set(arguments) - {"date", "user_id"}
            or not isinstance(day, str)
            or (uid is not None and not isinstance(uid, str))
        ):
            return _result("请提供 date（YYYY-MM-DD），并可选提供字符串 user_id。")
        if signal is not None and signal.is_cancelled():
            return _result("只读查询已取消。")
        try:
            return _result(await asyncio.to_thread(health_summary, root, day, uid))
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
    tau.register_tool(
        AgentTool(
            name="health_summary",
            label="腕表健康摘要",
            description=(
                "按本地 YYYY-MM-DD 查询指定用户的只读腕表上报摘要；date 必填，user_id 可选。"
                "多个用户先追问，不猜身份；今天状态先 watch_status，再调用本工具。"
                "步数/卡路里返回最新有效累计读数与时间，不逐条求和；"
                "仅在无回退/冲突且有两个有效时刻时给首末读数差，不等于真实日总量；不提供诊断。"
            ),
            parameters={
                "type": "object",
                "properties": {
                    "date": {
                        "type": "string",
                        "description": "本地日期 YYYY-MM-DD",
                        "pattern": r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$",
                    },
                    "user_id": {"type": "string", "description": "可选用户编号；多用户时先询问"},
                },
                "required": ["date"],
                "additionalProperties": False,
            },
            execute_fn=summary_execute,
            prompt_snippet="只读汇总本地腕表指标（非诊断）",
        )
    )
