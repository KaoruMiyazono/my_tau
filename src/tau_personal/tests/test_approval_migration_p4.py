"""Independent V2->V3 transactions plus real owned subprocess CAS/crash tests."""

from __future__ import annotations

import multiprocessing
import sqlite3
from pathlib import Path

import pytest

from tau_personal.alwayson import migrations
from tau_personal.alwayson.approval_models import ApprovalFailure, Decision
from tau_personal.alwayson.approvals import ApprovalStore
from tau_personal.alwayson.migrations import SchemaFailure
from tau_personal.tests.approval_p4_fixture import TOOL, actor, opened, reserve_ready
from tau_personal.tests.approval_process_p4 import crash_upgrade, decide
from tau_personal.tests.approval_v2_fixture import make_v2
from tau_personal.tests.platform_v1_fixture import dump


def test_committed_v2_upgrades_additively_without_changing_any_original_row(tmp_path: Path) -> None:
    path = tmp_path / "old.db"
    make_v2(path)
    before = dump(path)
    state = opened(path)
    try:
        for name, rows in before.items():
            if name in {"schema", "meta", "runs"}:
                continue
            assert state.db.execute(f'SELECT * FROM "{name}" ORDER BY 1').fetchall() == rows
        columns = [str(row[1]) for row in state.db.execute("PRAGMA table_info(runs)")][:-3]
        assert (
            state.db.execute("SELECT " + ",".join(columns) + " FROM runs ORDER BY id").fetchall()
            == before["runs"]
        )
        assert state.db.execute("SELECT parked_at,version,phase FROM runs").fetchall() == [
            ("", 1, "agent")
        ]
        assert state.db.execute(
            "SELECT value FROM meta WHERE key='platform_schema'"
        ).fetchone() == ("3",)
        assert state.db.execute("PRAGMA synchronous").fetchone() == (2,)
        assert state.db.execute("PRAGMA foreign_key_check").fetchall() == []
        assert state.db.execute("SELECT COUNT(*) FROM approvals").fetchone() == (0,)
        with pytest.raises(ApprovalFailure, match="reserved"):
            ApprovalStore(state, [TOOL]).validate_inventory()
    finally:
        state.aclose()
    stable = dump(path)
    opened(path).aclose()
    assert dump(path) == stable


@pytest.mark.parametrize(
    "stage", ["validated", "v3:columns", "v3:tables", "v3:verified", "versioned"]
)
def test_v2_upgrade_failures_roll_back_schema_data_version_and_sequences(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    stage: str,
) -> None:
    path = tmp_path / "old.db"
    make_v2(path)
    before = dump(path)

    def fail(db: sqlite3.Connection, where: str) -> None:
        if where == stage:
            raise RuntimeError("synthetic upgrade fault")

    monkeypatch.setattr(migrations, "_checkpoint", fail)
    with pytest.raises(RuntimeError, match="synthetic upgrade fault"):
        opened(path)
    assert dump(path) == before
    monkeypatch.undo()
    opened(path).aclose()


@pytest.mark.parametrize(
    "change", ["unknown_version", "missing_table", "missing_trigger", "slot_scope"]
)
def test_unknown_or_inconsistent_v3_is_rejected_not_repaired(tmp_path: Path, change: str) -> None:
    path = tmp_path / "state.db"
    state = opened(path)
    reserve_ready(state)
    if change == "unknown_version":
        state.db.execute("UPDATE meta SET value='99' WHERE key='platform_schema'")
    elif change == "missing_table":
        state.db.execute("DROP TABLE approval_executions")
    elif change == "missing_trigger":
        state.db.execute("DROP TRIGGER approval_frozen")
    else:
        state.db.execute("PRAGMA foreign_keys=OFF")
        state.db.execute("UPDATE approval_slots SET scope_id='wrong'")
    state.aclose()
    before = dump(path)
    with pytest.raises(SchemaFailure):
        opened(path)
    assert dump(path) == before


def test_v3_reopen_does_not_rewrite_version_or_drop_extra_operator_triggers(tmp_path: Path) -> None:
    path = tmp_path / "state.db"
    state = opened(path)
    state.db.execute(
        "CREATE TRIGGER synthetic_no_meta_insert BEFORE INSERT ON meta "
        "BEGIN SELECT RAISE(ABORT,'synthetic unexpected insert'); END"
    )
    state.aclose()
    before = dump(path)
    opened(path).aclose()
    assert dump(path) == before


def test_real_process_crash_during_v3_upgrade_restores_independent_v2(tmp_path: Path) -> None:
    path = tmp_path / "old.db"
    make_v2(path)
    before = dump(path)
    ctx = multiprocessing.get_context("spawn")
    child = ctx.Process(target=crash_upgrade, args=(str(path),))
    try:
        child.start()
        child.join(20)
        assert child.exitcode == 74
        assert dump(path) == before
        opened(path).aclose()
    finally:
        if child.is_alive():
            child.terminate()  # only the owned disposable child
            child.join(10)
        child.close()


def test_two_owned_processes_compete_for_one_decision_cas_without_execution(tmp_path: Path) -> None:
    path = tmp_path / "state.db"
    state = opened(path)
    repo, ctx = reserve_ready(state)
    row = repo.waiting(ctx.route, actor=actor(ctx.route))[0]
    assert row.code is not None
    digest = state.db.execute("SELECT pending_hash FROM runs WHERE id=?", (ctx.run_id,)).fetchone()[
        0
    ]
    state.aclose()
    process = multiprocessing.get_context("spawn")
    start, results = process.Event(), process.Queue()
    choices: tuple[Decision, ...] = ("approve", "deny")
    children = [
        process.Process(target=decide, args=(str(path), row.code, digest, choice, start, results))
        for choice in choices
    ]
    try:
        for child in children:
            child.start()
        start.set()
        outcomes = [results.get(timeout=20) for _ in children]
        for child in children:
            child.join(10)
        assert all(child.exitcode == 0 for child in children)
        assert outcomes[0] == outcomes[1] and outcomes[0] in [("approved_queued", 4), ("denied", 4)]
        state = opened(path)
        try:
            assert state.db.execute("SELECT COUNT(*) FROM approval_executions").fetchone() == (0,)
            assert state.db.execute("SELECT COUNT(*) FROM approval_slots").fetchone() == (1,)
        finally:
            state.aclose()
    finally:
        for child in children:
            if child.is_alive():
                child.terminate()
                child.join(10)
            child.close()
        results.close()
        results.join_thread()
