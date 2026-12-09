"""Native opt-in Extension. setup/command are synchronous, all SQLite is off-loop."""

from __future__ import annotations

import asyncio
import hashlib
import json
from collections.abc import Mapping
from contextlib import suppress
from dataclasses import asdict
from uuid import uuid4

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
from tau_coding.extensions.api import (
    ExtensionCommandContext,
    ExtensionContext,
    InputEvent,
    InputHookResult,
    ToolResultHookEvent,
    ToolResultHookResult,
)
from tau_personal.memory import MemoryService
from tau_personal.memory.models import MemoryCode, MemoryFailure, Mutation
from tau_personal.runtime.memory_commands import (
    USAGE,
    cap_result,
    execute_command,
    failure_text,
    parse_command,
)
from tau_personal.runtime.memory_recall import recall, trusted_turn
from tau_personal.runtime.memory_runtime import current_binding

TOOL_NAMES = frozenset({"memory_save", "memory_manage", "memory_add_rule"})
SAVE_RULE = (
    "仅在用户明确要求记住/更正/删除时修改记忆；先 search 获取 ID 和版本再修改。"
    "规则工具只产生候选，必须由 owner 用 /memory confirm p编号 确认。"
    "不得自动保存瞬时健康指标、UID 名单、凭证或工具原文；长期健康基线仅显式保存。"
    "本地保存不等于保密：工具结果会进入当前模型与原生历史。规则不能覆盖安全要求。"
    "新记忆与更正后内容默认不自动外发；owner 须本地 /memory recall allow f编号 v版本 "
    "project（或 preference/background）授权。模型不得自行授予召回权限。"
    "memory_manage.search 也仅返回获准外发的记录；未命中不证明没保存，"
    "请 owner 本地 /memory search 核对。"
)


