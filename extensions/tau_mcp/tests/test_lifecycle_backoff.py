"""Tests for McpLifecycleManager keep-alive reconnection, backoff, and lazy-keep-alive."""

from __future__ import annotations

import asyncio
import sys
from contextlib import AsyncExitStack
from dataclasses import dataclass
from pathlib import Path
from typing import Any

EXT_ROOT = Path(__file__).resolve().parents[2]
if str(EXT_ROOT) not in sys.path:
    sys.path.insert(0, str(EXT_ROOT))

from tau_mcp.cache import MetadataCache  # noqa: E402
from tau_mcp.lifecycle import McpLifecycleManager  # noqa: E402
from tau_mcp.manager import McpServerManager  # noqa: E402
from tau_mcp.types import McpConfig, ServerConfig  # noqa: E402


@dataclass
class _EmptyList:
    tools: list[Any]


@dataclass
class _EmptyInit:
    instructions: str | None = None


class _HealthySession:
    async def initialize(self) -> _EmptyInit:
        return _EmptyInit()

    async def list_tools(self, *, params: Any = None) -> _EmptyList:
        del params
        return _EmptyList(tools=[])

    async def call_tool(
        self,
        name: str,
        arguments: dict[str, Any] | None = None,
        read_timeout_seconds: float | None = None,
        progress_callback: Any = None,
    ) -> Any:
        del name, arguments, read_timeout_seconds, progress_callback
        return None


def test_keep_alive_backoff_and_recovery(tmp_path: Path) -> None:
    async def _run() -> None:
        should_fail = True
        attempts = 0

        async def _factory(server: ServerConfig, stack: AsyncExitStack) -> _HealthySession:
            nonlocal attempts
            del server, stack
            attempts += 1
            if should_fail:
                raise ConnectionError("server unreachable")
            return _HealthySession()

        cfg = McpConfig(
            servers={
                "ka": ServerConfig(
                    name="ka", url="http://127.0.0.1:9999/mcp", lifecycle="keep-alive"
                ),
            }
        )
        cache = MetadataCache(tmp_path / "cache.json")
        manager = McpServerManager(cfg, cache, session_factory=_factory)
        lifecycle = McpLifecycleManager(
            manager,
            retry_base_seconds=0.05,
            retry_max_seconds=0.2,
        )

        # Pass 1: fails and schedules backoff
        reconnected, _ = await lifecycle.run_once()
        assert reconnected == []
        assert attempts == 1
        delay = lifecycle.next_retry_delay("ka")
        assert delay is not None and delay > 0

        # Immediate pass 2: skipped due to backoff
        await lifecycle.run_once()
        assert attempts == 1

        # Wait past backoff and allow recovery
        await asyncio.sleep(0.06)
        should_fail = False
        reconnected2, _ = await lifecycle.run_once()
        assert reconnected2 == ["ka"]
        assert attempts == 2
        assert lifecycle.next_retry_delay("ka") is None
        await manager.close_all()

    asyncio.run(_run())


def test_lazy_keep_alive_only_reconnects_after_activation(tmp_path: Path) -> None:
    async def _run() -> None:
        connects = 0

        async def _factory(server: ServerConfig, stack: AsyncExitStack) -> _HealthySession:
            nonlocal connects
            del server, stack
            connects += 1
            return _HealthySession()

        cfg = McpConfig(
            servers={
                "lka": ServerConfig(name="lka", command="fake", lifecycle="lazy-keep-alive"),
            }
        )
        cache = MetadataCache(tmp_path / "cache.json")
        manager = McpServerManager(cfg, cache, session_factory=_factory)
        lifecycle = McpLifecycleManager(manager, retry_base_seconds=0.01)

        # Before activation: run_once does not connect it
        reconnected, _ = await lifecycle.run_once()
        assert reconnected == []
        assert connects == 0

        # After activation: run_once reconnects if disconnected
        lifecycle.mark_activated("lka")
        reconnected2, _ = await lifecycle.run_once()
        assert reconnected2 == ["lka"]
        assert connects == 1
        await manager.close_all()

    asyncio.run(_run())
