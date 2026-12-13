"""Discover and import MCP configs from Cursor, Claude, VS Code, Windsurf, and Codex."""

from __future__ import annotations

import json
import os
import tomllib
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any


@dataclass(frozen=True, slots=True)
class DiscoveredHostServer:
    """One MCP server entry discovered from another host's configuration file."""

    host: str
    source_path: Path
    name: str
    raw_config: dict[str, Any]


CURATED_PRESETS: dict[str, tuple[str, dict[str, Any]]] = {
    "context7": (
        "Up-to-date library & framework docs (no account required)",
        {"command": "npx", "args": ["-y", "@upstash/context7-mcp"], "lifecycle": "lazy"},
    ),
    "deepwiki": (
        "Ask questions about any public GitHub repository (remote HTTP)",
        {"url": "https://mcp.deepwiki.com/mcp", "lifecycle": "lazy"},
    ),
    "chrome-devtools": (
        "Inspect and control Chrome via DevTools Protocol",
        {"command": "npx", "args": ["-y", "chrome-devtools-mcp@latest"], "lifecycle": "lazy"},
    ),
}


def _read_json_safe(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return data if isinstance(data, dict) else None


def _normalize_server_entry(raw: dict[str, Any]) -> dict[str, Any] | None:
    entry: dict[str, Any] = {}
    for key in (
        "command",
        "args",
        "env",
        "cwd",
        "url",
        "headers",
        "transport",
        "type",
        "description",
        "oauth",
        "auth",
        "bearerTokenEnv",
    ):
        if key in raw and raw[key] is not None:
            entry[key] = raw[key]
    if "command" not in entry and "url" not in entry:
        return None
    return entry


def _extract_mcp_servers_map(
    host: str,
    path: Path,
    mapping: Any,
    out: list[DiscoveredHostServer],
) -> None:
    if not isinstance(mapping, dict):
        return
    for name, raw in mapping.items():
        if not isinstance(name, str) or not name.strip() or not isinstance(raw, dict):
            continue
        normalized = _normalize_server_entry(raw)
        if normalized is not None:
            out.append(
                DiscoveredHostServer(
                    host=host,
                    source_path=path,
                    name=name.strip(),
                    raw_config=normalized,
                )
            )


def discover_host_configs(
    *,
    cwd: Path,
    user_home: Path | None = None,
) -> list[DiscoveredHostServer]:
    """Scan common host MCP config files read-only and return discovered server entries."""
    home = user_home or Path.home()
    found: list[DiscoveredHostServer] = []

    # 1. Cursor (global + project)
    for cursor_path in (home / ".cursor" / "mcp.json", cwd / ".cursor" / "mcp.json"):
        data = _read_json_safe(cursor_path)
        if data is not None:
            _extract_mcp_servers_map("cursor", cursor_path, data.get("mcpServers"), found)

    # 2. Claude Code (~/.claude.json)
    claude_code_path = home / ".claude.json"
    cc_data = _read_json_safe(claude_code_path)
    if cc_data is not None:
        _extract_mcp_servers_map("claude-code", claude_code_path, cc_data.get("mcpServers"), found)
        projects = cc_data.get("projects")
        if isinstance(projects, dict):
            cwd_key = str(cwd.resolve())
            proj_entry = projects.get(cwd_key) or projects.get(str(cwd))
            if isinstance(proj_entry, dict):
                _extract_mcp_servers_map(
                    "claude-code",
                    claude_code_path,
                    proj_entry.get("mcpServers"),
                    found,
                )

    # 3. Claude Desktop (macOS & Linux)
    for cd_path in (
        home / "Library" / "Application Support" / "Claude" / "claude_desktop_config.json",
        home / ".config" / "Claude" / "claude_desktop_config.json",
    ):
        cd_data = _read_json_safe(cd_path)
        if cd_data is not None:
            _extract_mcp_servers_map("claude-desktop", cd_path, cd_data.get("mcpServers"), found)

    # 4. VS Code (.vscode/mcp.json)
    vscode_path = cwd / ".vscode" / "mcp.json"
    vs_data = _read_json_safe(vscode_path)
    if vs_data is not None:
        _extract_mcp_servers_map(
            "vscode",
            vscode_path,
            vs_data.get("servers") or vs_data.get("mcpServers"),
            found,
        )

    # 5. Windsurf
    windsurf_path = home / ".codeium" / "windsurf" / "mcp_config.json"
    ws_data = _read_json_safe(windsurf_path)
    if ws_data is not None:
        _extract_mcp_servers_map("windsurf", windsurf_path, ws_data.get("mcpServers"), found)

    # 6. Codex (~/.codex/config.toml -> [mcp_servers.<name>])
    codex_path = home / ".codex" / "config.toml"
    if codex_path.is_file():
        try:
            codex_data = tomllib.loads(codex_path.read_text(encoding="utf-8"))
        except (OSError, tomllib.TOMLDecodeError):
            codex_data = {}
        if isinstance(codex_data, dict):
            _extract_mcp_servers_map("codex", codex_path, codex_data.get("mcp_servers"), found)

    return found


def apply_servers_to_config(
    target_path: Path,
    servers_to_add: dict[str, dict[str, Any]],
) -> tuple[list[str], list[str]]:
    """Merge ``servers_to_add`` into ``target_path`` atomically.

    Returns ``(added_names, overwritten_names)``.
    """
    existing: dict[str, Any] = _read_json_safe(target_path) or {}
    mcp_servers = existing.get("mcpServers")
    if not isinstance(mcp_servers, dict):
        mcp_servers = {}
        existing["mcpServers"] = mcp_servers

    added: list[str] = []
    overwritten: list[str] = []
    for name, entry in servers_to_add.items():
        if name in mcp_servers:
            overwritten.append(name)
        else:
            added.append(name)
        mcp_servers[name] = entry

    target_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = target_path.with_name(f"{target_path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(existing, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(tmp, target_path)
    return added, overwritten


def format_discovery_summary(discovered: Sequence[DiscoveredHostServer]) -> str:
    """Format discovered host configs for preview before importing."""
    if not discovered:
        return "No MCP server configs found in Cursor, Claude, VS Code, Windsurf, or Codex."
    lines = [f"Discovered {len(discovered)} host MCP server(s):"]
    for item in discovered:
        target = item.raw_config.get("command") or item.raw_config.get("url") or "?"
        lines.append(f"  - {item.name} [{item.host}] ({target}) ← {item.source_path}")
    return "\n".join(lines)
