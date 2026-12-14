"""Interactive `/mcp` TUI panel (Textual via ComponentBridge) and `/mcp setup` wizard."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Callable
from pathlib import Path
from typing import Any

from .host_import import (
    CURATED_PRESETS,
    apply_servers_to_config,
    discover_host_configs,
)
from .manager import McpServerManager
from .oauth import server_uses_oauth


def open_mcp_panel(
    context: Any,
    manager: McpServerManager,
    *,
    write_disabled_override: Callable[[Path, str, bool], Path],
    on_state_change: Callable[[], None] | None = None,
) -> bool:
    """Mount the interactive `/mcp` main-area panel if the host TUI supports components.

    Returns ``True`` if the panel was opened, ``False`` if the host has no component UI.
    """
    ui = getattr(context, "ui", None)
    components = getattr(ui, "components", None)
    if components is None or not getattr(components, "supports_components", False):
        return False

    def _build_panel(handle: Any, _theme: Any) -> Any:
        from textual import events
        from textual.widgets import Static

        unsubscribe_holder: list[Callable[[], None] | None] = [None]

        def _cleanup_interceptor() -> None:
            unsub = unsubscribe_holder[0]
            if unsub is not None:
                unsubscribe_holder[0] = None
                with contextlib.suppress(Exception):
                    unsub()

        class McpPanelWidget(Static):
            can_focus = True

            def __init__(self) -> None:
                super().__init__()
                self._names: list[str] = sorted(manager.config.servers)
                self._index = 0
                self._notice = (
                    "Keys: ↑/↓ select · c/Enter connect · x disconnect · "
                    "a OAuth · d disable/enable · Esc/q close"
                )

            def on_mount(self) -> None:
                self._refresh_view()
                register = getattr(components, "register_key_interceptor", None)
                if callable(register):
                    unsubscribe_holder[0] = register(self._intercept_key)

            def on_unmount(self) -> None:
                _cleanup_interceptor()

            def _selected_name(self) -> str | None:
                self._names = sorted(manager.config.servers)
                if not self._names:
                    return None
                self._index = max(0, min(self._index, len(self._names) - 1))
                return self._names[self._index]

            def _refresh_view(self) -> None:
                self._names = sorted(manager.config.servers)
                lines = [
                    "[bold]MCP Control Panel[/bold]",
                    f"[dim]{self._notice}[/dim]",
                    "",
                ]
                if not self._names:
                    lines.append(
                        "No MCP servers configured. Run [bold]/mcp setup[/bold] to import or add."
                    )
                else:
                    self._index = max(0, min(self._index, len(self._names) - 1))
                    for idx, name in enumerate(self._names):
                        cfg = manager.config.servers[name]
                        status = manager.get_status(name)
                        tools = manager.get_server_tools(name)
                        resources = manager.get_server_resources(name) or ()
                        prompts = manager.get_server_prompts(name) or ()
                        tool_txt = f"{len(tools)}T" if tools is not None else "uncached"
                        extras = []
                        if resources:
                            extras.append(f"{len(resources)}R")
                        if prompts:
                            extras.append(f"{len(prompts)}P")
                        if server_uses_oauth(cfg):
                            extras.append("OAuth")
                        extra_str = f" {' '.join(extras)}" if extras else ""
                        color = {
                            "connected": "green",
                            "idle": "cyan",
                            "connecting": "yellow",
                            "blocked": "yellow",
                            "disabled": "dim",
                            "error": "red",
                        }.get(status, "white")
                        cursor = "[bold]▸[/bold] " if idx == self._index else "  "
                        transport = cfg.resolved_transport or "invalid"
                        lines.append(
                            f"{cursor}[bold]{name}[/bold] [{color}]{status}[/{color}] "
                            f"[{transport}, {cfg.lifecycle}] ({tool_txt}{extra_str})"
                        )
                    sel = self._selected_name()
                    if sel is not None:
                        sel_tools = manager.get_server_tools(sel)
                        lines.append("")
                        lines.append(f"[bold]Selected:[/bold] {sel}")
                        err = manager.get_error(sel)
                        if err:
                            lines.append(f"[red]Last error: {err}[/red]")
                        if sel_tools:
                            preview = ", ".join(t.name for t in sel_tools[:8])
                            more = f" (+{len(sel_tools) - 8} more)" if len(sel_tools) > 8 else ""
                            lines.append(f"[dim]Tools: {preview}{more}[/dim]")
                self.update("\n".join(lines))

            def _spawn(self, coro: Any) -> None:
                asyncio.get_running_loop().create_task(coro)

            async def _do_connect(self, name: str) -> None:
                self._notice = f"Connecting to '{name}'..."
                self._refresh_view()
                try:
                    conn = await manager.connect(name, force_refresh=True)
                    self._notice = f"Connected '{name}' ({len(conn.tools)} tools cached)."
                except Exception as exc:
                    self._notice = f"Connect '{name}' failed: {exc}"
                if on_state_change is not None:
                    on_state_change()
                self._refresh_view()

            async def _do_disconnect(self, name: str) -> None:
                closed = await manager.disconnect(name)
                self._notice = (
                    f"Disconnected '{name}'." if closed else f"'{name}' was not connected."
                )
                if on_state_change is not None:
                    on_state_change()
                self._refresh_view()

            async def _do_oauth(self, name: str) -> None:
                self._notice = f"Starting OAuth 2.1 for '{name}'..."
                self._refresh_view()
                try:
                    conn = await manager.authenticate(name)
                    self._notice = f"OAuth succeeded for '{name}' ({len(conn.tools)} tools)."
                except Exception as exc:
                    self._notice = f"OAuth '{name}' failed: {exc}"
                if on_state_change is not None:
                    on_state_change()
                self._refresh_view()

            def _handle_key(self, key: str) -> bool:
                if key in ("escape", "q"):
                    _cleanup_interceptor()
                    handle.close()
                    return True
                if key in ("up", "k") and self._names:
                    self._index = (self._index - 1) % len(self._names)
                    self._refresh_view()
                    return True
                if key in ("down", "j") and self._names:
                    self._index = (self._index + 1) % len(self._names)
                    self._refresh_view()
                    return True
                sel = self._selected_name()
                if sel is None:
                    return False
                if key in ("enter", "c"):
                    self._spawn(self._do_connect(sel))
                    return True
                if key == "x":
                    self._spawn(self._do_disconnect(sel))
                    return True
                if key == "a":
                    self._spawn(self._do_oauth(sel))
                    return True
                if key == "d":
                    cfg = manager.config.servers[sel]
                    target = write_disabled_override(manager.cwd, sel, not cfg.disabled)
                    verb = "Enabled" if cfg.disabled else "Disabled"
                    self._notice = f"{verb} '{sel}' in {target}. Run /reload to apply."
                    self._refresh_view()
                    return True
                return False

            def _intercept_key(self, event: events.Key, prompt_text: str) -> bool:
                if not getattr(handle, "is_open", True):
                    _cleanup_interceptor()
                    return False
                # Always allow Escape to close the panel; other keys only apply when
                # the prompt editor is empty so typing slash commands still works.
                if event.key == "escape":
                    return self._handle_key("escape")
                if prompt_text:
                    return False
                return self._handle_key(event.key)

            def on_key(self, event: events.Key) -> None:
                # Fallback when running on a host without register_key_interceptor.
                if unsubscribe_holder[0] is not None:
                    return
                if self._handle_key(event.key):
                    event.stop()

        return McpPanelWidget()

    components.open_main_view(_build_panel)
    return True


async def run_setup_wizard(
    context: Any,
    manager: McpServerManager,
    *,
    tau_home: Path,
    user_home: Path | None = None,
) -> None:
    """Interactive `/mcp setup` flow: import host configs or add curated presets."""
    api = getattr(context, "api", None)
    ui = getattr(getattr(api, "context", None), "ui", None) or getattr(context, "ui", None)
    if ui is None or not getattr(ui, "has_ui", False):
        return

    discovered = discover_host_configs(cwd=manager.cwd, user_home=user_home)
    choices = [
        f"Import from other hosts ({len(discovered)} found)",
        "Add a curated preset (context7 / deepwiki / chrome-devtools)",
        "Show MCP config paths",
    ]
    action = await ui.select("MCP Setup", choices)
    if not action:
        return

    if action.startswith("Show"):
        msg = (
            f"Global: {tau_home / 'mcp.json'} | "
            f"Shared: {(user_home or Path.home()) / '.config/mcp/mcp.json'} | "
            f"Project: {manager.cwd / '.mcp.json'}"
        )
        ui.notify(msg, "info")
        return

    target_choice = await ui.select(
        "Target config file",
        [
            f"Global ({tau_home / 'mcp.json'})",
            f"Project ({manager.cwd / '.mcp.json'})",
        ],
    )
    if not target_choice:
        return
    target_path = (
        tau_home / "mcp.json" if target_choice.startswith("Global") else manager.cwd / ".mcp.json"
    )

    to_write: dict[str, dict[str, Any]] = {}
    if action.startswith("Import"):
        if not discovered:
            ui.notify("No host MCP configs found on this machine.", "warning")
            return
        options = [
            f"Import ALL ({len(discovered)} servers)",
            *(f"{item.name} [{item.host}]" for item in discovered),
        ]
        pick = await ui.select("Select server(s) to import", options)
        if not pick:
            return
        if pick.startswith("Import ALL"):
            for item in discovered:
                to_write[item.name] = item.raw_config
        else:
            sel_idx = options.index(pick) - 1
            chosen = discovered[sel_idx]
            to_write[chosen.name] = chosen.raw_config
    else:
        preset_opts = [f"{name} — {desc}" for name, (desc, _) in CURATED_PRESETS.items()]
        pick = await ui.select("Select curated MCP preset", preset_opts)
        if not pick:
            return
        preset_name = pick.split(" — ", 1)[0]
        to_write[preset_name] = dict(CURATED_PRESETS[preset_name][1])

    preview_names = ", ".join(sorted(to_write))
    confirmed = await ui.confirm(
        "Confirm MCP config write",
        f"Write server(s) [{preview_names}] to:\n{target_path}?",
    )
    if not confirmed:
        ui.notify("MCP setup cancelled.", "info")
        return

    with contextlib.suppress(Exception):
        added, overwritten = apply_servers_to_config(target_path, to_write)
        ui.notify(
            f"Saved to {target_path} (added: {len(added)}, updated: {len(overwritten)}). "
            "Run /reload to apply.",
            "info",
        )
