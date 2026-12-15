"""The single `mcp` proxy AgentTool, result conversion, output guard, and renderers."""

from __future__ import annotations

import json
import tempfile
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from tau_agent.messages import ImageContent, TextContent
from tau_agent.tools import AgentTool, AgentToolResult, ToolCancellationToken, ToolUpdateCallback
from tau_agent.types import JSONValue

from .manager import McpServerManager
from .search import resolve_tool_name, search_tools

_SCHEMA_COMBINATORS = frozenset(
    {"$ref", "allOf", "anyOf", "oneOf", "not", "if", "dependentRequired"}
)

MCP_TOOL_PARAMETERS: dict[str, JSONValue] = {
    "type": "object",
    "properties": {
        "server": {
            "type": "string",
            "description": "List tools for a server, or scope search/describe/call to one server.",
        },
        "search": {
            "type": "string",
            "description": "Search cached MCP tools by space-separated keywords or regex.",
        },
        "regex": {
            "type": "boolean",
            "description": "Treat `search` as a regular expression.",
        },
        "limit": {
            "type": "integer",
            "description": "Max search results per page (default 12).",
        },
        "offset": {
            "type": "integer",
            "description": "Pagination offset for `search`.",
        },
        "describe": {
            "type": "string",
            "description": "Show full parameter schema and annotations for an MCP tool.",
        },
        "instructions": {
            "type": "string",
            "description": "Show server-provided usage instructions for a server.",
        },
        "connect": {
            "type": "string",
            "description": "Connect or refresh an MCP server and update its cached tool catalog.",
        },
        "tool": {
            "type": "string",
            "description": "MCP tool name to execute (exact or fuzzy hyphen/underscore match).",
        },
        "args": {
            "description": "Arguments for `tool` (JSON object or JSON string).",
        },
        "resources": {
            "type": "string",
            "description": "List cached MCP resources exposed by a server.",
        },
        "readResource": {
            "type": "string",
            "description": "Read an MCP resource by URI (requires `server`).",
        },
        "prompts": {
            "type": "string",
            "description": "List cached MCP prompt templates exposed by a server.",
        },
        "getPrompt": {
            "type": "string",
            "description": "Render an MCP prompt template (requires `server`, optional `args`).",
        },
    },
}


# 从工具参数字典中安全提取可选字符串字段
def _opt_str(arguments: Mapping[str, JSONValue], key: str) -> str | None:
    value = arguments.get(key)
    return value if isinstance(value, str) else None


# 从工具参数字典中安全提取可选整数字段（排除布尔值）
def _opt_int(arguments: Mapping[str, JSONValue], key: str, default: int) -> int:
    value = arguments.get(key)
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    return default


# 从顶层 JSON Schema 生成简明参数签名（如 (query, limit?)）
def _format_top_level_params(schema: Mapping[str, JSONValue] | None) -> str:
    if not isinstance(schema, Mapping):
        return ""
    if any(k in schema for k in _SCHEMA_COMBINATORS):
        return ""
    props = schema.get("properties")
    if not isinstance(props, Mapping):
        return "()" if schema.get("type") == "object" else ""
    raw_req = schema.get("required")
    required = set(raw_req) if isinstance(raw_req, list) else set()
    ordered = [k for k in props if k in required] + [f"{k}?" for k in props if k not in required]
    return f"({', '.join(ordered)})"


# Output Guard：超长文本截断返回并将完整内容落盘到临时文件
def _guard_text(text: str, max_chars: int, *, label: str) -> tuple[str, str | None]:
    if len(text) <= max_chars:
        return text, None
    out_dir = Path(tempfile.gettempdir()) / "tau_mcp_outputs"
    out_dir.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        mode="w",
        encoding="utf-8",
        prefix=f"{label}_",
        suffix=".txt",
        dir=out_dir,
        delete=False,
    ) as fh:
        fh.write(text)
        saved_path = fh.name
    truncated = (
        f"{text[:max_chars]}\n\n"
        f"[MCP output truncated at {max_chars} chars (total {len(text)} chars). "
        f"Full output saved to: {saved_path}]"
    )
    return truncated, saved_path


