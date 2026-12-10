"""Native ExtensionAPI tools for explicitly enabled, run-scoped platform tasks."""

from __future__ import annotations

import hashlib
from collections.abc import Mapping
from datetime import datetime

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
from tau_personal.runtime.alwayson_environment import current_binding, require_run
from tau_personal.runtime.diagnostics import (
    Diagnostic,
    Reason,
    SafeFailure,
    Stage,
    exception_diagnostic,
)
from tau_personal.runtime.scheduling import schedule_spec
from tau_personal.runtime.timers import iso_utc
from tau_personal.runtime.timezones import parse_zone
from tau_personal.runtime.waiting import cancel_waiting, format_waiting_text, list_waiting

TOOL_NAMES = frozenset({"schedule_task", "list_waiting", "cancel_waiting"})
MAX_PENDING_TIMERS = 128


def _result(text: str) -> AgentToolResult:
    return AgentToolResult(content=[TextContent(text=text)])


def setup(tau: ExtensionAPI) -> None:
    binding = current_binding()

    async def execute(
        name: str,
        call_id: str,
        arguments: Mapping[str, JSONValue],
        signal: ToolCancellationToken | None,
    ) -> AgentToolResult:
        try:
            lease = require_run(binding)
            assert binding is not None
            if signal is not None and signal.is_cancelled():
                return _result("操作已取消；未继续处理新的平台修改。")
            if name == "list_waiting":
                if arguments:
                    raise ValueError("No arguments expected")
                return _result(
                    format_waiting_text(
                        list_waiting(binding.store, route=lease.route), binding.zone
                    )
                )
            if name == "cancel_waiting":
                if set(arguments) != {"id"} or not isinstance(arguments["id"], str):
                    raise ValueError("Invalid waiting arguments")
                return _result(
                    cancel_waiting(
                        binding.store, arguments["id"], wake=binding.wake, route=lease.route
                    )
                )
            if set(arguments) - {"when", "note", "repeat", "interval_minutes", "isolated"} or not {
                "when",
                "note",
            } <= set(arguments):
                raise ValueError("Invalid scheduling arguments")
            if not isinstance(call_id, str) or not call_id or len(call_id) > 256:
                raise ValueError("Invalid tool call identity")
            key = f"run:{lease.run_id}:timer:" + hashlib.sha256(call_id.encode("utf-8")).hexdigest()
            existing = binding.store.timer_for_key(key)
            if existing is not None:
                return _result(
                    f"该调用已处理：t{existing.id}；状态 {existing.status}。未重复创建。"
                )
            now = binding.now()
            spec = schedule_spec(
                arguments["when"],
                arguments["note"],
                arguments.get("repeat", ""),
                arguments.get("interval_minutes", 0),
                arguments.get("isolated"),
                now=now,
                zone_name=binding.zone,
            )
            if (
                binding.store.db.execute(
                    "SELECT COUNT(*) FROM timers WHERE status='pending'"
                ).fetchone()[0]
                >= MAX_PENDING_TIMERS
            ):
                return _result("待触发定时任务已达 128 项；请先取消不需要的任务。未新建。")
            ident = binding.store.insert_timer(
                created_at=iso_utc(now),
                due_at=spec.due_at,
                note=spec.note,
                idempotency_key=key,
                session_mode=spec.session_mode,
                repeat=spec.repeat,
                interval_minutes=spec.interval_minutes,
                local_time=spec.local_time,
                zone=spec.zone,
                route=lease.route,
            )
            if ident is None:
                raise SafeFailure(Diagnostic(Stage.STATE, Reason.STORAGE))
            # Commit precedes wake; a callback failure never rolls back an existing timer.
            try:
                binding.wake()
            except Exception as error:
                raise SafeFailure(exception_diagnostic(error, Stage.STATE)) from None
            local = (
                datetime.fromisoformat(spec.due_at)
                .astimezone(parse_zone(spec.zone))
                .isoformat(timespec="seconds")
            )
            return _result(
                f"已建立 t{ident}，下次 {local}；规则时区 {spec.zone}；会话 {spec.session_mode}。"
                + ("重复由平台维护，不要再次建立下一次。" if spec.repeat else "单次任务。")
                + "届时会调用模型，可能产生费用；需要通知时会返回任务原会话。"
            )
        except ValueError:
            return _result(
                "参数无效：when 须为未来一年内的完整 ISO 日期时间（含 T）；"
                "重复规则/间隔/备注须有效，DST 不存在时刻不接受。未新建。"
            )
        except Exception as error:
            return _result(
                exception_diagnostic(error, Stage.STATE).status_text()
                + "若提交后通知失败，请先 list_waiting 核对，不要换调用编号重建。"
            )

    def executor(name: str) -> ToolExecutor:
        async def run(
            tool_call_id: str,
            arguments: Mapping[str, JSONValue],
            signal: ToolCancellationToken | None = None,
            on_update: ToolUpdateCallback | None = None,
        ) -> AgentToolResult:
            del on_update
            return await execute(name, tool_call_id, arguments, signal)

        return run

    tau.register_tool(
        AgentTool(
            name="schedule_task",
            label="建立定时任务",
            description=(
                "建立未来一年内任务。when 为 ISO 本地日期时间；daily/weekdays 保存规则时区，"
                "interval 为 5–1440 分钟。未明确授权不要擅自建立巡检。重复任务不要再建下一次。"
            ),
            parameters={
                "type": "object",
                "properties": {
                    "when": {"type": "string"},
                    "note": {"type": "string"},
                    "repeat": {"type": "string", "enum": ["", "daily", "weekdays", "interval"]},
                    "interval_minutes": {"type": "integer", "minimum": 5, "maximum": 1440},
                    "isolated": {"type": "boolean"},
                },
                "required": ["when", "note"],
                "additionalProperties": False,
            },
            execute_fn=executor("schedule_task"),
            execution_mode="sequential",
            prompt_snippet="显式授权后建立未来定时任务（可能有模型用量和 Telegram 通知）",
        )
    )
    other_tools: list[tuple[str, str, dict[str, JSONValue]]] = [
        (
            "list_waiting",
            "查询待办",
            {"type": "object", "properties": {}, "additionalProperties": False},
        ),
        (
            "cancel_waiting",
            "取消待办",
            {
                "type": "object",
                "properties": {"id": {"type": "string"}},
                "required": ["id"],
                "additionalProperties": False,
            },
        ),
    ]
    for name, label, parameters in other_tools:
        tau.register_tool(
            AgentTool(
                name=name,
                label=label,
                description="查询或取消平台待办；不读取待发消息正文，不撤回已发送内容。",
                parameters=parameters,
                execute_fn=executor(name),
                execution_mode="sequential",
                prompt_snippet=label,
            )
        )
