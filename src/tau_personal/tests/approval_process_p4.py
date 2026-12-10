"""Owned SQLite-only subprocess targets for P4 CAS/crash acceptance."""

import os
import sqlite3
from pathlib import Path
from typing import Protocol

from tau_personal.alwayson import migrations
from tau_personal.alwayson.approval_models import Decision
from tau_personal.alwayson.approvals import ApprovalStore
from tau_personal.tests.approval_p4_fixture import TOOL, actor, at, opened


class Start(Protocol):
    def wait(self, timeout: float | None = None) -> bool: ...


class Results(Protocol):
    def put(self, value: tuple[str, int]) -> None: ...


def decide(
    path: str, code: str, digest: str, decision: Decision, start: Start, results: Results
) -> None:
    if not start.wait(10):
        results.put(("not_started", -1))
        return
    state = opened(Path(path))
    try:
        repo = ApprovalStore(state, [TOOL])
        row = repo.decide(
            actor(state.default_route),
            code,
            decision,
            expected_version=3,
            expected_hash=digest,
            source_ref="synthetic-" + decision,
            now=at(1),
        )
        results.put((row.status, row.version))
    finally:
        state.aclose()


def crash_upgrade(path: str) -> None:
    def die(db: sqlite3.Connection, stage: str) -> None:
        if stage == "v3:tables":
            os._exit(74)

    migrations._checkpoint = die
    state = opened(Path(path))
    state.aclose()
