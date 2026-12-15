"""Order MCP management against shutdown, bound to one native session generation."""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from extensions.tau_mcp.manager import McpServerManager


class McpBinding:
    def __init__(self) -> None:
        self.manager: McpServerManager | None = None
        self.refresh_lock = asyncio.Lock()
        self._closed = False

    def bind(self, manager: McpServerManager) -> None:
        if not self._closed:
            self.manager = manager

    async def unbind(self) -> None:
        self._closed = True
        self.manager = None  # Revoke before waiting; queued requests cannot start new refreshes.
        async with self.refresh_lock:
            pass


_CURRENT: ContextVar[McpBinding | None] = ContextVar("personal-mcp-generation", default=None)


def current_mcp_binding() -> McpBinding | None:
    return _CURRENT.get()


@contextmanager
def mcp_environment(binding: McpBinding | None) -> Iterator[None]:
    token = _CURRENT.set(binding)
    try:
        yield
    finally:
        _CURRENT.reset(token)
