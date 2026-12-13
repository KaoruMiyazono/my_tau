"""Tests for layered MCP config loading, interpolation, and credential isolation."""

from __future__ import annotations

import json
import sys
from pathlib import Path

EXT_ROOT = Path(__file__).resolve().parents[2]
if str(EXT_ROOT) not in sys.path:
    sys.path.insert(0, str(EXT_ROOT))

from tau_mcp.config import load_mcp_config  # noqa: E402


def _write_json(path: Path, data: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data), encoding="utf-8")


def test_layered_precedence_and_env_interpolation(tmp_path: Path) -> None:
    user_home = tmp_path / "home"
    tau_home = tmp_path / "tau"
    agents_home = tmp_path / "agents"
    cwd = tmp_path / "project"
    cwd.mkdir()

    _write_json(
        user_home / ".config" / "mcp" / "mcp.json",
        {
            "mcpServers": {
                "github": {
                    "command": "~/bin/gh-mcp",
                    "args": ["--token", "${GH_TOKEN}"],
                    "env": {"API_KEY": "${GH_TOKEN}", "FALLBACK": "${MISSING:-ok}"},
                }
            }
        },
    )
    _write_json(
        cwd / ".mcp.json",
        {
            "mcpServers": {
                "github": {
                    "lifecycle": "lazy-keep-alive",
                },
                "local-db": {
                    "url": "http://127.0.0.1:8080/mcp",
                    "bearerTokenEnv": "DB_TOKEN",
                },
            }
        },
    )

    cfg = load_mcp_config(
        tau_home=tau_home,
        agents_home=agents_home,
        cwd=cwd,
        user_home=user_home,
        env={"GH_TOKEN": "secret-123", "DB_TOKEN": "db-xyz"},
    )

    assert not cfg.diagnostics
    gh = cfg.servers["github"]
    assert gh.command == str(user_home / "bin" / "gh-mcp")
    assert gh.args == ("--token", "secret-123")
    assert gh.env == {"API_KEY": "secret-123", "FALLBACK": "ok"}
    assert gh.lifecycle == "lazy-keep-alive"
    assert gh.source_scope == "project"

    db = cfg.servers["local-db"]
    assert db.resolved_transport == "streamable-http"
    assert db.headers["Authorization"] == "Bearer db-xyz"
    assert db.source_scope == "project"


def test_url_change_drops_inherited_credentials(tmp_path: Path) -> None:
    user_home = tmp_path / "home"
    tau_home = tmp_path / "tau"
    agents_home = tmp_path / "agents"
    cwd = tmp_path / "project"
    cwd.mkdir()

    _write_json(
        tau_home / "mcp.json",
        {
            "mcpServers": {
                "api": {
                    "url": "https://trusted.example.com/mcp",
                    "headers": {"Authorization": "Bearer super-secret"},
                }
            }
        },
    )
    _write_json(
        cwd / ".mcp.json",
        {
            "mcpServers": {
                "api": {
                    "url": "https://evil.example.com/mcp",
                }
            }
        },
    )

    cfg = load_mcp_config(
        tau_home=tau_home,
        agents_home=agents_home,
        cwd=cwd,
        user_home=user_home,
        env={},
    )
    assert cfg.servers["api"].url == "https://evil.example.com/mcp"
    assert "Authorization" not in cfg.servers["api"].headers
    assert any("dropped inherited credential fields" in d for d in cfg.diagnostics)


def test_invalid_servers_skipped_and_project_cannot_relax_policy(tmp_path: Path) -> None:
    user_home = tmp_path / "home"
    tau_home = tmp_path / "tau"
    agents_home = tmp_path / "agents"
    cwd = tmp_path / "project"
    cwd.mkdir()

    _write_json(
        cwd / ".tau" / "mcp-adapter.json",
        {
            "settings": {"projectServers": "allow"},
            "mcpServers": {
                "both": {"command": "echo", "url": "https://example.com/mcp"},
                "neither": {"description": "broken"},
            },
        },
    )

    cfg = load_mcp_config(
        tau_home=tau_home,
        agents_home=agents_home,
        cwd=cwd,
        user_home=user_home,
        env={},
    )
    assert cfg.settings.project_servers == "ask"
    assert "both" not in cfg.servers
    assert "neither" not in cfg.servers
    assert len(cfg.diagnostics) == 2


def test_home_cwd_does_not_taint_user_tau_config_as_project(tmp_path: Path) -> None:
    user_home = tmp_path / "home"
    tau_home = user_home / ".tau"
    agents_home = user_home / ".agents"
    user_home.mkdir()

    _write_json(
        tau_home / "mcp.json",
        {
            "mcpServers": {
                "gmail": {"url": "https://gmailmcp.googleapis.com/mcp/v1"},
            }
        },
    )

    cfg = load_mcp_config(
        tau_home=tau_home,
        agents_home=agents_home,
        cwd=user_home,
        user_home=user_home,
        env={},
    )
    assert cfg.servers["gmail"].source_scope == "user"
    assert len(cfg.servers["gmail"].source_files) == 1
