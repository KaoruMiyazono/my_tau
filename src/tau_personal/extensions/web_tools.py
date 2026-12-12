"""Native passive Web monitoring tools; no collector/process or arbitrary-path API."""

import re
from collections.abc import Mapping

from tau_agent.messages import TextContent
from tau_agent.tools import (
    AgentTool,
    AgentToolResult,
    ToolCancellationToken,
    ToolExecutor,
    ToolUpdateCallback,
)
from tau_agent.types import JSONValue
from tau_coding.extensions import ExtensionAPI
from tau_personal.runtime.web_environment import current_tools

NAMES = frozenset({"x21_status", "x21_trend"})
FIELDS = frozenset(
    {
        "battery",
        "step",
        "celsius",
        "skin_temperature",
        "ambient_temperature",
        "spo2",
        "diastolic",
        "systolic",
        "heart",
        "stress",
        "fatigue",
        "stress_res",
        "adj_ability",
    }
)


def setup(api: ExtensionAPI) -> None:
    binding = current_tools()

    def executor(name: str) -> ToolExecutor:
        async def execute(
            tool_call_id: str,
            arguments: Mapping[str, JSONValue],
            signal: ToolCancellationToken | None = None,
            on_update: ToolUpdateCallback | None = None,
        ) -> AgentToolResult:
            try:
                if (
                    not binding.active
                    or not binding.permitted()
                    or not api.context.session_id
                    or signal is not None
                    and signal.is_cancelled()
                ):
                    raise ValueError()
                if name == "x21_status":
                    if arguments:
                        raise ValueError()
                    text = await binding.status()
                else:
                    uid, metric = arguments.get("user_id"), arguments.get("field")
                    if (
                        set(arguments) != {"user_id", "field"}
                        or not isinstance(uid, str)
                        or not re.fullmatch(r"[A-Za-z0-9]{1,64}", uid)
                        or not isinstance(metric, str)
                        or metric not in FIELDS
                    ):
                        raise ValueError()
                    text = await binding.trend(uid, metric)
                if (
                    not binding.active
                    or not binding.permitted()
                    or len(text.encode()) > 12000
                    or signal is not None
                    and signal.is_cancelled()
                ):
                    raise ValueError()
                _ = api.context.session_id
            except Exception:
                text = "只读监控查询未确认或参数无效；未输出原始异常，未执行采集/设备操作。"
            return AgentToolResult(content=[TextContent(text=text)])

        return execute

    metrics: list[JSONValue] = [metric for metric in sorted(FIELDS)]
    for name in sorted(NAMES):
        api.register_tool(
            AgentTool(
                name=name,
                label="只读监控概览" if name == "x21_status" else "只读设备趋势",
                description="仅在用户请求分析时只读查询；不能控制采集器、设备或文件。不是医疗诊断。",
                parameters={
                    "type": "object",
                    "properties": {}
                    if name == "x21_status"
                    else {
                        "user_id": {"type": "string"},
                        "field": {"type": "string", "enum": metrics},
                    },
                    "required": [] if name == "x21_status" else ["user_id", "field"],
                    "additionalProperties": False,
                },
                execute_fn=executor(name),
                execution_mode="sequential",
            )
        )
