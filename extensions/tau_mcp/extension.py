"""Tau MCP adapter extension entry point (`setup(tau)`)."""

from __future__ import annotations

import asyncio
import contextlib
import json
import re
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from .cache import MetadataCache
from .commands import build_mcp_auth_command_handler, build_mcp_command_handler
from .config import load_mcp_config
from .direct_tools import build_direct_tools
from .lifecycle import McpLifecycleManager
from .manager import McpServerManager, SessionFactory
from .proxy_tool import build_mcp_proxy_tool
from .trust import ProjectTrustStore
from .types import McpConfig

_HEADLESS_MAX_SERVERS = 8
_HEADLESS_MAX_TOOLS_PER_SERVER = 16
_HEADLESS_MAX_TOOLS = 64
_HEADLESS_TOOL_NAME = re.compile(r"[A-Za-z0-9_-]+")


def _headless_allowlists(raw: object) -> dict[str, tuple[str, ...]] | None:
    # The general loader can discard malformed names and normalize lifecycle fields.
    # Reject that input in the isolated profile rather than load a partial allowlist.
    if not isinstance(raw, dict):
        return None
    settings = raw.get("settings", {})
    servers = raw.get("mcpServers")
    if (
        not isinstance(settings, dict)
        or settings.get("directTools", False) is not False
        or not isinstance(servers, dict)
        or not 1 <= len(servers) <= _HEADLESS_MAX_SERVERS
    ):
        return None
    result: dict[str, tuple[str, ...]] = {}
    for name, entry in servers.items():
        if not isinstance(name, str) or not name.strip() or not isinstance(entry, dict):
            return None
        tools = entry.get("includeTools")
        if (
            not isinstance(tools, list)
            or not 1 <= len(tools) <= _HEADLESS_MAX_TOOLS_PER_SERVER
            or not all(
                isinstance(tool, str) and _HEADLESS_TOOL_NAME.fullmatch(tool) for tool in tools
            )
            or len(set(tools)) != len(tools)
            or entry.get("excludeTools", []) != []
            or (entry.get("directTools", False) is not False and entry.get("directTools") != [])
            or entry.get("lifecycle", "lazy") != "lazy"
        ):
            return None
        result[name] = tuple(tools)
    return result if sum(map(len, result.values())) <= _HEADLESS_MAX_TOOLS else None


def _load_profile(tau_home: Path, agents_home: Path, cwd: Path) -> McpConfig:
    # Explicit isolated profile: never discover global or project MCP files.
    path = tau_home / "mcp-headless.json"
    try:
        if path.is_symlink() or not path.is_file():
            return McpConfig()
        allowlists = _headless_allowlists(json.loads(path.read_text(encoding="utf-8")))
        if allowlists is None:
            return McpConfig()
        config = load_mcp_config(
            tau_home=tau_home,
            agents_home=agents_home,
            cwd=cwd,
            extra_config_files=((path, "user"),),
            strict_approval=True,
        )
        if path.is_symlink():
            return McpConfig()
    except (OSError, ValueError, OverflowError, RecursionError):
        return McpConfig()
    if (
        config.diagnostics
        or config.settings.direct_tools
        or config.servers.keys() != allowlists.keys()
        or any(
            server.disabled
            or server.lifecycle != "lazy"
            or server.direct_tools
            or server.oauth is not None
            or server.exclude_tools
            or server.include_tools != allowlists[name]
            for name, server in config.servers.items()
        )
    ):
        return McpConfig()
    return config


load_headless_profile = _load_profile


# 更新 Tau TUI 侧边栏中的 MCP 连接数与缓存工具数状态栏
def _update_sidebar(context: Any, manager: McpServerManager) -> None:
    ui = getattr(context, "ui", None)
    sidebar = getattr(ui, "sidebar", None)
    if sidebar is None or not getattr(sidebar, "supported", False):
        return
    total = len(manager.config.servers)
    if total == 0:
        sidebar.remove_section("mcp")
        return
    connected = manager.connected_count()
    cached_tools = manager.cached_tool_count()
    lines = [
        f"[green]{connected}[/green]/{total} connected · {cached_tools} cached tools",
    ]
    sidebar.set_section("mcp", title="MCP", content=lines)


