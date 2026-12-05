"""Own one explicit external collector. No imports, shell, PID-file control or retries."""

from __future__ import annotations

import asyncio
import json
import os
import signal
import sys
from collections.abc import Callable
from contextlib import suppress
from pathlib import Path

from tau_personal.runtime.collector_settings import CollectorSettings
from tau_personal.runtime.diagnostics import Diagnostic, Reason, SafeFailure, Stage

MAX_CHECK_BYTES = 16384


def collection_failure(reason: Reason) -> SafeFailure:
    return SafeFailure(Diagnostic(Stage.COLLECTION, reason))


def _waiting_notice() -> None:
    print("采集器尚未确认退出，继续等待并保留应用锁；未强杀、未启动替代进程。", file=sys.stderr)


class ManagedCollector:
    def __init__(
        self,
        settings: CollectorSettings,
        *,
        check_timeout: float = 15,
        startup_observation: float = 0.5,
        shutdown_grace: float = 90,
        on_waiting: Callable[[], None] = _waiting_notice,
    ) -> None:
        if check_timeout <= 0 or startup_observation < 0 or shutdown_grace <= 0:
            raise ValueError("Invalid collector timing")
        self.settings = settings
        self.check_timeout = check_timeout
        self.startup_observation = startup_observation
        self.shutdown_grace = shutdown_grace
        self.on_waiting = on_waiting
        self.stop_overdue = False
        self._process: asyncio.subprocess.Process | None = None
        self._stop_task: asyncio.Task[None] | None = None
        self._started = False
        self._closing = False

    @property
    def pid(self) -> int | None:
        return self._process.pid if self._process is not None else None

    @property
    def running(self) -> bool:
        return self._process is not None and self._process.returncode is None

    async def _spawn(self, operation: str) -> asyncio.subprocess.Process:
        if operation not in {"check", "run"}:
            raise ValueError("Unsupported operation")
        argv = self.settings.argv("check" if operation == "check" else "run")
        spawn = asyncio.create_task(
            asyncio.create_subprocess_exec(
                *argv,
                cwd=self.settings.entrypoint.resolve().parent,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE
                if operation == "check"
                else asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
                start_new_session=True,
                limit=MAX_CHECK_BYTES,
            )
        )
        cancelled = False
        while not spawn.done():
            try:
                await asyncio.shield(spawn)
            except asyncio.CancelledError:
                cancelled = True
        # Acquire ownership even if cancellation arrived during process creation.
        self._process = spawn.result()
        if cancelled:
            raise asyncio.CancelledError
        return self._process

    async def _check(self) -> None:
        child = await self._spawn("check")
        assert child.stdout is not None
        data = bytearray()
        async with asyncio.timeout(self.check_timeout):
            while True:
                chunk = await child.stdout.read(min(4096, MAX_CHECK_BYTES + 1 - len(data)))
                if not chunk:
                    break
                data.extend(chunk)
                if len(data) > MAX_CHECK_BYTES:
                    raise collection_failure(Reason.COLLECTION_CHECK)
            code = await child.wait()
        if code != 0:
            raise collection_failure(Reason.COLLECTION_CHECK)
        reply = json.loads(data.decode("utf-8-sig"))
        if not isinstance(reply, dict) or reply.get("configuration_valid") is not True:
            raise collection_failure(Reason.COLLECTION_CHECK)
        devices, raw = reply.get("devices"), reply.get("raw_enabled")
        if (
            type(devices) is not int
            or not 1 <= devices <= 10000
            or type(raw) is not int
            or not 0 <= raw <= devices
        ):
            raise collection_failure(Reason.COLLECTION_CHECK)
        if raw != 0:
            raise collection_failure(Reason.COLLECTION_RAW)
        output = reply.get("output_directory")
        if not isinstance(output, str) or not Path(output).is_absolute():
            raise collection_failure(Reason.COLLECTION_CHECK)
        if Path(output).resolve() != self.settings.data_root.resolve():
            raise collection_failure(Reason.COLLECTION_ROOT)

    async def start(self) -> None:
        if self._started or self._closing:
            raise RuntimeError("Collector owner cannot restart")
        self._started = True
        try:
            if os.name != "posix":
                raise collection_failure(Reason.PLATFORM)
            await self._check()
            await self._spawn("run")
            await asyncio.sleep(self.startup_observation)
            if not self.running:
                raise collection_failure(Reason.COLLECTION_EXIT)
        except BaseException as error:
            await self.aclose()
            if isinstance(error, (asyncio.CancelledError, SafeFailure)):
                raise
            if not isinstance(error, Exception):
                raise
            raise collection_failure(Reason.COLLECTION_CHECK) from None

    async def wait(self) -> None:
        if self._process is None:
            raise RuntimeError("Collector not started")
        await self._process.wait()
        if not self._closing:
            raise collection_failure(Reason.COLLECTION_EXIT)

    async def _stop(self) -> None:
        child = self._process
        if child is None:
            return
        if child.returncode is None:
            with suppress(ProcessLookupError):
                child.send_signal(signal.SIGINT)

        async def reap() -> None:
            if child.stdout is not None:
                while await child.stdout.read(4096):
                    pass
            await child.wait()

        waiting = asyncio.create_task(reap())
        try:
            async with asyncio.timeout(self.shutdown_grace):
                await asyncio.shield(waiting)
        except TimeoutError:
            self.stop_overdue = True
            # No replacement/force kill. Hold caller's application lock until reaped.
            with suppress(Exception):
                self.on_waiting()
            await waiting

    async def aclose(self) -> None:
        self._closing = True
        if self._stop_task is None:
            self._stop_task = asyncio.create_task(self._stop())
        cancelled = False
        while not self._stop_task.done():
            try:
                await asyncio.shield(self._stop_task)
            except asyncio.CancelledError:
                cancelled = True
        self._stop_task.result()
        if cancelled:
            raise asyncio.CancelledError
