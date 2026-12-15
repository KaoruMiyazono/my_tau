"""Explicit entry point for the isolated Personal Agent MCP profile."""

from extensions.tau_mcp.extension import create_mcp_extension

from tau_coding.extensions import ExtensionAPI
from tau_personal.runtime.mcp_environment import current_mcp_binding


def setup(api: ExtensionAPI) -> None:
    binding = current_mcp_binding()
    create_mcp_extension(
        headless_profile=True,
        bind_headless=binding.bind if binding is not None else None,
        unbind_headless=binding.unbind if binding is not None else None,
    )(api)
