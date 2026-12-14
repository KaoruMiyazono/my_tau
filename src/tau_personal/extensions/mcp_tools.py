"""Explicit entry point for the isolated Personal Agent MCP profile."""

from extensions.tau_mcp.extension import create_mcp_extension

setup = create_mcp_extension(headless_profile=True)
