"""Additional namespace/scope boundaries, without any real channel or model."""

import sqlite3
from pathlib import Path

import pytest

from tau_coding.session_manager import SessionManager
from tau_personal.alwayson.models import BindingMismatch, ServiceScope
from tau_personal.alwayson.store import PlatformStore
from tau_personal.runtime.host import HostSettings
from tau_personal.runtime.session_listing import list_sessions_text
from tau_personal.tests.platform_v1_fixture import BINDING, T0, make_v1
from tau_personal.tests.test_platform_migration_p2 import encode, opened


def test_custom_old_event_ids_are_not_misinterpreted_as_telegram_message_ids(
    tmp_path: Path,
) -> None:
    path = tmp_path / "old.db"
    make_v1(path)
    db = sqlite3.connect(path)
    for ident, external in ((6, "9"), (7, "p2:custom")):
        db.execute(
            "INSERT INTO events VALUES(?,?,'telegram',?,'main','prompt','{}','done')",
            (ident, T0, external),
        )
    db.commit()
    db.close()
    state = opened(path, ServiceScope("synthetic-owner", Path(BINDING[3])))
    try:
        assert state.claim(9, "health", "") == "duplicate"
        assert (
            state.claim_ingress(state.default_route, "p2:custom", "prompt", "new synthetic")
            == "duplicate"
        )
        assert (
            state.admit_routed_event(state.default_route, "p2:custom", "new synthetic", T0) is None
        )
        assert state.db.execute("SELECT COUNT(*) FROM events").fetchone()[0] == 7
    finally:
        state.aclose()


def test_implicit_legacy_scope_cannot_register_channels(tmp_path: Path) -> None:
    state = opened(tmp_path / "state.db")
    try:
        with pytest.raises(BindingMismatch):
            state.register_instance("web:local", "web", "synthetic", encode_delivery=encode)
        assert state.db.execute("SELECT COUNT(*) FROM channel_bindings").fetchone()[0] == 1
    finally:
        state.aclose()


def test_routed_backpressure_is_bounded_and_rejected_ingress_is_not_replayed(
    tmp_path: Path,
) -> None:
    state = opened(tmp_path / "state.db", ServiceScope("synthetic-owner", Path(BINDING[3])))
    try:
        state.register_instance("web:local", "web", "synthetic", encode_delivery=encode)
        route = state.conversation("web:local", "synthetic", "synthetic")
        assert state.admit_routed_event(route, "first", "synthetic", T0, capacity=1) is not None
        assert state.admit_routed_event(route, "second", "synthetic", T0, capacity=1) is None
        assert state.db.execute(
            "SELECT status FROM ingress_receipts WHERE external_id='second'"
        ).fetchone() == ("rejected",)
        event = state.claim_routed_event()
        assert event is not None
        state.mark_events([event.id], "done")
        assert state.admit_routed_event(route, "second", "synthetic", T0, capacity=1) is None
    finally:
        state.aclose()


def test_rotated_foreign_native_history_stays_hidden_from_legacy_aliases_and_listing(
    tmp_path: Path,
) -> None:
    work = tmp_path / "work"
    work.mkdir()
    cfg = HostSettings(work, tmp_path / "native", "fake", 1_000_000)
    manager = SessionManager(cfg.tau_paths)
    records = [
        manager.prepare_session(cwd=work, model="fake", provider_name="synthetic", title=title)
        for title in ("LEGACY_SYNTHETIC", "WEB_PRIVATE_OLD", "WEB_PRIVATE_NEW")
    ]
    for record in records:
        manager.index_session(record)
    state = PlatformStore(
        tmp_path / "state.db",
        binding=(123, 7, 7, str(work)),
        encode_delivery=encode,
        scope=ServiceScope("synthetic-owner", work),
    )
    try:
        state.register_instance("web:local", "web", "synthetic", encode_delivery=encode)
        route = state.conversation("web:local", "synthetic", "synthetic")
        state.set_native_route(route, "main", records[1].id)
        state.set_native_route(route, "main", records[2].id)
        state.db.execute(
            "INSERT INTO session_numbers(number,native_id) VALUES(99,?)", (records[1].id,)
        )
        assert not state.legacy_session_visible(records[1].id)
        assert state.native_session(99) is None
        result = list_sessions_text(
            cfg, numbers_for=state.session_numbers, visible=state.legacy_session_visible
        )
        assert "共 1 个" in result and "LEGACY_SYNTHETIC" in result and "WEB_PRIVATE" not in result
        with pytest.raises(BindingMismatch):
            state.set_native_route(state.default_route, "main", records[1].id)
    finally:
        state.aclose()


def test_service_scope_uses_canonical_workspace_but_never_changes_old_binding_bytes(
    tmp_path: Path,
) -> None:
    work = tmp_path / "work"
    work.mkdir()
    alias = tmp_path / "alias"
    alias.symlink_to(work, target_is_directory=True)
    binding = (123, 7, 7, str(work))
    path = tmp_path / "state.db"
    state = PlatformStore(
        path, binding=binding, encode_delivery=encode, scope=ServiceScope("synthetic-owner", alias)
    )
    try:
        before = state.db.execute("SELECT value FROM meta WHERE key='binding'").fetchone()
        assert state.db.execute("SELECT workspace FROM service_scope").fetchone() == (
            str(work.resolve()),
        )
    finally:
        state.aclose()
    same = PlatformStore(
        path, binding=binding, encode_delivery=encode, scope=ServiceScope("synthetic-owner", work)
    )
    try:
        assert same.db.execute("SELECT value FROM meta WHERE key='binding'").fetchone() == before
    finally:
        same.aclose()
