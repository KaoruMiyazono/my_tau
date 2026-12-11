"""Tau MCP adapter extension entry point (`setup(tau)`)."""

from __future__ import annotations

import asyncio
import contextlib
from pathlib import Path
from typing import Any

from .cache import MetadataCache
from .commands import build_mcp_command_handler
from .config import load_mcp_config
from .manager import McpServerManager, SessionFactory
from .proxy_tool import build_mcp_proxy_tool

_IDLE_CHECK_INTERVAL_SECONDS = 30.0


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
        initial_config = load_mcp_config(
            tau_home=paths.home,
            agents_home=paths.agents_home,
            cwd=Path.cwd(),
        )
        manager = McpServerManager(
            initial_config,
            cache,
            session_factory=session_factory,
        )
        manager.load_cached_catalog()

        # Keep a mutable reference so session_start can swap in the authoritative
        # cwd/project-trust config without replacing the registered tool closure.
        active_context: list[Any] = []
        background_tasks: set[asyncio.Task[Any]] = set()

        def _refresh_sidebar() -> None:
            if active_context:
                with contextlib.suppress(Exception):
                    _update_sidebar(active_context[-1], manager)

        tau.register_tool(build_mcp_proxy_tool(manager))
        tau.register_command(
            "mcp",
            build_mcp_command_handler(manager, on_state_change=_refresh_sidebar),
            description="Inspect and manage MCP servers and cached tools",
            usage="/mcp [status | tools [server] | connect | reconnect | disconnect]",
            aliases=("mcp-adapter",),
        )

        async def _idle_reaper_loop() -> None:
            while True:
                await asyncio.sleep(_IDLE_CHECK_INTERVAL_SECONDS)
                closed = await manager.close_idle()
                if closed:
                    _refresh_sidebar()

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
            manager.set_project_trusted(bool(context.project_trusted))
            manager.load_cached_catalog()
            _update_sidebar(context, manager)

            loop = asyncio.get_running_loop()
            reaper = loop.create_task(_idle_reaper_loop())
            background_tasks.add(reaper)
            reaper.add_done_callback(background_tasks.discard)

            if any(
                cfg.lifecycle in ("eager", "keep-alive") and manager.is_server_blocked(cfg) is None
                for cfg in session_config.servers.values()
            ):
                eager_task = loop.create_task(_connect_eager_servers())
                background_tasks.add(eager_task)
                eager_task.add_done_callback(background_tasks.discard)

        async def _on_session_shutdown(event: Any, context: Any) -> None:
            del event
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