def setup(tau: ExtensionAPI) -> None:
    binding = current_binding()
    # Native setup precedes attaching session_view. The trusted prepare caller
    # validates the workspace before loading; recheck public context on each call.
    tau.add_prompt_section("Long-term Memory", SAVE_RULE + "\n\n" + binding.rules)
    jobs: set[asyncio.Task[None]] = set()
    active = True

    def key(call_id: str) -> str:
        # Public generation and session reads reject stale tool closures after reload.
        if (
            not active
            or binding.runtime.closed
            or not tau.context.session_id
            or not call_id
            or len(call_id) > 256
        ):
            raise MemoryFailure(MemoryCode.CLOSED)
        if tau.context.cwd.resolve() != binding.runtime.config.scope.workspace:
            raise MemoryFailure(MemoryCode.SCOPE_MISMATCH)
        return (
            "native:"
            + hashlib.sha256((tau.context.session_id + ":" + call_id).encode()).hexdigest()
        )

    def executor(name: str) -> ToolExecutor:
        async def run(
            tool_call_id: str,
            arguments: Mapping[str, JSONValue],
            signal: ToolCancellationToken | None = None,
            on_update: ToolUpdateCallback | None = None,
        ) -> AgentToolResult:
            del on_update
            try:
                operation_key = key(tool_call_id)
                if signal is not None and signal.is_cancelled():
                    raise MemoryFailure(MemoryCode.CLOSED)
                if name == "memory_save":
                    if set(arguments) != {"subject", "content"} or not all(
                        isinstance(v, str) for v in arguments.values()
                    ):
                        raise MemoryFailure(MemoryCode.INVALID)
                    request = Mutation(
                        "save", subject=str(arguments["subject"]), content=str(arguments["content"])
                    )
                elif name == "memory_add_rule":
                    if set(arguments) != {"rule"} or not isinstance(arguments["rule"], str):
                        raise MemoryFailure(MemoryCode.INVALID)
                    command = parse_command("rule " + arguments["rule"])
                    value = await binding.runtime.call(
                        lambda service: execute_command(service, command, key=operation_key)
                    )
                    return AgentToolResult(content=[TextContent(text=value)])
                else:
                    if set(arguments) - {
                        "action",
                        "kind",
                        "id",
                        "version",
                        "query",
                        "subject",
                        "content",
                    }:
                        raise MemoryFailure(MemoryCode.INVALID)
                    action, kind = arguments.get("action"), arguments.get("kind", "fact")
                    if action not in {"search", "update", "delete"} or kind not in {
                        "fact",
                        "episode",
                    }:
                        raise MemoryFailure(MemoryCode.INVALID)
                    if action == "search":
                        query = arguments.get("query", "")
                        if not isinstance(query, str) or not query.strip():
                            raise MemoryFailure(MemoryCode.INVALID)

                        def search(service: MemoryService) -> str:
                            hits = service.recall.search(query, facts_limit=8, episodes_limit=8)
                            items = hits.facts if kind == "fact" else hits.episodes
                            return json.dumps(
                                {
                                    "scope": "model_authorized_only",
                                    "matches": [asdict(item) for item in items],
                                    "notice": (
                                        "未展示未授权记录；空结果不证明本地没有保存，"
                                        "请 owner 本地 /memory search 核对。"
                                    ),
                                },
                                ensure_ascii=False,
                            )

                        value = await binding.runtime.call(search)
                        return AgentToolResult(content=[TextContent(text=cap_result(value))])
                    id, version = arguments.get("id"), arguments.get("version")
                    if type(id) is not int or kind == "fact" and type(version) is not int:
                        raise MemoryFailure(MemoryCode.INVALID)
                    subject, content = arguments.get("subject", ""), arguments.get("content", "")
                    if (
                        not isinstance(subject, str)
                        or not isinstance(content, str)
                        or action == "update"
                        and kind != "fact"
                    ):
                        raise MemoryFailure(MemoryCode.INVALID)
                    request = Mutation(
                        str(action),
                        kind=str(kind),
                        id=id,
                        version=version if type(version) is int else None,
                        subject=subject,
                        content=content,
                    )
                result = await binding.runtime.call(
                    lambda service: service.mutate(request, key=operation_key)
                )
                return AgentToolResult(
                    content=[TextContent(text=json.dumps(asdict(result), ensure_ascii=False))]
                )
            except Exception as error:
                return AgentToolResult(content=[TextContent(text=failure_text(error))])

        return run

    schemas: dict[str, dict[str, JSONValue]] = {
        "memory_save": {"subject": {"type": "string"}, "content": {"type": "string"}},
        "memory_add_rule": {"rule": {"type": "string"}},
        "memory_manage": {
            "action": {"type": "string", "enum": ["search", "update", "delete"]},
            "kind": {"type": "string", "enum": ["fact", "episode"]},
            "id": {"type": "integer", "minimum": 1},
            "version": {"type": "integer", "minimum": 1},
            "query": {"type": "string"},
            "subject": {"type": "string"},
            "content": {"type": "string"},
        },
    }
    for name, properties in schemas.items():
        tau.register_tool(
            AgentTool(
                name=name,
                label=name,
                description=SAVE_RULE,
                parameters={
                    "type": "object",
                    "properties": properties,
                    "required": list(properties) if name != "memory_manage" else ["action"],
                    "additionalProperties": False,
                },
                execute_fn=executor(name),
                execution_mode="sequential",
                prompt_snippet="显式本地记忆操作；规则仅候选，不自动确认",
            )
        )

    def command(args: str, ctx: ExtensionCommandContext) -> str:
        del ctx
        try:
            operation = parse_command(args)
            operation_key = key("command:" + uuid4().hex)
            if len(jobs) >= 8:
                return "本地记忆命令忙，请稍后重试；本条未执行。"

            async def execute() -> None:
                try:
                    if operation.action == "consolidate" and binding.consolidation is not None:
                        value = (
                            "巩固请求状态："
                            + await binding.consolidation.request(force=True)
                            + "；异步结果见 /memory stats。"
                        )
                    else:
                        value = await binding.runtime.call(
                            lambda service: execute_command(service, operation, key=operation_key)
                        )
                except Exception as error:
                    value = failure_text(error)
                if active:
                    with suppress(Exception):
                        tau.notify(value)

            task = asyncio.create_task(execute(), name="native-memory-command")
            jobs.add(task)
            task.add_done_callback(jobs.discard)
            return (
                "已排入本进程队列，尚未确认完成；启用并授权的巩固可能异步调用辅助模型。"
                if operation.action == "consolidate"
                else "已排入本进程本地队列，尚未确认完成；结果见通知。退出不恢复队列，不调用模型。"
            )
        except Exception:
            return USAGE

    async def shutdown(event: object, context: ExtensionContext) -> None:
        nonlocal active
        del event, context
        active = False
        if binding.consolidation is not None:
            binding.consolidation.accepting = False
        pending = tuple(jobs)
        for task in pending:
            task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)
        if binding.consolidation is not None:
            await binding.consolidation.aclose()

    async def settled(event: object, context: ExtensionContext) -> None:
        del event, context
        if active and binding.consolidation is not None:
            await binding.consolidation.request()

    async def compacted(event: object, context: ExtensionContext) -> None:
        del event, context
        if active and binding.consolidation is not None:
            await binding.consolidation.request(force=True)

    async def tool_result(event: object, context: ExtensionContext) -> ToolResultHookResult | None:
        del context
        if isinstance(event, ToolResultHookEvent) and event.tool_name in TOOL_NAMES:
            return ToolResultHookResult(content=cap_result(event.result.text))
        return None

    async def on_input(event: object, context: ExtensionContext) -> InputHookResult:
        if (
            not isinstance(event, InputEvent)
            or event.source != "interactive"
            or event.streaming_behavior is not None
            or not active
            or not binding.runtime.config.auto_recall
            or not trusted_turn(event.text)
            or event.text.lstrip().startswith("/")
        ):
            return InputHookResult()
        try:
            if (
                context.cwd.resolve() != binding.runtime.config.scope.workspace
                or not context.session_id
            ):
                return InputHookResult()
            if not trusted_turn(
                event.text,
                session_id=context.session_id,
                scope_key=binding.runtime.config.scope.key,
            ):
                return InputHookResult()
            result = await recall(binding.runtime, binding.gate, context.session_id, event.text)
            # Validate generation again after awaits. A broken sidebar must not
            # discard a successfully prepared recall or leak its contents.
            _ = context.session_id
            if not trusted_turn(event.text):
                return InputHookResult()
            with suppress(Exception):
                if context.ui.sidebar.supported:
                    context.ui.sidebar.set_section(
                        "memory",
                        title="Memory",
                        content=(
                            f"本轮召回：{result.status}；"
                            f"事实 {result.facts} / 事件 {result.episodes}。"
                        ),
                    )
            if result.text is not None:
                return InputHookResult(action="transform", text=result.text)
        except Exception:
            # Retrieval is auxiliary. Never emit exception/body/query/thinking.
            return InputHookResult()
        return InputHookResult()

    tau.on("input", on_input)
    tau.register_command(
        "memory", command, description="显式本地记忆操作；异步完成通知", usage=USAGE
    )
    tau.on("session_shutdown", shutdown)
    tau.on("agent_settled", settled)
    tau.on("compaction_end", compacted)
    tau.on("tool_result", tool_result)