# 将 MCP CallToolResult（文本/图片/嵌入资源）转换为 Tau AgentToolResult
def convert_mcp_call_result(
    raw_result: Any,
    *,
    server_name: str,
    tool_name: str,
    max_chars: int,
) -> AgentToolResult:
    blocks: list[TextContent | ImageContent] = []
    text_parts: list[str] = []

    raw_content = getattr(raw_result, "content", None) or []
    for item in raw_content:
        item_type = getattr(item, "type", None)
        if item_type == "text":
            text = getattr(item, "text", "")
            if isinstance(text, str) and text:
                text_parts.append(text)
        elif item_type == "image":
            data = getattr(item, "data", "")
            mime_type = getattr(item, "mime_type", None) or getattr(item, "mimeType", "image/png")
            if isinstance(data, str) and data:
                blocks.append(ImageContent(data=data, mime_type=str(mime_type)))
        elif item_type == "resource":
            resource = getattr(item, "resource", None)
            uri = getattr(resource, "uri", "resource")
            res_text = getattr(resource, "text", None)
            if isinstance(res_text, str):
                text_parts.append(f"[Resource: {uri}]\n{res_text}")
            else:
                text_parts.append(f"[Binary resource: {uri}]")
        else:
            text_parts.append(str(item))

    structured = getattr(raw_result, "structured_content", None)
    if structured is None:
        structured = getattr(raw_result, "structuredContent", None)
    if structured is not None and not text_parts:
        text_parts.append(json.dumps(structured, indent=2, ensure_ascii=False))

    combined_text = "\n\n".join(text_parts) if text_parts else "(empty MCP tool result)"
    guarded_text, saved_path = _guard_text(
        combined_text, max_chars, label=f"{server_name}_{tool_name}"
    )
    blocks.insert(0, TextContent(text=guarded_text))

    is_error = bool(getattr(raw_result, "is_error", False) or getattr(raw_result, "isError", False))
    details: dict[str, JSONValue] = {
        "mode": "call",
        "server": server_name,
        "tool": tool_name,
        "isError": is_error,
    }
    if saved_path is not None:
        details["savedOutputPath"] = saved_path
    return AgentToolResult(content=blocks, details=details)


# 生成所有已配置 MCP 服务器的状态总览结果
def _format_status(manager: McpServerManager) -> AgentToolResult:
    servers = manager.config.servers
    if not servers:
        return AgentToolResult(
            content=[
                TextContent(
                    text=(
                        "No MCP servers configured. Add servers to .mcp.json "
                        "or ~/.config/mcp/mcp.json and run /reload."
                    )
                )
            ],
            details={"mode": "status", "serverCount": 0},
        )

    lines = ["MCP Servers:"]
    for name, cfg in sorted(servers.items()):
        status = manager.get_status(name)
        tools = manager.get_server_tools(name)
        tool_info = f"{len(tools)} tools" if tools is not None else "uncached"
        transport = cfg.resolved_transport or "invalid"
        suffix = ""
        block_reason = manager.is_server_blocked(cfg)
        if block_reason:
            suffix = f" ({block_reason})"
        elif status == "error":
            err = manager.get_error(name)
            if err:
                suffix = f" ({err})"
        lines.append(f"- {name}: {status} [{transport}, {cfg.lifecycle}] — {tool_info}{suffix}")

    if manager.config.diagnostics:
        lines.append("")
        lines.append("Config diagnostics:")
        for diag in manager.config.diagnostics:
            lines.append(f"- {diag}")

    return AgentToolResult(
        content=[TextContent(text="\n".join(lines))],
        details={
            "mode": "status",
            "serverCount": len(servers),
            "connectedCount": manager.connected_count(),
            "cachedToolCount": manager.cached_tool_count(),
        },
    )


