"""Background run ownership for one Tau extension generation."""

import asyncio
from collections.abc import Awaitable, Callable, Sequence
from contextlib import suppress
from dataclasses import dataclass
from typing import Literal
from uuid import uuid4

from tau_agent.tools import ToolCancellationToken
from tau_agent.types import JSONValue
from tau_coding.extensions import ExtensionError

from .checkpoints import Checkpoint, CheckpointStore

type Outcome = tuple[Literal["completed", "error", "timeout"], str]
type RunStatus = Literal[
    "queued", "running", "stopping", "completed", "error", "timeout", "cancelled", "interrupted"
]


@dataclass(slots=True)
class Run:
    id: str
    agent: str
    task_text: str
    status: RunStatus = "queued"
    output: str = ""
    task: asyncio.Task[Outcome] | None = None
    history: str = ""
    resumed_from: str | None = None
    checkpoint_failed: bool = False
    trusted: bool = False

    def checkpoint(self) -> Checkpoint:
        status = self.status
        if status == "queued" or status == "running" or status == "stopping":
            status = "interrupted"
        return Checkpoint(
            id=self.id,
            agent=self.agent,
            task=self.task_text,
            status=status,
            output=self.output,
            history=self.history,
            resumed_from=self.resumed_from,
            trusted=self.trusted,
        )

    def summary(self, *, include_output: bool = False) -> dict[str, JSONValue]:
        result: dict[str, JSONValue] = {"id": self.id, "agent": self.agent, "status": self.status}
        if include_output and self.output:
            result["text"] = self.output
        if self.resumed_from:
            result["resumed_from"] = self.resumed_from
        if self.checkpoint_failed:
            result["checkpoint_failed"] = True
        return result

    @property
    def label(self) -> str:
        return f"{self.id} · {self.agent} ({self.status})"


type RunJob = Callable[[Run], Awaitable[Outcome]]


class BackgroundRuns:
    MAX_PENDING = 8
    MAX_RETAINED = 32

    def __init__(self, notify: Callable[[str], None], changed: Callable[[], None]) -> None:
        self._runs: dict[str, Run] = {}
        self._notify = notify
        self._changed = changed
        self._closed = False
        self.store: CheckpointStore | None = None

    def attach(self, store: CheckpointStore) -> None:
        if self.store is not None or self._closed:
            return
        self.store = store
        for record in store.load(self.MAX_RETAINED - len(self._runs)):
            self._runs[record.id] = Run(
                record.id,
                record.agent,
                record.task,
                record.status,
                record.output,
                history=record.history,
                resumed_from=record.resumed_from,
                trusted=record.trusted,
            )

    def changed(self) -> None:
        if not self._closed:
            with suppress(ExtensionError):
                self._changed()

    def start(self, jobs: Sequence[tuple[Run, RunJob]]) -> list[Run]:
        if self._closed:
            raise RuntimeError("Background runs are unavailable while the session shuts down")
        pending = sum(run.task is not None for run in self._runs.values())
        if pending + len(jobs) > self.MAX_PENDING:
            raise RuntimeError(
                f"At most {self.MAX_PENDING} background tasks may be queued or running"
            )

        saved: list[str] = []
        if self.store is not None:
            try:
                for run, _ in jobs:
                    self.store.save(run.checkpoint())
                    saved.append(run.id)
            except (OSError, ValueError) as exc:
                for run_id in saved:
                    with suppress(OSError):
                        self.store.remove(run_id)
                raise RuntimeError(
                    "Could not save background launch checkpoint; no task started"
                ) from exc

        while len(self._runs) + len(jobs) > self.MAX_RETAINED:
            oldest = next(key for key, run in self._runs.items() if run.task is None)
            if self.store is not None:
                # Restore is bounded even if the filesystem prevents pruning.
                with suppress(OSError):
                    self.store.remove(oldest)
            del self._runs[oldest]

        for run, job in jobs:
            self._runs[run.id] = run
            run.task = asyncio.create_task(self._execute(job, run), name=f"tau-subagent:{run.id}")
            run.task.add_done_callback(self._on_done(run))
        self.changed()
        return [run for run, _ in jobs]

    @staticmethod
    def new_run(agent: str, task: str, *, trusted: bool, resumed_from: str | None = None) -> Run:
        return Run(uuid4().hex, agent, task, resumed_from=resumed_from, trusted=trusted)

    @staticmethod
    async def _execute(job: RunJob, run: Run) -> Outcome:
        return await job(run)

    def _on_done(self, run: Run) -> Callable[[asyncio.Task[Outcome]], None]:
        def finish(task: asyncio.Task[Outcome]) -> None:
            run.task = None
            try:
                run.status, run.output = task.result()
            except asyncio.CancelledError:
                run.status = "cancelled"
            except Exception as exc:
                run.status = "error"
                run.output = f"Child execution failed ({type(exc).__name__})."
            if self.store is not None:
                try:
                    self.store.save(run.checkpoint())
                except (OSError, ValueError):
                    run.checkpoint_failed = True
            self.changed()
            if not self._closed and run.status != "cancelled":
                # A retired extension must never publish a late notification.
                with suppress(ExtensionError):
                    self._notify(f"Subagent {run.label}")

        return finish

    def list(self) -> list[Run]:
        return list(reversed(self._runs.values()))

    def get(self, run_id: str) -> Run:
        run = self._runs.get(run_id)
        if run is None:
            raise ValueError("Unknown background run ID; use subagent_status to list current runs")
        return run

    @staticmethod
    async def wait(run: Run, seconds: int, signal: ToolCancellationToken | None) -> None:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + seconds
        while True:
            if signal is not None and signal.is_cancelled():
                raise RuntimeError("Subagent wait cancelled; the background run continues")
            task = run.task
            remaining = deadline - loop.time()
            if task is None or remaining <= 0:
                return
            # A timed-out or cancelled waiter does not own or cancel this task.
            await asyncio.wait({task}, timeout=remaining if signal is None else min(0.1, remaining))

    @staticmethod
    def _request_stop(run: Run) -> asyncio.Task[Outcome] | None:
        task = run.task
        if task is not None and not task.done() and run.status != "stopping":
            run.status = "stopping"
            task.cancel()
        return task

    async def stop(self, run: Run) -> None:
        task = self._request_stop(run)
        self.changed()
        if task is not None:
            await asyncio.wait({task})

    async def shutdown(self) -> None:
        self._closed = True
        pending = [task for run in self._runs.values() if (task := self._request_stop(run))]
        if pending:
            await asyncio.wait(pending)
        self._runs.clear()