# 构造扩展入口函数 setup(tau)，支持注入自定义 session_factory 用于离线测试
def create_mcp_extension(
    *,
    session_factory: SessionFactory | None = None,
    headless_profile: bool = False,
    bind_headless: Callable[[McpServerManager], None] | None = None,
    unbind_headless: Callable[[], Awaitable[None]] | None = None,
) -> Any:
    """Create a ``setup(tau)`` function, with optional ``session_factory`` for tests."""

    # 同步扩展入口：读取缓存、注册 mcp 代理工具、提升 directTools 与 /mcp 命令
    def setup(tau: Any) -> None:
        paths = tau.context.paths
        cache_name = "mcp-headless-cache.json" if headless_profile else "mcp-cache.json"
        cache = MetadataCache(paths.home / cache_name)
        trust_store = ProjectTrustStore(paths.home / "mcp-trust.json")

        def config_for(tau_home: Path, agents_home: Path, cwd: Path) -> McpConfig:
            if headless_profile:
                return load_headless_profile(tau_home, agents_home, cwd)
            return load_mcp_config(tau_home=tau_home, agents_home=agents_home, cwd=cwd)

        initial_config = config_for(paths.home, paths.agents_home, Path.cwd())
        manager = McpServerManager(
            initial_config,
            cache,
            session_factory=session_factory,
            trust_store=None if headless_profile else trust_store,
            headless_profile=headless_profile,
        )
        manager.load_cached_catalog()

        active_context: list[Any] = []
        background_tasks: set[asyncio.Task[Any]] = set()

        # 安全刷新当前活跃会话的侧边栏状态
        def _refresh_sidebar() -> None:
            if active_context:
                with contextlib.suppress(Exception):
                    _update_sidebar(active_context[-1], manager)

        lifecycle = McpLifecycleManager(manager, on_state_change=_refresh_sidebar)

        # 服务器连接成功回调：记录保活激活、重置退避并刷新侧边栏
        def _on_server_connected(server_name: str) -> None:
            lifecycle.mark_activated(server_name)
            lifecycle.reset_backoff(server_name)
            _refresh_sidebar()

        manager.set_on_server_connected(_on_server_connected)

        # Register the single low-context `mcp` proxy tool.
        tau.register_tool(build_mcp_proxy_tool(manager, headless_profile=headless_profile))
        if not headless_profile:
            # Synchronously promote any cached tools opted into `directTools`.
            for direct_tool in build_direct_tools(manager):
                tau.register_tool(direct_tool)

            tau.register_command(
                "mcp",
                build_mcp_command_handler(
                    manager,
                    tau_home=paths.home,
                    on_state_change=_refresh_sidebar,
                ),
                description="Open interactive MCP panel or manage servers/tools/prompts/setup",
                usage=(
                    "/mcp [setup | status | tools | prompts | connect | reconnect | "
                    "disconnect | auth | logout | disable | enable]"
                ),
                aliases=("mcp-adapter",),
            )
            tau.register_command(
                "mcp-auth",
                build_mcp_auth_command_handler(manager, on_state_change=_refresh_sidebar),
                description="Sign in to a remote OAuth 2.1 MCP server",
                usage="/mcp-auth <server>",
            )

        # 后台异步连接所有配置为 eager 或 keep-alive 的服务器
        async def _connect_eager_servers() -> None:
            for name, cfg in list(manager.config.servers.items()):
                if cfg.lifecycle not in ("eager", "keep-alive"):
                    continue
                if manager.is_server_blocked(cfg) is not None:
                    continue
                with contextlib.suppress(Exception):
                    await manager.connect(name)
            _refresh_sidebar()

        # 会话启动钩子：重载含项目层的配置、注入信任/审批回调并启动生命周期循环
        async def _on_session_start(event: Any, context: Any) -> None:
            del event
            active_context.clear()
            active_context.append(context)

            session_paths = context.paths
            session_config = config_for(session_paths.home, session_paths.agents_home, context.cwd)
            manager.update_config(session_config)
            manager.set_cwd(context.cwd)
            manager.set_project_trusted(bool(context.project_trusted))
            ui = getattr(context, "ui", None)
            confirm_fn = getattr(ui, "confirm", None)
            select_fn = getattr(ui, "select", None)
            input_fn = getattr(ui, "input", None)
            notify_fn = getattr(ui, "notify", None)
            manager.set_ui_handlers(
                has_ui=not headless_profile and bool(getattr(context, "has_ui", False)),
                confirm_fn=confirm_fn if callable(confirm_fn) else None,
                select_fn=select_fn if callable(select_fn) else None,
                input_fn=input_fn if callable(input_fn) else None,
                notify_fn=(lambda msg: notify_fn(msg, "info")) if callable(notify_fn) else None,
            )
            manager.load_cached_catalog()
            _update_sidebar(context, manager)

            lifecycle.start()
            if headless_profile and bind_headless is not None:
                bind_headless(manager)

            if any(
                cfg.lifecycle in ("eager", "keep-alive") and manager.is_server_blocked(cfg) is None
                for cfg in session_config.servers.values()
            ):
                eager_task = asyncio.get_running_loop().create_task(_connect_eager_servers())
                background_tasks.add(eager_task)
                eager_task.add_done_callback(background_tasks.discard)

        # 会话关闭钩子：停止后台巡检、移除侧边栏并有界关闭所有 MCP 连接
        async def _on_session_shutdown(event: Any, context: Any) -> None:
            del event
            if headless_profile and unbind_headless is not None:
                await unbind_headless()
            await lifecycle.stop()
            for task in list(background_tasks):
                task.cancel()
            if background_tasks:
                await asyncio.gather(*list(background_tasks), return_exceptions=True)
            background_tasks.clear()

            ui = getattr(context, "ui", None)
            sidebar = getattr(ui, "sidebar", None)
            if sidebar is not None:
                with contextlib.suppress(Exception):
                    sidebar.remove_section("mcp")
            active_context.clear()

            await manager.close_all(timeout=3.0)

        tau.on("session_start", _on_session_start)
        tau.on("session_shutdown", _on_session_shutdown)

    return setup


setup = create_mcp_extension()
