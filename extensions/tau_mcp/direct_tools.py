"""Direct-tool promotion for MCP servers configured with `directTools`."""

from __future__ import annotations

from collections.abc import Mapping

from tau_agent.messages import TextContent
from tau_agent.tools import AgentTool, AgentToolResult, ToolCancellationToken, ToolUpdateCallback
from tau_agent.types import JSONValue

from .manager import McpServerManager
from .proxy_tool import convert_mcp_call_result
from .types import CachedTool, ServerConfig


# 判断某个缓存工具是否应提升为模型可直接调用的一级工具
def _should_promote_tool(server: ServerConfig, tool: CachedTool, global_direct: bool) -> bool:
    spec = server.direct_tools
    if isinstance(spec, bool):
        return spec or global_direct
    return tool.original_name in spec or tool.name in spec


# 为单个缓存的 MCP 工具构造对应的原生 AgentTool
def _make_direct_tool(
    manager: McpServerManager,
    server_name: str,
    tool_meta: CachedTool,
) -> AgentTool:
    parameters: Mapping[str, JSONValue] = (
        tool_meta.input_schema
        if isinstance(tool_meta.input_schema, Mapping)
        else {"type": "object", "properties": {}}
    )

    # 执行直调 MCP 工具：检查取消、桥接进度、调用服务端并做输出截断护栏
    async def _execute(
        tool_call_id: str,
        arguments: Mapping[str, JSONValue],
        signal: ToolCancellationToken | None = None,
        on_update: ToolUpdateCallback | None = None,
    ) -> AgentToolResult:
        del tool_call_id
        if signal is not None and signal.is_cancelled():
            return AgentToolResult(
                content=[TextContent(text=f"MCP tool '{tool_meta.name}' cancelled.")],
                details={"cancelled": True},
            )

        # 将 MCP 服务端推送的进度通知转发给 Tau TUI 实时进度行
        async def _on_progress(progress: float, total: float | None, message: str | None) -> None:
            if on_update is None:
                return
            ratio = f"{progress}/{total}" if total is not None else f"{progress}"
            prefix = f"{server_name}/{tool_meta.original_name}"
            msg = f"{prefix}: {message} ({ratio})" if message else f"{prefix}: {ratio}"
            on_update(AgentToolResult(content=[TextContent(text=msg)]))

        try:
            raw_result = await manager.call_tool(
                server_name,
                tool_meta.original_name,
                dict(arguments),
                progress_callback=_on_progress if on_update is not None else None,
            )
        except Exception as exc:
            return AgentToolResult(
                content=[TextContent(text=f"MCP tool '{tool_meta.name}' failed: {exc}")],
                details={
                    "mode": "direct",
                    "server": server_name,
                    "tool": tool_meta.name,
                    "error": str(exc),
                },
            )

        return convert_mcp_call_result(
            raw_result,
            server_name=server_name,
            tool_name=tool_meta.name,
            max_chars=manager.config.settings.output_guard_max_chars,
        )

    # 在 TUI 中将直调工具调用渲染为紧凑单行
    def _render_call(arguments: Mapping[str, JSONValue]) -> str | None:
        if not arguments:
            return f"▸ {tool_meta.name}()"
        keys = ", ".join(list(arguments)[:3])
        suffix = ", ..." if len(arguments) > 3 else ""
        return f"▸ {tool_meta.name}({keys}{suffix})"

    # 在 TUI 中按折叠/展开状态渲染工具执行结果
    def _render_result(result: AgentToolResult, *, expanded: bool) -> str | None:
        text = result.text.strip()
        if not text:
            return None
        if expanded:
            return text
        lines = text.splitlines()
        first = lines[0][:160]
        if len(lines) > 1:
            return f"{first} [dim](+{len(lines) - 1} lines)[/dim]"
        return first

    desc = tool_meta.description or f"MCP tool '{tool_meta.original_name}' from '{server_name}'."
    snippet = desc.splitlines()[0][:120]
    return AgentTool(
        name=tool_meta.name,
        label=tool_meta.name,
        description=desc,
        parameters=parameters,
        execute_fn=_execute,
        prompt_snippet=snippet,
        render_call=_render_call,
        render_result=_render_result,
    )


# 扫描已缓存目录，批量生成所有启用 directTools 的一级 AgentTool
def build_direct_tools(manager: McpServerManager) -> list[AgentTool]:
    """Build first-class ``AgentTool``s for cached MCP tools opted into ``directTools``."""
    global_direct = manager.config.settings.direct_tools
    promoted: list[AgentTool] = []
    seen_names: set[str] = {"mcp"}

    for server_name, tools in sorted(manager.get_catalog().items()):
        server_cfg = manager.config.servers.get(server_name)
        if server_cfg is None or server_cfg.disabled:
            continue
        for tool_meta in tools:
            if not _should_promote_tool(server_cfg, tool_meta, global_direct):
                continue
            if tool_meta.name in seen_names:
                continue
            seen_names.add(tool_meta.name)
            promoted.append(_make_direct_tool(manager, server_name, tool_meta))

    return promoted
