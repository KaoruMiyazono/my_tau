"""Slash commands for inspecting and controlling MCP servers."""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
from typing import Any

from .host_import import discover_host_configs, format_discovery_summary
from .manager import McpServerManager
from .panel import open_mcp_panel, run_setup_wizard


# 仅向项目级 .tau/mcp-adapter.json 写入 disabled 覆盖项，不复制凭证
def _write_project_disabled_override(cwd: Path, server_name: str, *, disabled: bool) -> Path:
    """Persist only ``disabled`` for ``server_name`` in ``<cwd>/.tau/mcp-adapter.json``."""
    target = cwd / ".tau" / "mcp-adapter.json"
    data: dict[str, Any] = {}
    if target.is_file():
        try:
            loaded = json.loads(target.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                data = loaded
        except (OSError, json.JSONDecodeError):
            data = {}
    servers = data.get("mcpServers")
    if not isinstance(servers, dict):
        servers = {}
        data["mcpServers"] = servers
    entry = servers.get(server_name)
    if not isinstance(entry, dict):
        entry = {}
        servers[server_name] = entry
    entry["disabled"] = disabled

    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(f"{target.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, target)
    return target


# 格式化所有已配置 MCP 服务器的连接状态与工具数量摘要
def format_status_text(manager: McpServerManager) -> str:
    """Format a human-readable summary of all configured MCP servers."""
    servers = manager.config.servers
    if not servers:
        return "No MCP servers configured (.mcp.json or ~/.config/mcp/mcp.json)."

    lines = [
        f"MCP servers ({manager.connected_count()}/{len(servers)} connected, "
        f"{manager.cached_tool_count()} cached tools):"
    ]
    for name, cfg in sorted(servers.items()):
        status = manager.get_status(name)
        tools = manager.get_server_tools(name)
        count = f"{len(tools)} tools" if tools is not None else "uncached"
        transport = cfg.resolved_transport or "invalid"
        extra = ""
        block_reason = manager.is_server_blocked(cfg)
        if block_reason:
            extra = f" — {block_reason}"
        elif status == "error" and manager.get_error(name):
            extra = f" — {manager.get_error(name)}"
        lines.append(f"  {name}: {status} [{transport}, {cfg.lifecycle}] ({count}){extra}")
    return "\n".join(lines)


# 格式化已缓存的 MCP 工具列表（可按单个服务器过滤）
def format_tools_text(manager: McpServerManager, server_filter: str | None = None) -> str:
    """Format cached MCP tools, optionally filtered to one server."""
    catalog = manager.get_catalog()
    if server_filter:
        if server_filter not in manager.config.servers:
            return f"Unknown MCP server '{server_filter}'."
        tools = catalog.get(server_filter)
        if not tools:
            return f"No cached tools for '{server_filter}'. Run `/mcp connect {server_filter}`."
        lines = [f"Tools on '{server_filter}' ({len(tools)}):"]
        for tool in tools:
            desc = tool.description.splitlines()[0] if tool.description else ""
            lines.append(f"  - {tool.name}{f': {desc}' if desc else ''}")
        return "\n".join(lines)

    if not catalog:
        return "No cached MCP tools yet. Run `/mcp connect <server>` to discover tools."
    lines = ["Cached MCP tools:"]
    for server_name, tools in sorted(catalog.items()):
        lines.append(f"  [{server_name}] ({len(tools)} tools)")
        for tool in tools:
            desc = tool.description.splitlines()[0] if tool.description else ""
            lines.append(f"    - {tool.name}{f': {desc}' if desc else ''}")
    return "\n".join(lines)


# 格式化已缓存的 MCP Prompts 模板列表
def format_prompts_text(manager: McpServerManager, server_filter: str | None = None) -> str:
    """Format cached MCP prompt templates, optionally filtered to one server."""
    if server_filter:
        if server_filter not in manager.config.servers:
            return f"Unknown MCP server '{server_filter}'."
        prompts = manager.get_server_prompts(server_filter)
        if not prompts:
            return f"No cached prompts for '{server_filter}'."
        lines = [f"Prompts on '{server_filter}' ({len(prompts)}):"]
        for p in prompts:
            arg_names = [a.name if a.required else f"{a.name}?" for a in p.arguments]
            sig = f"({', '.join(arg_names)})" if arg_names else "()"
            desc = f": {p.description}" if p.description else ""
            lines.append(f"  - {p.name}{sig}{desc}")
        return "\n".join(lines)

    lines = ["Cached MCP prompts:"]
    found = False
    for name in sorted(manager.config.servers):
        prompts = manager.get_server_prompts(name)
        if not prompts:
            continue
        found = True
        lines.append(f"  [{name}] ({len(prompts)} prompts)")
        for p in prompts:
            arg_names = [a.name if a.required else f"{a.name}?" for a in p.arguments]
            sig = f"({', '.join(arg_names)})" if arg_names else "()"
            desc = f": {p.description}" if p.description else ""
            lines.append(f"    - {p.name}{sig}{desc}")
    if not found:
        return "No cached MCP prompts yet. Run `/mcp connect <server>` to discover prompts."
    return "\n".join(lines)


# 构造同步的 /mcp 斜杠命令处理器
def build_mcp_command_handler(
    manager: McpServerManager,
    *,
    tau_home: Path | None = None,
    on_state_change: Any = None,
) -> Any:
    """Create the synchronous ``/mcp`` slash command handler."""

    def _write_disabled(cwd: Path, name: str, disabled: bool) -> Path:
        return _write_project_disabled_override(cwd, name, disabled=disabled)

    # 解析并分发 /mcp 全部子命令（panel/setup/status/tools/prompts/auth/logout 等）
    def handle_mcp(args: str, context: Any) -> str | None:
        parts = args.strip().split()
        if not parts:
            api = getattr(context, "api", None)
            ui_ctx = getattr(api, "context", None) or context
            if open_mcp_panel(
                ui_ctx,
                manager,
                write_disabled_override=_write_disabled,
                on_state_change=on_state_change,
            ):
                return None
            return format_status_text(manager)

        sub = parts[0].lower()
        target = parts[1] if len(parts) > 1 else None

        if sub in ("status", "servers"):
            return format_status_text(manager)

        if sub == "tools":
            return format_tools_text(manager, target)

        if sub == "prompts":
            return format_prompts_text(manager, target)

        if sub == "setup":
            resolved_home = tau_home or (Path.home() / ".tau")
            api = getattr(context, "api", None)
            ui_ctx = getattr(api, "context", None) or context
            if getattr(ui_ctx, "has_ui", False):
                try:
                    asyncio.get_running_loop().create_task(
                        run_setup_wizard(context, manager, tau_home=resolved_home)
                    )
                    return None
                except RuntimeError:
                    pass
            return format_discovery_summary(discover_host_configs(cwd=manager.cwd))

        if sub == "auth":
            return _dispatch_oauth_login(manager, target, context, on_state_change)

        if sub == "logout":
            if not target:
                return "Usage: /mcp logout <server>"
            if target not in manager.config.servers:
                return f"Unknown MCP server '{target}'."

            async def _run_logout() -> None:
                cleared = await manager.logout(target)
                if on_state_change is not None:
                    on_state_change()
                api = getattr(context, "api", None)
                if api is not None:
                    msg = (
                        f"Cleared OAuth credentials and disconnected '{target}'."
                        if cleared
                        else f"Disconnected '{target}' (no stored OAuth tokens)."
                    )
                    api.notify(msg, "info")

            try:
                asyncio.get_running_loop().create_task(_run_logout())
            except RuntimeError:
                return "Cannot run async MCP logout without an active event loop."
            return f"Logging out MCP server '{target}'..."

        if sub in ("connect", "reconnect"):
            names = [target] if target else sorted(manager.config.servers)
            if not names:
                return "No MCP servers configured."
            if target and target not in manager.config.servers:
                return f"Unknown MCP server '{target}'."

            # 后台异步执行 connect 或 reconnect 并通过通知回报结果
            async def _run_connect() -> None:
                ok = 0
                failed: list[str] = []
                for name in names:
                    cfg = manager.config.servers[name]
                    if manager.is_server_blocked(cfg) is not None:
                        continue
                    try:
                        if sub == "reconnect":
                            await manager.reconnect(name)
                        else:
                            await manager.connect(name, force_refresh=True)
                        ok += 1
                    except Exception as exc:
                        failed.append(f"{name}: {exc}")
                if on_state_change is not None:
                    on_state_change()
                api = getattr(context, "api", None)
                if api is not None:
                    if failed:
                        joined = "; ".join(failed)
                        api.notify(
                            f"MCP {sub}: {ok} connected, {len(failed)} failed ({joined})",
                            "warning",
                        )
                    else:
                        api.notify(f"MCP {sub}: {ok} server(s) connected.", "info")

            try:
                asyncio.get_running_loop().create_task(_run_connect())
            except RuntimeError:
                return f"Cannot run async MCP {sub} without an active event loop."
            return f"Started MCP {sub} for: {', '.join(names)}"

        if sub == "disconnect":
            names = [target] if target else sorted(manager.config.servers)

            # 后台异步断开指定或全部 MCP 服务器连接
            async def _run_disconnect() -> None:
                count = 0
                for name in names:
                    if await manager.disconnect(name):
                        count += 1
                if on_state_change is not None:
                    on_state_change()
                api = getattr(context, "api", None)
                if api is not None:
                    api.notify(f"MCP disconnect: closed {count} server(s).", "info")

            try:
                asyncio.get_running_loop().create_task(_run_disconnect())
            except RuntimeError:
                return "Cannot run async MCP disconnect without an active event loop."
            return f"Disconnecting MCP servers: {', '.join(names) or '(none)'}"

        if sub in ("disable", "enable"):
            if not target:
                return f"Usage: /mcp {sub} <server>"
            if target not in manager.config.servers:
                return f"Unknown MCP server '{target}'."
            disabled = sub == "disable"
            override_path = _write_project_disabled_override(
                manager.cwd, target, disabled=disabled
            )
            verb = "Disabled" if disabled else "Enabled"
            return (
                f"{verb} MCP server '{target}' in {override_path}. "
                "Run /reload to apply the change."
            )

        return (
            "Usage: /mcp [status | setup | tools [server] | prompts [server] | "
            "connect [server] | reconnect [server] | disconnect [server] | "
            "auth <server> | logout <server> | disable <server> | enable <server>]"
        )

    return handle_mcp


def _dispatch_oauth_login(
    manager: McpServerManager,
    target: str | None,
    context: Any,
    on_state_change: Any,
) -> str | None:
    if not target:
        return "Usage: /mcp-auth <server>"
    if target not in manager.config.servers:
        return f"Unknown MCP server '{target}'."
    cfg = manager.config.servers[target]
    if not cfg.url:
        return f"MCP server '{target}' uses stdio and does not support OAuth."

    async def _run_auth() -> None:
        api = getattr(context, "api", None)
        try:
            conn = await manager.authenticate(target)
            if on_state_change is not None:
                on_state_change()
            if api is not None:
                api.notify(
                    f"OAuth sign-in succeeded for '{target}' ({len(conn.tools)} tools cached).",
                    "info",
                )
        except Exception as exc:
            if api is not None:
                api.notify(f"OAuth sign-in failed for '{target}': {exc}", "warning")

    try:
        asyncio.get_running_loop().create_task(_run_auth())
    except RuntimeError:
        return "Cannot run async OAuth sign-in without an active event loop."
    return f"Starting OAuth 2.1 sign-in for MCP server '{target}'..."


# 构造独立的 /mcp-auth 斜杠命令处理器
def build_mcp_auth_command_handler(
    manager: McpServerManager,
    *,
    on_state_change: Any = None,
) -> Any:
    """Create the ``/mcp-auth <server>`` slash command handler."""

    def handle_auth(args: str, context: Any) -> str | None:
        parts = args.strip().split()
        target = parts[0] if parts else None
        return _dispatch_oauth_login(manager, target, context, on_state_change)

    return handle_auth
