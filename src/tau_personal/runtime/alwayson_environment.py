"""Process-local, expiring tool capabilities; never put handles in os.environ."""

from __future__ import annotations

import asyncio
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from tau_personal.alwayson.models import Route
from tau_personal.alwayson.store import PlatformStore
from tau_personal.runtime.diagnostics import Diagnostic, Reason, SafeFailure, Stage
from tau_personal.runtime.timers import utc_now


@dataclass(slots=True)
class AlwaysOnBinding:
    store: PlatformStore = field(repr=False)
    wake: Callable[[], None] = field(repr=False)
    now: Callable[[], datetime] = field(default=utc_now, repr=False)
    zone: str | None = None
    active: bool = True
    thread: int = field(default_factory=threading.get_ident, repr=False)


@dataclass(slots=True)
class RunLease:
    store: PlatformStore = field(repr=False)
    run_id: int
    task: asyncio.Task[Any] | None = field(default_factory=asyncio.current_task, repr=False)
    active: bool = True
    route: Route | None = None


_BINDING: ContextVar[AlwaysOnBinding | None] = ContextVar("personal-alwayson-binding", default=None)
_RUN: ContextVar[RunLease | None] = ContextVar("personal-alwayson-run", default=None)


def current_binding() -> AlwaysOnBinding | None:
    return _BINDING.get()


@contextmanager
def binding_environment(binding: AlwaysOnBinding | None) -> Iterator[None]:
    token = _BINDING.set(binding)
    try:
        yield
    finally:
        _BINDING.reset(token)


@contextmanager
def run_environment(store: PlatformStore, run_id: int | None) -> Iterator[None]:
    lease = RunLease(store, run_id) if run_id is not None else None
    if lease is not None:
        row = store.db.execute("SELECT route_id FROM runs WHERE id=?", (run_id,)).fetchone()
        if row is not None:
            lease.route = store.route(str(row[0]))
    token = _RUN.set(lease)
    try:
        yield
    finally:
        if lease is not None:
            lease.active = False
        _RUN.reset(token)


def require_run(binding: AlwaysOnBinding | None) -> RunLease:
    lease = _RUN.get()
    if (
        binding is None
        or not binding.active
        or binding.thread != threading.get_ident()
        or lease is None
        or not lease.active
        or lease.task is None
        or lease.task.cancelling() > 0
        or lease.store is not binding.store
    ):
        raise SafeFailure(Diagnostic(Stage.REQUEST, Reason.CONDITION))
    row = binding.store.db.execute("SELECT status FROM runs WHERE id=?", (lease.run_id,)).fetchone()
    if row is None or row[0] != "running":
        raise SafeFailure(Diagnostic(Stage.REQUEST, Reason.CONDITION))
    return lease
