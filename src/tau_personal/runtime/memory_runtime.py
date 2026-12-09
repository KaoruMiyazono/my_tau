"""Explicit async lifetime bridge; no channel identity or second Agent runtime."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from tau_personal.runtime.memory_consolidation import ConsolidationOwner
    from tau_personal.runtime.memory_gate import GateClient

from tau_personal.memory import MemoryConfig, MemoryService
from tau_personal.memory.models import MemoryCode, MemoryFailure


async def in_thread[T](function: Callable[[], T]) -> T:
    task = asyncio.create_task(asyncio.to_thread(function))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        while not task.done():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                continue
            except Exception:
                break
        if not task.cancelled():
            task.exception()
        raise


class MemoryRuntime:
    def __init__(self, config: MemoryConfig) -> None:
        self.config = config
        self.service: MemoryService | None = None
        self.lock = asyncio.Lock()
        self.closed = False
        self._close_task: asyncio.Task[None] | None = None

    async def start(self) -> None:
        async with self.lock:
            if self.closed:
                raise MemoryFailure(MemoryCode.CLOSED)
            if self.service is None:

                def create() -> None:
                    self.service = MemoryService(self.config)

                try:
                    await in_thread(create)
                except BaseException:
                    if self.service is not None:
                        try:
                            await in_thread(self.service.close)
                        finally:
                            self.service = None
                    raise

    async def call[T](self, function: Callable[[MemoryService], T]) -> T:
        async with self.lock:
            if self.closed or self.service is None:
                raise MemoryFailure(MemoryCode.CLOSED)
            service = self.service
            return await in_thread(lambda: function(service))

    async def _close(self) -> None:
        async with self.lock:
            if self.service is not None:
                service, self.service = self.service, None
                await in_thread(service.close)

    async def aclose(self) -> None:
        self.closed = True
        if self._close_task is None:
            self._close_task = asyncio.create_task(self._close(), name="personal-memory-close")
        cancelled = False
        while not self._close_task.done():
            try:
                await asyncio.shield(self._close_task)
            except asyncio.CancelledError:
                cancelled = True
        self._close_task.result()
        if cancelled:
            raise asyncio.CancelledError


@dataclass(frozen=True)
class MemoryBinding:
    runtime: MemoryRuntime
    rules: str = field(repr=False)
    gate: GateClient | None = field(default=None, repr=False)
    consolidation: ConsolidationOwner | None = field(default=None, repr=False)


_BINDING: ContextVar[MemoryBinding | None] = ContextVar("personal_memory", default=None)


def current_binding() -> MemoryBinding:
    binding = _BINDING.get()
    if binding is None or binding.runtime.closed:
        raise MemoryFailure(MemoryCode.DISABLED)
    return binding


@contextmanager
def memory_environment(binding: MemoryBinding | None) -> Iterator[None]:
    token = _BINDING.set(binding)
    try:
        yield
    finally:
        _BINDING.reset(token)
