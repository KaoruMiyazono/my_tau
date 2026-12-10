"""Disposable SQLite-only subprocess targets; never real frontend/service processes."""

from __future__ import annotations

import os
import sqlite3
from pathlib import Path
from typing import Protocol

from tau_personal.alwayson import migrations
from tau_personal.alwayson.models import ServiceScope
from tau_personal.alwayson.store import PlatformStore
from tau_personal.tests.platform_v1_fixture import BINDING, T0


class Start(Protocol):
    def wait(self, timeout: float | None = None) -> bool: ...


class Results(Protocol):
    def put(self, value: tuple[str, bool]) -> None: ...


def encode(text: str) -> tuple[str, ...]:
    return (text,)


def concurrent_admission(path: str, start: Start, results: Results) -> None:
    if not start.wait(10):
        results.put(("not_started", False))
        return
    try:
        state = PlatformStore(
            Path(path),
            binding=BINDING,
            encode_delivery=encode,
            scope=ServiceScope("synthetic-owner", Path(BINDING[3])),
        )
        try:
            state.register_instance("web:local", "web", "synthetic", encode_delivery=encode)
            route = state.conversation("web:local", "synthetic-peer", "synthetic-target")
            ident = state.admit_routed_event(route, "same", "synthetic", T0)
            results.put(("ok", ident is not None))
        finally:
            state.aclose()
    except Exception:
        results.put(("failed", False))


def crash_upgrade(path: str) -> None:
    def die(db: sqlite3.Connection, stage: str) -> None:
        if stage == "copied:runs":
            os._exit(73)

    migrations._checkpoint = die
    state = PlatformStore(Path(path), binding=BINDING, encode_delivery=encode)
    state.aclose()
