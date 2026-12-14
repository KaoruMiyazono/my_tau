"""MCP server lifecycle loop: idle shutdown and keep-alive reconnect with backoff."""

from __future__ import annotations

import asyncio
import contextlib
import time
from collections.abc import Callable
from dataclasses import dataclass

from .manager import McpServerManager

KEEP_ALIVE_RETRY_BASE_SECONDS = 30.0
KEEP_ALIVE_RETRY_MAX_SECONDS = 300.0
DEFAULT_HEALTH_CHECK_INTERVAL_SECONDS = 30.0


@dataclass(slots=True)
class _RetryState:
    attempts: int = 0
    next_attempt_at: float = 0.0


class McpLifecycleManager:
    """Runs periodic idle-shutdown checks and keep-alive reconnection with backoff."""

    # 初始化生命周期管理器与指数退避重试参数
    def __init__(
        self,
        manager: McpServerManager,
        *,
        on_state_change: Callable[[], None] | None = None,
        interval_seconds: float = DEFAULT_HEALTH_CHECK_INTERVAL_SECONDS,
        retry_base_seconds: float = KEEP_ALIVE_RETRY_BASE_SECONDS,
        retry_max_seconds: float = KEEP_ALIVE_RETRY_MAX_SECONDS,
    ) -> None:
        self._manager = manager
        self._on_state_change = on_state_change
        self._interval_seconds = interval_seconds
        self._retry_base_seconds = retry_base_seconds
        self._retry_max_seconds = retry_max_seconds
        self._retry_states: dict[str, _RetryState] = {}
        self._activated_lazy_keep_alive: set[str] = set()
        self._task: asyncio.Task[None] | None = None
        self._stopped = False

    # 标记 lazy-keep-alive 服务器已被首次使用，后续进入常驻保活集合
    def mark_activated(self, server_name: str) -> None:
        """Record that a ``lazy-keep-alive`` server has been used and should stay resident."""
        cfg = self._manager.config.servers.get(server_name)
        if cfg is not None and cfg.lifecycle == "lazy-keep-alive":
            self._activated_lazy_keep_alive.add(server_name)

    # 连接恢复或手动重连后清空该服务器的退避计数
    def reset_backoff(self, server_name: str) -> None:
        """Clear reconnect backoff after a manual connect or successful recovery."""
        self._retry_states.pop(server_name, None)

    # 查询距离下次允许重连还剩多少秒，若立即可连则返回 None
    def next_retry_delay(self, server_name: str) -> float | None:
        """Return remaining backoff seconds for ``server_name``, or ``None`` if ready."""
        state = self._retry_states.get(server_name)
        if state is None:
            return None
        remaining = state.next_attempt_at - time.monotonic()
        return max(0.0, remaining)

    # 判断该服务器当前是否属于需要后台保活重连的对象
    def _should_keep_alive(self, server_name: str) -> bool:
        cfg = self._manager.config.servers.get(server_name)
        if cfg is None or self._manager.is_server_blocked(cfg) is not None:
            return False
        if cfg.lifecycle == "keep-alive":
            return True
        return cfg.lifecycle == "lazy-keep-alive" and server_name in self._activated_lazy_keep_alive

    # 执行单轮巡检：重连断开的保活服务器并回收超时的空闲懒连接
    async def run_once(self) -> tuple[list[str], list[str]]:
        """Execute one convergence pass: reconnect keep-alive servers and reap idle lazy ones.

        Returns ``(reconnected_names, idle_closed_names)``.
        """
        reconnected: list[str] = []
        now = time.monotonic()

        for name in list(self._manager.config.servers):
            if not self._should_keep_alive(name):
                continue
            status = self._manager.get_status(name)
            if status == "connected":
                self._retry_states.pop(name, None)
                continue

            retry = self._retry_states.get(name)
            if retry is not None and now < retry.next_attempt_at:
                continue

            try:
                await self._manager.connect(name)
                self._retry_states.pop(name, None)
                reconnected.append(name)
            except Exception:
                attempts = (retry.attempts + 1) if retry is not None else 1
                delay = min(
                    self._retry_base_seconds * (2 ** (attempts - 1)),
                    self._retry_max_seconds,
                )
                self._retry_states[name] = _RetryState(
                    attempts=attempts,
                    next_attempt_at=time.monotonic() + delay,
                )

        idle_closed = await self._manager.close_idle()
        if (reconnected or idle_closed) and self._on_state_change is not None:
            with contextlib.suppress(Exception):
                self._on_state_change()
        return reconnected, idle_closed

    # 后台周期性巡检主循环（默认每 30 秒运行一次）
    async def _loop(self) -> None:
        while not self._stopped:
            await asyncio.sleep(self._interval_seconds)
            if self._stopped:
                break
            with contextlib.suppress(Exception):
                await self.run_once()

    # 在当前事件循环上启动后台生命周期巡检任务
    def start(self) -> None:
        """Start the periodic background lifecycle task on the running event loop."""
        if self._task is not None and not self._task.done():
            return
        self._stopped = False
        self._task = asyncio.get_running_loop().create_task(self._loop())

    # 取消并等待后台生命周期巡检任务干净退出
    async def stop(self) -> None:
        """Stop the background lifecycle task cleanly."""
        self._stopped = True
        task = self._task
        self._task = None
        if task is not None and not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
