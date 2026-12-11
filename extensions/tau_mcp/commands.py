"""Slash commands for inspecting and controlling MCP servers."""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
from typing import Any

from .manager import McpServerManager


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


def build_mcp_command_handler(
    manager: McpServerManager,
    *,
    on_state_change: Any = None,
) -> Any:
    """Create the synchronous ``/mcp`` slash command handler."""

    def handle_mcp(args: str, context: Any) -> str | None:
        parts = args.strip().split()
        sub = parts[0].lower() if parts else "status"
        target = parts[1] if len(parts) > 1 else None

        if sub in ("status", "servers"):
            return format_status_text(manager)

        if sub == "tools":
            return format_tools_text(manager, target)

        if sub in ("connect", "reconnect"):
            names = [target] if target else sorted(manager.config.servers)
            if not names:
                return "No MCP servers configured."
            if target and target not in manager.config.servers:
                return f"Unknown MCP server '{target}'."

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
            "Usage: /mcp [status | tools [server] | connect [server] | "
            "reconnect [server] | disconnect [server] | disable <server> | enable <server>]"
        )

    return handle_mcp
