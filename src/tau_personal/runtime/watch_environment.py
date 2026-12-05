"""Scoped environment bridge for native extension setup in the single-loop host."""

from __future__ import annotations

import asyncio
import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from weakref import WeakKeyDictionary

WATCH_ROOT_ENV = "TAU_PERSONAL_WATCH_DATA_ROOT"
_LOCKS: WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Lock] = WeakKeyDictionary()


@asynccontextmanager
async def watch_environment(root: Path | None) -> AsyncIterator[None]:
    loop = asyncio.get_running_loop()
    lock = _LOCKS.setdefault(loop, asyncio.Lock())
    async with lock:
        previous = os.environ.get(WATCH_ROOT_ENV)
        if root is None:
            os.environ.pop(WATCH_ROOT_ENV, None)
        else:
            os.environ[WATCH_ROOT_ENV] = str(root.resolve())
        try:
            yield
        finally:
            if previous is None:
                os.environ.pop(WATCH_ROOT_ENV, None)
            else:
                os.environ[WATCH_ROOT_ENV] = previous
