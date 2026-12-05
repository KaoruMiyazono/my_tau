"""Supervise the frontend and collector as siblings, never as a model-turn tool."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable

from tau_personal.runtime.collector import ManagedCollector, collection_failure
from tau_personal.runtime.diagnostics import Reason


async def run_with_collection(
    collector: ManagedCollector, frontend: Callable[[], Awaitable[None]]
) -> None:
    tasks: list[asyncio.Task[None]] = []
    try:
        await collector.start()

        async def run_frontend() -> None:
            await frontend()

        app = asyncio.create_task(run_frontend(), name="personal-frontend")
        tasks.append(app)
        monitor = asyncio.create_task(collector.wait(), name="personal-collector-monitor")
        tasks.append(monitor)
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        if monitor in done:
            monitor.result()
            raise collection_failure(Reason.COLLECTION_EXIT)
        app.result()
    finally:
        for task in tasks:
            task.cancel()
        # Stop collection concurrently with draining model/frontend operations.
        stopping = asyncio.create_task(collector.aclose())

        async def finish() -> None:
            await asyncio.gather(*tasks, return_exceptions=True)
            await stopping

        drain = asyncio.create_task(finish())
        cancelled = False
        while not drain.done():
            try:
                await asyncio.shield(drain)
            except asyncio.CancelledError:
                cancelled = True
        drain.result()
        if cancelled:
            raise asyncio.CancelledError