# 生成单个 MCP 服务器的工具签名列表与 instructions 预览
def _format_server_tools(manager: McpServerManager, server_name: str) -> AgentToolResult:
    cfg = manager.config.servers.get(server_name)
    if cfg is None:
        known = ", ".join(sorted(manager.config.servers)) or "(none)"
        return AgentToolResult(
            content=[TextContent(text=f"Unknown MCP server '{server_name}'. Configured: {known}")],
            details={"mode": "server", "error": "unknown_server", "server": server_name},
        )
    block_reason = manager.is_server_blocked(cfg)
    if block_reason is not None:
        return AgentToolResult(
            content=[TextContent(text=f"MCP server '{server_name}' is blocked: {block_reason}")],
            details={"mode": "server", "error": "blocked", "server": server_name},
        )

    tools = manager.get_server_tools(server_name)
    if tools is None:
        return AgentToolResult(
            content=[
                TextContent(
                    text=(
                        f"Server '{server_name}' has no cached tool metadata yet. "
                        f'Call mcp({{"connect": "{server_name}"}}) to discover its tools.'
                    )
                )
            ],
            details={"mode": "server", "server": server_name, "cached": False},
        )

    lines = [f"Server '{server_name}' ({manager.get_status(server_name)}, {len(tools)} tools):"]
    if cfg.description:
        lines.append(f"Description: {cfg.description}")
    instructions = manager.get_instructions(server_name)
    if instructions:
        preview = instructions if len(instructions) <= 300 else f"{instructions[:297]}..."
        lines.append(f"Instructions: {preview}")
    for tool in tools:
        sig = _format_top_level_params(tool.input_schema)
        first_line = tool.description.splitlines()[0] if tool.description else ""
        desc = f" — {first_line}" if first_line else ""
        lines.append(f"- {tool.name}{sig}{desc}")

    return AgentToolResult(
        content=[TextContent(text="\n".join(lines))],
        details={"mode": "server", "server": server_name, "toolCount": len(tools)},
    )


# 生成单个工具的完整描述、注解提示与 JSON Schema（首次 describe 同 server 时附带 instructions）
def _format_describe(
    manager: McpServerManager,
    tool_name: str,
    *,
    server_filter: str | None,
    seen_instructions: set[str] | None = None,
) -> AgentToolResult:
    matches, suggestions = resolve_tool_name(
        tool_name,
        manager.get_catalog(),
        server_filter=server_filter,
    )
    if not matches:
        hint = f" Did you mean: {', '.join(suggestions)}?" if suggestions else ""
        json_suggestions: list[JSONValue] = list(suggestions)
        return AgentToolResult(
            content=[TextContent(text=f"MCP tool '{tool_name}' not found.{hint}")],
            details={"mode": "describe", "error": "not_found", "suggestions": json_suggestions},
        )
    if len(matches) > 1:
        options = ", ".join(f"{srv}/{tool.name}" for srv, tool in matches)
        return AgentToolResult(
            content=[
                TextContent(
                    text=(
                        f"Ambiguous MCP tool '{tool_name}' matches: {options}. "
                        "Pass `server` to disambiguate."
                    )
                )
            ],
            details={"mode": "describe", "error": "ambiguous"},
        )

    server_name, tool = matches[0]
    lines = [f"{tool.name} (server: {server_name}, original: {tool.original_name})"]
    if tool.description:
        lines.append(tool.description)
    if tool.annotations is not None:
        tags = tool.annotations.summary_tags()
        if tags:
            lines.append(f"Hints: {', '.join(tags)}")
    if tool.input_schema is not None:
        lines.append("Input Schema:")
        lines.append(json.dumps(tool.input_schema, indent=2, ensure_ascii=False))
    else:
        lines.append("Input Schema: (none)")

    instructions = manager.get_instructions(server_name)
    if instructions and seen_instructions is not None and server_name not in seen_instructions:
        seen_instructions.add(server_name)
        lines.append("")
        lines.append("Server Instructions:")
        lines.append(instructions)

    guarded, saved_path = _guard_text(
        "\n".join(lines),
        manager.config.settings.output_guard_max_chars,
        label=f"describe_{tool.name}",
    )
    details: dict[str, JSONValue] = {"mode": "describe", "server": server_name, "tool": tool.name}
    if saved_path is not None:
        details["savedOutputPath"] = saved_path
    return AgentToolResult(content=[TextContent(text=guarded)], details=details)


