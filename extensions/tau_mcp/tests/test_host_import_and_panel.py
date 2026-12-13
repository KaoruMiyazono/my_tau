"""Tests for host MCP config discovery/import and interactive /mcp TUI panel."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

EXT_ROOT = Path(__file__).resolve().parents[2]
if str(EXT_ROOT) not in sys.path:
    sys.path.insert(0, str(EXT_ROOT))

from tau_mcp.cache import MetadataCache  # noqa: E402
from tau_mcp.host_import import (  # noqa: E402
    apply_servers_to_config,
    discover_host_configs,
    format_discovery_summary,
)
from tau_mcp.manager import McpServerManager  # noqa: E402
from tau_mcp.panel import open_mcp_panel  # noqa: E402
from tau_mcp.types import McpConfig, ServerConfig  # noqa: E402


def _write_json(path: Path, data: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data), encoding="utf-8")


def test_discover_and_import_host_configs(tmp_path: Path) -> None:
    home = tmp_path / "home"
    cwd = tmp_path / "repo"
    cwd.mkdir()

    _write_json(
        home / ".cursor" / "mcp.json",
        {"mcpServers": {"cursor-gh": {"command": "npx", "args": ["-y", "gh-mcp"]}}},
    )
    _write_json(
        cwd / ".vscode" / "mcp.json",
        {"servers": {"vs-docs": {"url": "https://docs.example.com/mcp"}}},
    )
    codex_file = home / ".codex" / "config.toml"
    codex_file.parent.mkdir(parents=True, exist_ok=True)
    codex_file.write_text(
        '[mcp_servers.codex_db]\ncommand = "uvx"\nargs = ["db-mcp"]\n',
        encoding="utf-8",
    )

    found = discover_host_configs(cwd=cwd, user_home=home)
    by_name = {item.name: item for item in found}
    assert set(by_name) == {"cursor-gh", "vs-docs", "codex_db"}
    assert by_name["cursor-gh"].host == "cursor"
    assert by_name["vs-docs"].host == "vscode"
    assert by_name["codex_db"].host == "codex"
    assert "Discovered 3 host MCP server(s)" in format_discovery_summary(found)

    target = tmp_path / "tau" / "mcp.json"
    _write_json(target, {"mcpServers": {"existing": {"command": "keep-me"}}})
    added, overwritten = apply_servers_to_config(
        target,
        {item.name: item.raw_config for item in found},
    )
    assert set(added) == {"cursor-gh", "vs-docs", "codex_db"}
    assert overwritten == []

    merged = json.loads(target.read_text(encoding="utf-8"))
    assert "existing" in merged["mcpServers"]
    assert merged["mcpServers"]["codex_db"]["command"] == "uvx"


def test_open_mcp_panel_graceful_fallback_and_component_mount(tmp_path: Path) -> None:
    cfg = McpConfig(servers={"demo": ServerConfig(name="demo", command="echo")})
    manager = McpServerManager(cfg, MetadataCache(tmp_path / "cache.json"))

    # Headless context (no component UI) -> returns False cleanly
    headless = SimpleNamespace(
        ui=SimpleNamespace(components=SimpleNamespace(supports_components=False))
    )
    assert (
        open_mcp_panel(headless, manager, write_disabled_override=lambda c, n, d: c / "x") is False
    )

    # Interactive context with ComponentBridge -> calls open_main_view
    opened: list[Any] = []
    interactive = SimpleNamespace(
        ui=SimpleNamespace(
            components=SimpleNamespace(
                supports_components=True,
                open_main_view=opened.append,
            )
        )
    )
    assert (
        open_mcp_panel(interactive, manager, write_disabled_override=lambda c, n, d: c / "x")
        is True
    )
    assert len(opened) == 1
