"""Tau MCP adapter extension entry point (`setup(tau)`)."""

from __future__ import annotations

import asyncio
import contextlib
from pathlib import Path
from typing import Any

from .cache import MetadataCache
from .commands import build_mcp_command_handler
from .config import load_mcp_config
from .direct_tools import build_direct_tools
from .lifecycle import McpLifecycleManager
from .manager import McpServerManager, SessionFactory
from .proxy_tool import build_mcp_proxy_tool
from .trust import ProjectTrustStore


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


def create_mcp_extension(
    *,
    session_factory: SessionFactory | None = None,
) -> Any:
    """Create a ``setup(tau)`` function, with optional ``session_factory`` for tests."""

    def setup(tau: Any) -> None:
        paths = tau.context.paths
        cache = MetadataCache(paths.home / "mcp-cache.json")
        trust_store = ProjectTrustStore(paths.home / "mcp-trust.json")
        initial_config = load_mcp_config(
            tau_home=paths.home,
            agents_home=paths.agents_home,
            cwd=Path.cwd(),
        )
        manager = McpServerManager(
            initial_config,
            cache,
            session_factory=session_factory,
            trust_store=trust_store,
        )
        manager.load_cached_catalog()

        active_context: list[Any] = []
        background_tasks: set[asyncio.Task[Any]] = set()

        def _refresh_sidebar() -> None:
            if active_context:
                with contextlib.suppress(Exception):
                    _update_sidebar(active_context[-1], manager)

        lifecycle = McpLifecycleManager(manager, on_state_change=_refresh_sidebar)

        def _on_server_connected(server_name: str) -> None:
            lifecycle.mark_activated(server_name)
            lifecycle.reset_backoff(server_name)
            _refresh_sidebar()

        manager.set_on_server_connected(_on_server_connected)

        # Register the single low-context `mcp` proxy tool.
        tau.register_tool(build_mcp_proxy_tool(manager))
        # Synchronously promote any cached tools opted into `directTools`.
        for direct_tool in build_direct_tools(manager):
            tau.register_tool(direct_tool)

        tau.register_command(
            "mcp",
            build_mcp_command_handler(manager, on_state_change=_refresh_sidebar),
            description="Inspect and manage MCP servers and cached tools",
            usage="/mcp [status | tools | connect | reconnect | disconnect | disable | enable]",
            aliases=("mcp-adapter",),
        )

        async def _connect_eager_servers() -> None:
            for name, cfg in list(manager.config.servers.items()):
                if cfg.lifecycle not in ("eager", "keep-alive"):
                    continue
                if manager.is_server_blocked(cfg) is not None:
                    continue
                with contextlib.suppress(Exception):
                    await manager.connect(name)
            _refresh_sidebar()

        async def _on_session_start(event: Any, context: Any) -> None:
            del event
            active_context.clear()
            active_context.append(context)

            session_paths = context.paths
            session_config = load_mcp_config(
                tau_home=session_paths.home,
                agents_home=session_paths.agents_home,
                cwd=context.cwd,
            )
            manager.update_config(session_config)
            manager.set_cwd(context.cwd)
            manager.set_project_trusted(bool(context.project_trusted))
            ui = getattr(context, "ui", None)
            confirm_fn = getattr(ui, "confirm", None)
            manager.set_ui_confirm(
                has_ui=bool(getattr(context, "has_ui", False)),
                confirm_fn=confirm_fn if callable(confirm_fn) else None,
            )
            manager.load_cached_catalog()
            _update_sidebar(context, manager)

            lifecycle.start()

            if any(
                cfg.lifecycle in ("eager", "keep-alive") and manager.is_server_blocked(cfg) is None
                for cfg in session_config.servers.values()
            ):
                eager_task = asyncio.get_running_loop().create_task(_connect_eager_servers())
                background_tasks.add(eager_task)
                eager_task.add_done_callback(background_tasks.discard)

        async def _on_session_shutdown(event: Any, context: Any) -> None:
            del event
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