# 在 TUI 中将 mcp 代理调用渲染为带子命令的紧凑单行
def _render_mcp_call(arguments: Mapping[str, JSONValue]) -> str | None:
    tool_arg = _opt_str(arguments, "tool")
    if tool_arg:
        return f"▸ mcp call {tool_arg}"
    search_arg = _opt_str(arguments, "search")
    if search_arg:
        return f"▸ mcp search {search_arg!r}"
    describe_arg = _opt_str(arguments, "describe")
    if describe_arg:
        return f"▸ mcp describe {describe_arg}"
    connect_arg = _opt_str(arguments, "connect")
    if connect_arg:
        return f"▸ mcp connect {connect_arg}"
    instructions_arg = _opt_str(arguments, "instructions")
    if instructions_arg:
        return f"▸ mcp instructions {instructions_arg}"
    resources_arg = _opt_str(arguments, "resources")
    if resources_arg:
        return f"▸ mcp resources {resources_arg}"
    read_res_arg = _opt_str(arguments, "readResource")
    if read_res_arg:
        return f"▸ mcp readResource {read_res_arg}"
    prompts_arg = _opt_str(arguments, "prompts")
    if prompts_arg:
        return f"▸ mcp prompts {prompts_arg}"
    get_prompt_arg = _opt_str(arguments, "getPrompt")
    if get_prompt_arg:
        return f"▸ mcp prompt {get_prompt_arg}"
    server_arg = _opt_str(arguments, "server")
    if server_arg:
        return f"▸ mcp server {server_arg}"
    return "▸ mcp status"


# 在 TUI 中按折叠/展开状态渲染 mcp 代理返回结果
def _render_mcp_result(result: AgentToolResult, *, expanded: bool) -> str | None:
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


# 构造单一低上下文的 mcp 代理 AgentTool
def _build_headless_tool(manager: McpServerManager) -> AgentTool:
    async def execute(
        tool_call_id: str,
        arguments: Mapping[str, JSONValue],
        signal: ToolCancellationToken | None = None,
        on_update: ToolUpdateCallback | None = None,
    ) -> AgentToolResult:
        del tool_call_id, on_update

        def deny(text: str) -> AgentToolResult:
            return AgentToolResult(content=[TextContent(text=text)], details={"isError": True})

        if signal is not None and signal.is_cancelled():
            return deny("MCP call cancelled before execution.")
        if not arguments:
            tools = [
                f"{name}/{tool}"
                for name, cfg in sorted(manager.config.servers.items())
                for tool in cfg.include_tools
            ]
            text = (
                "Configured read-only MCP tools:\n" + "\n".join(tools)
                if tools
                else "MCP profile unavailable."
            )
            return AgentToolResult(content=[TextContent(text=text)])
        server, tool = _opt_str(arguments, "server"), _opt_str(arguments, "tool")
        args = arguments.get("args", {})
        cfg = manager.config.servers.get(server) if server else None
        if (
            cfg is None
            or tool is None
            or tool not in cfg.include_tools
            or arguments.keys() - {"server", "tool", "args"}
            or not isinstance(args, dict)
        ):
            return deny("MCP call denied by the isolated profile.")
        try:
            result = await manager.call_tool(cfg.name, tool, args, require_read_only=True)
        except PermissionError:
            return deny("MCP call denied: tool requires approval or is not declared read-only.")
        except Exception:
            return deny("MCP request failed; external execution may be unknown.")
        return convert_mcp_call_result(
            result,
            server_name=cfg.name,
            tool_name=tool,
            max_chars=manager.config.settings.output_guard_max_chars,
        )

    return AgentTool(
        name="mcp",
        label="MCP",
        description=(
            "Use {} to list the configured read-only MCP tools. "
            "Invoke a tool with the exact server and tool names and an optional args object."
        ),
        parameters={
            "type": "object",
            "properties": {
                "server": {"type": "string"},
                "tool": {"type": "string"},
                "args": {"type": "object"},
            },
            "anyOf": [{"maxProperties": 0}, {"required": ["server", "tool"]}],
            "additionalProperties": False,
        },
        execute_fn=execute,
    )


