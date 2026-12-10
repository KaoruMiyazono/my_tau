"""Atomic V1->V2 acceptance, using an independent old SQL fixture."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from tau_personal.alwayson import migrations
from tau_personal.alwayson.migrations import SchemaFailure
from tau_personal.alwayson.models import BindingMismatch, ServiceScope
from tau_personal.alwayson.schema import (
    DEFAULT_INSTANCE,
    DEFAULT_ROUTE,
    LEGACY_COLUMNS,
)
from tau_personal.alwayson.store import PlatformStore
from tau_personal.channels.telegram.store import ChannelStore
from tau_personal.tests.platform_v1_fixture import BINDING, T0, T1, dump, make_v1


def encode(text: str) -> tuple[str, ...]:
    return (text,)


def opened(path: Path, scope: ServiceScope | None = None, *, adopt: bool = False) -> PlatformStore:
    return PlatformStore(
        path, binding=BINDING, encode_delivery=encode, scope=scope, adopt_legacy_scope=adopt
    )


@pytest.mark.parametrize("full", [False, True])
@pytest.mark.parametrize("marker", [False, True])
def test_independent_old_four_and_seven_table_upgrades_preserve_every_original_column(
    tmp_path: Path, full: bool, marker: bool
) -> None:
    path = tmp_path / "old.db"
    make_v1(path, full=full, marker=marker)
    before = dump(path)
    state = opened(path)
    try:
        assert dict(state.db.execute("SELECT * FROM meta"))["platform_schema"] == "3"
        for table in ("requests", "session_numbers"):
            assert list(state.db.execute(f"SELECT * FROM {table} ORDER BY 1")) == before[table]
        for table, columns in LEGACY_COLUMNS.items():
            expected = before.get(table, [])
            assert (
                state.db.execute(f"SELECT {columns} FROM {table} ORDER BY 1").fetchall() == expected
            )
        assert dict(state.db.execute("SELECT name,seq FROM sqlite_sequence")) == {
            str(row[0]): row[1] for row in before["sqlite_sequence"]
        }
        assert (
            state.offset == 51
            and state.current_session == "old-main"
            and state.patrol_session == "old-patrol"
        )
        assert state.native_session(7) == "old-main"
        assert state.session_numbers(["new-alias"])["new-alias"] == 21
        assert state.db.execute("SELECT native_session_id FROM runs").fetchall() == (
            [(None,), (None,)] if full else []
        )
        assert state.db.execute("PRAGMA synchronous").fetchone()[0] == 2
        assert state.db.execute("PRAGMA journal_mode").fetchone()[0] == "delete"
        assert state.db.execute("PRAGMA foreign_key_check").fetchall() == []
        assert state.db.execute("SELECT explicit,owner FROM service_scope").fetchone() == (0, None)
        assert state.default_route.instance_id == DEFAULT_INSTANCE
        if full:
            ident = state.insert_event("timer", "p2:new", "main", "timer", {}, T1)
            assert ident == 100
            timer = state.insert_timer(
                created_at=T0, due_at=T1, note="synthetic", idempotency_key="new"
            )
            assert timer == 201
            unchanged = state.get_event(2)
            assert unchanged is not None and unchanged.status == "claimed"  # no recovery
            assert state.db.execute("SELECT status FROM runs WHERE id=1").fetchone() == ("running",)
    finally:
        state.aclose()
    stable = dump(path)
    opened(path).aclose()
    assert dump(path) == stable  # no re-distillation/resegmentation or repeated metadata changes


@pytest.mark.parametrize(
    "stage",
    [
        "validated",
        "renamed",
        "created",
        "copied:events",
        "copied:timers",
        "copied:runs",
        "copied:outbox",
        "backfilled",
        "verified",
        "versioned",
    ],
)
def test_failure_at_each_upgrade_boundary_rolls_back_every_table_and_sequence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stage: str
) -> None:
    path = tmp_path / "old.db"
    make_v1(path)
    before = dump(path)

    def refuse(db: sqlite3.Connection, where: str) -> None:
        if where == stage:
            raise RuntimeError("synthetic migration refusal")

    monkeypatch.setattr(migrations, "_checkpoint", refuse)
    with pytest.raises(RuntimeError, match="synthetic migration refusal"):
        opened(path)
    assert dump(path) == before
    monkeypatch.undo()
    opened(path).aclose()
    assert {str(row[0]): row[1] for row in dump(path)["meta"]}["platform_schema"] == "3"


@pytest.mark.parametrize(
    "failure",
    ["wrong_binding", "new_version", "partial", "alien_table", "changed_check", "old_trigger"],
)
def test_unknown_damaged_or_wrong_binding_database_is_not_adopted_or_rewritten(
    tmp_path: Path, failure: str
) -> None:
    path = tmp_path / "bad.db"
    make_v1(path)
    db = sqlite3.connect(path)
    if failure == "new_version":
        db.execute("INSERT INTO meta VALUES('platform_schema','99')")
    elif failure == "partial":
        db.execute("DROP TABLE timers")
    elif failure == "alien_table":
        db.execute("CREATE TABLE alien(value TEXT)")
    elif failure == "changed_check":
        db.execute("DROP TABLE events")
        db.execute("CREATE TABLE events(id INTEGER PRIMARY KEY,payload TEXT)")
    elif failure == "old_trigger":
        db.execute("CREATE TRIGGER old_extra AFTER INSERT ON outbox BEGIN SELECT 1; END")
    db.commit()
    db.close()
    before = dump(path)
    with pytest.raises((SchemaFailure, BindingMismatch)):
        PlatformStore(
            path,
            binding=(999, 7, 7, BINDING[3]) if failure == "wrong_binding" else BINDING,
            encode_delivery=encode,
        )
    assert dump(path) == before


@pytest.mark.parametrize(
    "change",
    [
        "missing_index",
        "bad_trigger",
        "cursor_drift",
        "native_drift",
        "receipt_drift",
        "target_drift",
    ],
)
def test_corrupt_v2_metadata_fails_closed_without_repairing_or_replaying(
    tmp_path: Path, change: str
) -> None:
    path = tmp_path / "v2.db"
    state = opened(path)
    state.claim(1, "prompt", "synthetic")
    state.aclose()
    db = sqlite3.connect(path)
    if change == "missing_index":
        db.execute("DROP INDEX events_route")
    elif change == "bad_trigger":
        db.execute("DROP TRIGGER requests_receipt_update")
    elif change == "cursor_drift":
        db.execute("UPDATE source_cursors SET value='7'")
    elif change == "native_drift":
        db.execute("UPDATE native_routes SET native_id='wrong'")
    elif change == "receipt_drift":
        db.execute("UPDATE ingress_receipts SET digest='wrong'")
    else:
        db.execute("UPDATE reply_routes SET target_ref='wrong'")
    db.commit()
    db.close()
    before = dump(path)
    with pytest.raises(SchemaFailure):
        opened(path)
    assert dump(path) == before


def test_explicit_scope_is_not_guessed_and_legacy_adoption_requires_opt_in(tmp_path: Path) -> None:
    path = tmp_path / "scope.db"
    state = opened(path)
    old_route = state.default_route
    state.aclose()
    scope = ServiceScope("synthetic-owner", Path(BINDING[3]))
    before = dump(path)
    with pytest.raises(BindingMismatch):
        opened(path, scope)
    assert dump(path) == before
    adopted = opened(path, scope, adopt=True)
    try:
        assert adopted.default_route.scope_version == old_route.scope_version + 1
        with pytest.raises(BindingMismatch):
            adopted.check_route(old_route)
    finally:
        adopted.aclose()
    opened(path, scope).aclose()
    # Existing Telegram-only configuration can still use only its original binding/route.
    ChannelStore(path, binding=BINDING).aclose()
    for other in (
        ServiceScope("other-owner", scope.workspace),
        ServiceScope(scope.owner, tmp_path),
    ):
        with pytest.raises(BindingMismatch):
            opened(path, other, adopt=True)


def test_explicit_scope_on_v1_and_canonical_workspace_do_not_require_a_legacy_guess(
    tmp_path: Path,
) -> None:
    path = tmp_path / "old.db"
    make_v1(path)
    scope = ServiceScope("synthetic-owner", Path(BINDING[3]))
    state = opened(path, scope)
    try:
        assert state.db.execute("SELECT owner,explicit FROM service_scope").fetchone() == (
            scope.owner,
            1,
        )
        assert state.default_route.route_id == DEFAULT_ROUTE
        assert state.db.execute("SELECT COUNT(*) FROM conversations").fetchone()[0] == 1
    finally:
        state.aclose()


def test_migration_does_not_enable_or_parse_reserved_pending_calls(tmp_path: Path) -> None:
    path = tmp_path / "old.db"
    make_v1(path)
    state = opened(path)
    try:
        assert state.db.execute(
            "SELECT pending_call,pending_hash FROM runs WHERE id=1"
        ).fetchone() == ("SYNTHETIC_RESERVED_CALL", "SYNTHETIC_RESERVED_HASH")
        assert state.db.execute("SELECT COUNT(*) FROM approvals").fetchone() == (0,)
        assert state.db.execute("SELECT COUNT(*) FROM approval_requests").fetchone() == (0,)
        with pytest.raises(ValueError):
            state.insert_event("approval", "invented", "main", "prompt", {}, T0)
    finally:
        state.aclose()


def test_sql_definition_normalization_never_erases_quoted_value_differences() -> None:
    assert migrations._normal("CREATE TABLE x (a TEXT DEFAULT 'pending')") != migrations._normal(
        "CREATE TABLE x (a TEXT DEFAULT 'p e n d i n g')"
    )
    assert migrations._normal("CREATE TABLE x (a TEXT DEFAULT 'pending')") != migrations._normal(
        "CREATE TABLE x (a TEXT DEFAULT 'PENDING')"
    )
