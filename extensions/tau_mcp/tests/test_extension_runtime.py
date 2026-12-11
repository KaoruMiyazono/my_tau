"""Integration test loading `extensions/tau_mcp` through Tau's real ExtensionRuntime."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

from tau_coding import TauResourcePaths
from tau_coding.extensions import ExtensionRuntime

EXTENSION_DIR = Path(__file__).resolve().parents[1]


def test_loads_through_real_extension_runtime(tmp_path: Path) -> None:
    paths = TauResourcePaths(
        root=tmp_path / "tau",
        cwd=tmp_path / "project",
        agents_root=tmp_path / "agents",
    )
    runtime = ExtensionRuntime()
    runtime.load(paths, extra_paths=(EXTENSION_DIR,), include_resource_dirs=False)

    assert runtime.extension_names == ("tau_mcp",)
    assert not runtime.diagnostics

    tool_names = [tool.name for tool in runtime.compose_tools(())]
    assert "mcp" in tool_names

    registry = runtime.build_command_registry()
    cmd = registry.get("mcp")
    assert cmd is not None
    assert registry.get("mcp-adapter") is not None

    result = cmd.handler(SimpleNamespace(args="status"))  # type: ignore[arg-type]
    assert result.message is not None
    assert "No MCP servers configured" in result.message