def build_mcp_proxy_tool(manager: McpServerManager, *, headless_profile: bool = False) -> AgentTool:
    if headless_profile:
        return _build_headless_tool(manager)
    """Construct the single low-context ``mcp`` proxy ``AgentTool``."""
    seen_instructions: set[str] = set()

    # 代理工具主分发函数：按参数路由到 connect/instructions/search/describe/call/resources/status
    async def execute_mcp(
        tool_call_id: str,
        arguments: Mapping[str, JSONValue],
        signal: ToolCancellationToken | None = None,
        on_update: ToolUpdateCallback | None = None,
    ) -> AgentToolResult:
        del tool_call_id
        if signal is not None and signal.is_cancelled():
            return AgentToolResult(
                content=[TextContent(text="MCP call cancelled before execution.")],
                details={"cancelled": True},
            )

        server_filter = _opt_str(arguments, "server")
        connect_target = _opt_str(arguments, "connect")
        instructions_target = _opt_str(arguments, "instructions")
        search_query = _opt_str(arguments, "search")
        describe_target = _opt_str(arguments, "describe")
        tool_target = _opt_str(arguments, "tool")
        resources_target = _opt_str(arguments, "resources")
        read_resource_uri = _opt_str(arguments, "readResource")
        prompts_target = _opt_str(arguments, "prompts")
        get_prompt_name = _opt_str(arguments, "getPrompt")

        # 1. Connect / refresh server
        if connect_target:
            try:
                conn = await manager.connect(connect_target, force_refresh=True)
            except Exception as exc:
                return AgentToolResult(
                    content=[
                        TextContent(
                            text=f"Failed to connect to MCP server '{connect_target}': {exc}"
                        )
                    ],
                    details={"mode": "connect", "server": connect_target, "error": str(exc)},
                )
            msg = f"Connected to MCP server '{connect_target}' ({len(conn.tools)} tools cached)."
            if conn.instructions:
                hint = f'mcp({{"instructions": "{connect_target}"}})'
                msg += f" Server instructions available via {hint}."
            return AgentToolResult(
                content=[TextContent(text=msg)],
                details={"mode": "connect", "server": connect_target, "toolCount": len(conn.tools)},
            )

        # 2. Server instructions
        if instructions_target:
            if instructions_target not in manager.config.servers:
                return AgentToolResult(
                    content=[TextContent(text=f"Unknown MCP server '{instructions_target}'.")],
                    details={"mode": "instructions", "error": "unknown_server"},
                )
            inst = manager.get_instructions(instructions_target)
            text = inst if inst else f"Server '{instructions_target}' has no cached instructions."
            return AgentToolResult(
                content=[TextContent(text=text)],
                details={"mode": "instructions", "server": instructions_target},
            )

        # 3. Search cached tools
        if search_query is not None and search_query.strip():
            regex = bool(arguments.get("regex", False))
            limit = _opt_int(arguments, "limit", 12)
            offset = _opt_int(arguments, "offset", 0)
            page, total, error = search_tools(
                search_query,
                manager.get_catalog(),
                manager.config.servers,
                server_filter=server_filter,
                regex=regex,
                limit=limit,
                offset=offset,
            )
            if error is not None:
                return AgentToolResult(
                    content=[TextContent(text=error)],
                    details={"mode": "search", "error": error},
                )
            if not page:
                uncached = [
                    name
                    for name, cfg in manager.config.servers.items()
                    if manager.is_server_blocked(cfg) is None
                    and manager.get_server_tools(name) is None
                ]
                hint = (
                    f" Uncached servers available via connect: {', '.join(sorted(uncached))}."
                    if uncached
                    else ""
                )
                return AgentToolResult(
                    content=[TextContent(text=f"No MCP tools matched '{search_query}'.{hint}")],
                    details={"mode": "search", "total": 0},
                )

            lines = [f"Found {total} MCP tool(s) (showing {offset + 1}-{offset + len(page)}):"]
            for match in page:
                sig = _format_top_level_params(match.tool.input_schema)
                desc = match.tool.description.splitlines()[0] if match.tool.description else ""
                suffix = f" — {desc}" if desc else ""
                lines.append(f"- {match.tool.name}{sig} [{match.server}]{suffix}")
            next_offset = offset + len(page) if (offset + len(page)) < total else None
            details: dict[str, JSONValue] = {"mode": "search", "total": total}
            if next_offset is not None:
                details["nextOffset"] = next_offset
                lines.append(f"(More results available: pass offset={next_offset})")
            return AgentToolResult(content=[TextContent(text="\n".join(lines))], details=details)

        # 4. Describe tool
        if describe_target:
            return _format_describe(
                manager,
                describe_target,
                server_filter=server_filter,
                seen_instructions=seen_instructions,
            )

        # 5. Execute MCP tool
        if tool_target:
            if server_filter and manager.get_server_tools(server_filter) is None:
                try:
                    await manager.connect(server_filter)
                except Exception as exc:
                    return AgentToolResult(
                        content=[
                            TextContent(text=f"Failed to connect to '{server_filter}': {exc}")
                        ],
                        details={"mode": "call", "server": server_filter, "error": str(exc)},
                    )

            matches, suggestions = resolve_tool_name(
                tool_target,
                manager.get_catalog(),
                server_filter=server_filter,
            )
            if not matches:
                hint = f" Did you mean: {', '.join(suggestions)}?" if suggestions else ""
                json_suggestions: list[JSONValue] = list(suggestions)
                return AgentToolResult(
                    content=[TextContent(text=f"MCP tool '{tool_target}' not found.{hint}")],
                    details={
                        "mode": "call",
                        "error": "not_found",
                        "suggestions": json_suggestions,
                    },
                )
            if len(matches) > 1:
                options = ", ".join(f"{srv}/{t.name}" for srv, t in matches)
                return AgentToolResult(
                    content=[
                        TextContent(
                            text=(
                                f"Ambiguous MCP tool '{tool_target}' matches: {options}. "
                                "Pass `server` to disambiguate."
                            )
                        )
                    ],
                    details={"mode": "call", "error": "ambiguous"},
                )

            server_name, tool_meta = matches[0]
            raw_args = arguments.get("args")
            parsed_args: dict[str, Any] = {}
            if isinstance(raw_args, Mapping):
                parsed_args = dict(raw_args)
            elif isinstance(raw_args, str) and raw_args.strip():
                try:
                    decoded = json.loads(raw_args)
                except json.JSONDecodeError as exc:
                    return AgentToolResult(
                        content=[TextContent(text=f"Invalid JSON in `args`: {exc}")],
                        details={"mode": "call", "error": "invalid_args"},
                    )
                if not isinstance(decoded, dict):
                    return AgentToolResult(
                        content=[TextContent(text="`args` JSON string must decode to an object.")],
                        details={"mode": "call", "error": "invalid_args"},
                    )
                parsed_args = decoded

            # 将远程 MCP 工具的进度通知桥接到 Tau TUI 实时更新回调
            async def _on_progress(
                progress: float, total: float | None, message: str | None
            ) -> None:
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
                    parsed_args,
                    progress_callback=_on_progress if on_update is not None else None,
                )
            except Exception as exc:
                return AgentToolResult(
                    content=[TextContent(text=f"MCP tool '{tool_meta.name}' failed: {exc}")],
                    details={
                        "mode": "call",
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

        # 5b. List server resources
        if resources_target:
            cfg = manager.config.servers.get(resources_target)
            if cfg is None:
                return AgentToolResult(
                    content=[TextContent(text=f"Unknown MCP server '{resources_target}'.")],
                    details={"mode": "resources", "error": "unknown_server"},
                )
            block_reason = manager.is_server_blocked(cfg)
            if block_reason is not None:
                msg = f"MCP server '{resources_target}' is blocked: {block_reason}"
                return AgentToolResult(
                    content=[TextContent(text=msg)],
                    details={"mode": "resources", "error": "blocked"},
                )
            res_list = manager.get_server_resources(resources_target)
            if res_list is None:
                return AgentToolResult(
                    content=[
                        TextContent(
                            text=(
                                f"No cached resources for '{resources_target}'. "
                                f'Call mcp({{"connect": "{resources_target}"}}) first.'
                            )
                        )
                    ],
                    details={"mode": "resources", "server": resources_target, "cached": False},
                )
            if not res_list:
                empty_msg = f"Server '{resources_target}' exposes no resources."
                return AgentToolResult(
                    content=[TextContent(text=empty_msg)],
                    details={"mode": "resources", "server": resources_target, "count": 0},
                )
            lines = [f"Resources on '{resources_target}' ({len(res_list)}):"]
            for res in res_list:
                mime = f" [{res.mime_type}]" if res.mime_type else ""
                desc = f" — {res.description}" if res.description else ""
                lines.append(f"- {res.uri} ({res.name}){mime}{desc}")
            return AgentToolResult(
                content=[TextContent(text="\n".join(lines))],
                details={"mode": "resources", "server": resources_target, "count": len(res_list)},
            )

        # 5c. Read MCP resource by URI
        if read_resource_uri:
            if not server_filter:
                return AgentToolResult(
                    content=[TextContent(text="`readResource` requires `server` to be specified.")],
                    details={"mode": "readResource", "error": "missing_server"},
                )
            try:
                raw_res = await manager.read_resource(server_filter, read_resource_uri)
            except Exception as exc:
                return AgentToolResult(
                    content=[
                        TextContent(text=f"Failed to read resource '{read_resource_uri}': {exc}")
                    ],
                    details={"mode": "readResource", "server": server_filter, "error": str(exc)},
                )
            contents = getattr(raw_res, "contents", None) or []
            parts: list[str] = []
            for item in contents:
                item_text = getattr(item, "text", None)
                if isinstance(item_text, str):
                    parts.append(item_text)
                else:
                    uri_val = getattr(item, "uri", read_resource_uri)
                    parts.append(f"[Binary resource content: {uri_val}]")
            body = "\n\n".join(parts) if parts else "(empty MCP resource)"
            guarded, saved_path = _guard_text(
                body,
                manager.config.settings.output_guard_max_chars,
                label=f"resource_{server_filter}",
            )
            res_details: dict[str, JSONValue] = {
                "mode": "readResource",
                "server": server_filter,
                "uri": read_resource_uri,
            }
            if saved_path is not None:
                res_details["savedOutputPath"] = saved_path
            return AgentToolResult(content=[TextContent(text=guarded)], details=res_details)

        # 5d. List server prompts
        if prompts_target:
            cfg = manager.config.servers.get(prompts_target)
            if cfg is None:
                return AgentToolResult(
                    content=[TextContent(text=f"Unknown MCP server '{prompts_target}'.")],
                    details={"mode": "prompts", "error": "unknown_server"},
                )
            block_reason = manager.is_server_blocked(cfg)
            if block_reason is not None:
                msg = f"MCP server '{prompts_target}' is blocked: {block_reason}"
                return AgentToolResult(
                    content=[TextContent(text=msg)],
                    details={"mode": "prompts", "error": "blocked"},
                )
            prompt_list = manager.get_server_prompts(prompts_target)
            if prompt_list is None:
                return AgentToolResult(
                    content=[
                        TextContent(
                            text=(
                                f"No cached prompts for '{prompts_target}'. "
                                f'Call mcp({{"connect": "{prompts_target}"}}) first.'
                            )
                        )
                    ],
                    details={"mode": "prompts", "server": prompts_target, "cached": False},
                )
            if not prompt_list:
                return AgentToolResult(
                    content=[TextContent(text=f"Server '{prompts_target}' exposes no prompts.")],
                    details={"mode": "prompts", "server": prompts_target, "count": 0},
                )
            lines = [f"Prompts on '{prompts_target}' ({len(prompt_list)}):"]
            for p in prompt_list:
                arg_names = [f"{a.name}" if a.required else f"{a.name}?" for a in p.arguments]
                sig = f"({', '.join(arg_names)})" if arg_names else "()"
                desc = f" — {p.description}" if p.description else ""
                lines.append(f"- {p.name}{sig}{desc}")
            return AgentToolResult(
                content=[TextContent(text="\n".join(lines))],
                details={"mode": "prompts", "server": prompts_target, "count": len(prompt_list)},
            )

        # 5e. Resolve MCP prompt template
        if get_prompt_name:
            if not server_filter:
                return AgentToolResult(
                    content=[TextContent(text="`getPrompt` requires `server` to be specified.")],
                    details={"mode": "getPrompt", "error": "missing_server"},
                )
            raw_p_args = arguments.get("args")
            p_args: dict[str, str] = {}
            if isinstance(raw_p_args, Mapping):
                p_args = {str(k): str(v) for k, v in raw_p_args.items() if v is not None}
            try:
                raw_prompt = await manager.get_prompt(server_filter, get_prompt_name, p_args)
            except Exception as exc:
                return AgentToolResult(
                    content=[TextContent(text=f"Failed to get prompt '{get_prompt_name}': {exc}")],
                    details={"mode": "getPrompt", "server": server_filter, "error": str(exc)},
                )
            msgs = getattr(raw_prompt, "messages", None) or []
            rendered: list[str] = []
            for m in msgs:
                role = getattr(m, "role", "user")
                c = getattr(m, "content", None)
                c_text = getattr(c, "text", None) if c is not None else None
                if isinstance(c_text, str):
                    rendered.append(f"[{role}]\n{c_text}")
                elif c is not None:
                    rendered.append(f"[{role}]\n{c}")
            body = "\n\n".join(rendered) if rendered else "(empty MCP prompt)"
            guarded, saved_path = _guard_text(
                body,
                manager.config.settings.output_guard_max_chars,
                label=f"prompt_{server_filter}_{get_prompt_name}",
            )
            p_details: dict[str, JSONValue] = {
                "mode": "getPrompt",
                "server": server_filter,
                "prompt": get_prompt_name,
            }
            if saved_path is not None:
                p_details["savedOutputPath"] = saved_path
            return AgentToolResult(content=[TextContent(text=guarded)], details=p_details)

        # 6. List single server tools
        if server_filter:
            return _format_server_tools(manager, server_filter)

        # 7. Default: overall status
        return _format_status(manager)

    return AgentTool(
        name="mcp",
        label="MCP",
        description=(
            "Access Model Context Protocol (MCP) servers on demand. "
            "Use {} for status, {server} to list a server's tools, {search} to find tools, "
            "{describe} for parameter schema, {instructions} for server usage guidance, "
            "{connect} to refresh, and {tool, args} to invoke."
        ),
        parameters=MCP_TOOL_PARAMETERS,
        execute_fn=execute_mcp,
        prompt_snippet=(
            "Discover and invoke MCP server tools on demand "
            "(status, search, describe, connect, call)."
        ),
        prompt_guidelines=(
            "Prefer `mcp({search: ...})` and `mcp({describe: ...})` "
            "before invoking an unfamiliar MCP tool.",
        ),
        render_call=_render_mcp_call,
        render_result=_render_mcp_result,
    )
