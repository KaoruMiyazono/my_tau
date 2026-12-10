"""V2 storage routing/namespace acceptance, not a real Web Source/Sender."""

from __future__ import annotations

import sqlite3
from dataclasses import replace
from datetime import datetime
from pathlib import Path

import pytest

from tau_personal.alwayson.models import BindingMismatch, Route, ServiceScope
from tau_personal.alwayson.schema import DEFAULT_CONVERSATION, DEFAULT_INSTANCE
from tau_personal.alwayson.store import PlatformStore
from tau_personal.channels.telegram.store import ChannelStore
from tau_personal.runtime.timers import fire_timer
from tau_personal.runtime.waiting import cancel_waiting, list_waiting
from tau_personal.tests.platform_v1_fixture import BINDING, T0, T1, make_v1
from tau_personal.tests.test_platform_migration_p2 import encode, opened


def web(state: PlatformStore) -> Route:
    state.register_instance(
        "web:local", "web", "synthetic verified identity", encode_delivery=encode
    )
    return state.conversation("web:local", "synthetic-peer", "synthetic-target")


def scoped(path: Path) -> PlatformStore:
    return opened(path, ServiceScope("synthetic-owner", Path(BINDING[3])))


def test_instance_external_ids_are_independent_and_same_source_replay_is_deduplicated(
    tmp_path: Path,
) -> None:
    state = scoped(tmp_path / "state.db")
    try:
        route = web(state)
        assert state.admit_event(1, "prompt", "SYNTHETIC_MESSAGE", T0)
        second = state.admit_routed_event(route, "1", "SYNTHETIC_MESSAGE", T0)
        assert second is not None
        assert state.admit_routed_event(route, "1", "SYNTHETIC_MESSAGE", T0) is None
        assert not state.admit_event(1, "prompt", "SYNTHETIC_MESSAGE", T0)
        assert state.claim_ingress(route, "1", "prompt", "changed") == "conflict"
        assert state.db.execute("SELECT COUNT(*) FROM events").fetchone()[0] == 2
        rows = state.db.execute(
            "SELECT instance_id,external_id,digest_version FROM ingress_receipts "
            "ORDER BY instance_id"
        ).fetchall()
        assert rows == [(DEFAULT_INSTANCE, "1", 1), ("web:local", "1", 2)]
        assert "SYNTHETIC_MESSAGE" not in repr(
            state.db.execute("SELECT * FROM ingress_receipts").fetchall()
        )
        assert state.db.execute("SELECT COUNT(*) FROM requests").fetchone()[0] == 1
        event = state.get_event(second)
        assert event is not None and event.conversation_id == route.conversation_id
        assert event.route_id == route.route_id and event.origin_instance == route.instance_id
    finally:
        state.aclose()


def test_legacy_and_new_default_admission_share_receipt_commands_and_original_event_id(
    tmp_path: Path,
) -> None:
    state = scoped(tmp_path / "state.db")
    try:
        ident = state.admit_routed_event(state.default_route, "8", "synthetic", T0)
        assert ident is not None
        event = state.get_event(ident)
        assert event is not None and event.external_id == "telegram:8"
        assert state.claim(8, "prompt", "synthetic") == "duplicate"
        assert state.claim(8, "watch", "") == "conflict"
        assert not state.admit_event(8, "prompt", "synthetic", T0)
        assert state.claim(9, "watch", "") == "new"
        state.started(9)
        state.finish(9, "succeeded", "synthetic response")
        assert state.db.execute(
            "SELECT status FROM ingress_receipts WHERE external_id='9'"
        ).fetchone() == ("succeeded",)
    finally:
        state.aclose()


def test_migration_tombstones_with_cleared_bodies_never_trigger_new_execution(
    tmp_path: Path,
) -> None:
    path = tmp_path / "old.db"
    make_v1(path)
    state = opened(path)
    try:
        # old terminal event id=3 uses telegram:23, payload already {} and no request row
        assert state.claim(23, "prompt", "not reconstructable") == "duplicate"
        assert not state.admit_event(23, "prompt", "not reconstructable", T0)
        assert state.db.execute(
            "SELECT digest,digest_version FROM ingress_receipts WHERE external_id='23'"
        ).fetchone() == (None, 0)
        assert state.db.execute("SELECT COUNT(*) FROM events").fetchone()[0] == 5
    finally:
        state.aclose()


def test_all_default_and_foreign_delivery_groups_are_isolated_including_uncertain(
    tmp_path: Path,
) -> None:
    state = scoped(tmp_path / "state.db")
    try:
        route = web(state)
        state.queue("same-key", "Telegram synthetic")
        state.queue_routed(route, "same-key", "Web synthetic")
        tg = state.take(0)
        assert (
            tg is not None
            and tg.text == "Telegram synthetic"
            and tg.channel_instance == DEFAULT_INSTANCE
        )
        state.failed(tg, uncertain=True)
        foreign = state.take_routed("web:local", 0)
        assert (
            foreign is not None
            and foreign.text == "Web synthetic"
            and foreign.route_id == route.route_id
        )
        state.sent(foreign)
        state.recover()
        assert state.take(100) is None and state.take_routed("web:local", 100) is None
        assert state.db.execute(
            "SELECT status FROM outbox WHERE channel_instance='web:local'"
        ).fetchone() == ("sent",)
        assert state.db.execute(
            "SELECT status FROM outbox WHERE channel_instance=?", (DEFAULT_INSTANCE,)
        ).fetchone() == ("uncertain",)
    finally:
        state.aclose()


def test_legacy_sender_worker_waiting_cannot_consume_even_another_default_instance_conversation(
    tmp_path: Path,
) -> None:
    path = tmp_path / "state.db"
    state = scoped(path)
    other = state.conversation(DEFAULT_INSTANCE, "another-private-peer", "another-private-target")
    state.admit_routed_event(other, "other:1", "synthetic private input", T0)
    state.queue_routed(other, "private-key", "synthetic private reply")
    timer_id = state.insert_timer(
        created_at=T0,
        due_at=T1,
        note="synthetic private task",
        idempotency_key="other:timer",
        route=other,
    )
    assert timer_id is not None
    foreign_mid = state.db.execute("SELECT id FROM outbox").fetchone()[0]
    state.aclose()
    legacy = ChannelStore(path, binding=BINDING)
    try:
        assert legacy.claim_next_event() is None and legacy.take(100) is None
        assert legacy.due_timers(T1) == [] and list_waiting(legacy) == []
        assert "未取消" in cancel_waiting(legacy, f"t{timer_id}")
        assert "未取消" in cancel_waiting(legacy, f"m{foreign_mid}")
        with pytest.raises(BindingMismatch):
            legacy.take_routed(DEFAULT_INSTANCE, 100)
        with pytest.raises(BindingMismatch):
            legacy.route(other.route_id)
    finally:
        legacy.aclose()


def test_run_batch_rejects_mixed_conversations_and_keeps_original_return_route(
    tmp_path: Path,
) -> None:
    state = scoped(tmp_path / "state.db")
    try:
        one = state.conversation(DEFAULT_INSTANCE, "peer-one", "target-one")
        two = state.conversation(DEFAULT_INSTANCE, "peer-two", "target-two")
        first = state.insert_event(
            "telegram", "one", "main", "prompt", {"text": "synthetic one"}, T0, route=one
        )
        second = state.insert_event(
            "telegram", "two", "main", "prompt", {"text": "synthetic two"}, T0, route=two
        )
        assert first is not None and second is not None
        assert state.claim_routed_event() is not None and state.claim_routed_event() is not None
        with pytest.raises(ValueError, match="Mixed run routes"):
            state.start_run("telegram", "main", [first, second], T0)
        state.set_native_route(one, "main", "native-one")
        run = state.start_run("telegram", "main", [first], T0)
        state.bind_run_session(run, "native-one")
        # Later pointer changes cannot retarget the stored run or its saved native ID.
        state.set_native_route(one, "main", "native-two")
        with pytest.raises(ValueError, match="Native run binding"):
            state.bind_run_session(run, "native-two")
        state.finish_run(run, "done", T1, "synthetic result", False)
        assert state.db.execute(
            "SELECT route_id,native_session_id FROM runs WHERE id=?", (run,)
        ).fetchone() == (one.route_id, "native-one")
        assert state.db.execute("SELECT route_id FROM outbox").fetchone() == (one.route_id,)
        assert state.take(0) is None
    finally:
        state.aclose()


def test_web_source_run_uses_saved_route_without_falling_back_to_telegram(tmp_path: Path) -> None:
    state = scoped(tmp_path / "state.db")
    try:
        route = web(state)
        ident = state.admit_routed_event(route, "1", "synthetic", T0)
        assert ident is not None and state.claim_routed_event() is not None
        run = state.start_run("web", "main", [ident], T0)
        state.finish_run(run, "done", T1, "synthetic outcome", False)
        assert state.take(0) is None
        delivery = state.take_routed(route.instance_id, 0)
        assert delivery is not None and delivery.route_id == route.route_id
    finally:
        state.aclose()


def test_legacy_run_recovery_does_not_obsolete_foreign_progress_with_same_group_key(
    tmp_path: Path,
) -> None:
    state = scoped(tmp_path / "state.db")
    try:
        route = web(state)
        ident = state.insert_event(
            "telegram", "legacy-run", "main", "prompt", {"text": "synthetic"}, T0
        )
        assert ident is not None and state.claim_next_event() is not None
        run = state.start_run("telegram", "main", [ident], T0)
        key = f"run:{run}:progress:0"
        state.queue(key, "synthetic tg progress")
        state.queue_routed(route, key, "synthetic web progress")
        state.recover_events(T1)
        assert state.db.execute(
            "SELECT status FROM outbox WHERE channel_instance='web:local'"
        ).fetchone() == ("pending",)
        assert state.db.execute(
            "SELECT status FROM outbox WHERE channel_instance=? AND group_key=?",
            (DEFAULT_INSTANCE, key),
        ).fetchone() == ("obsolete",)
    finally:
        state.aclose()


def test_missing_encoder_or_retarget_attempt_never_falls_back(tmp_path: Path) -> None:
    path = tmp_path / "state.db"
    state = scoped(path)
    route = web(state)
    state.aclose()
    restored = scoped(path)
    try:
        with pytest.raises(ValueError, match="No delivery encoder"):
            restored.queue_routed(route, "no-codec", "synthetic")
        assert restored.db.execute("SELECT COUNT(*) FROM outbox").fetchone()[0] == 0
        with pytest.raises(BindingMismatch):
            restored.conversation(route.instance_id, "synthetic-peer", "new-target")
        with pytest.raises(BindingMismatch):
            restored.register_instance(
                route.instance_id, "web", "changed identity", encode_delivery=encode
            )
    finally:
        restored.aclose()


def test_native_routes_and_cursors_are_versioned_and_isolated(tmp_path: Path) -> None:
    state = scoped(tmp_path / "state.db")
    try:
        route = web(state)
        assert state.native_route(route, "main") is None
        state.remember_session("legacy-native")
        state.set_native_route(route, "main", "web-native")
        assert (
            state.current_session == "legacy-native"
            and state.native_route(route, "main") == "web-native"
        )
        assert state.native_route(route, "isolated") is None
        with pytest.raises(BindingMismatch):
            state.set_native_route(route, "isolated", "legacy-native")
        value, version = state.cursor(route.instance_id)
        assert value == ""
        assert state.advance_cursor(route.instance_id, "opaque:42", expected_version=version)
        assert not state.advance_cursor(route.instance_id, "stale", expected_version=version)
        state.advance(9)
        state.advance(3)
        assert state.offset == 10 and state.cursor(route.instance_id)[0] == "opaque:42"
        with pytest.raises(BindingMismatch):
            state.check_route(replace(route, scope_version=route.scope_version + 1))
    finally:
        state.aclose()


def test_context_foreign_keys_block_mismatched_instance_conversation_and_route(
    tmp_path: Path,
) -> None:
    state = scoped(tmp_path / "state.db")
    try:
        route = web(state)
        with pytest.raises(sqlite3.IntegrityError):
            state.db.execute(
                "INSERT INTO outbox(group_key,part,text,channel_instance,route_id) "
                "VALUES('x',0,'synthetic',?,?)",
                (DEFAULT_INSTANCE, route.route_id),
            )
        with pytest.raises(sqlite3.IntegrityError):
            state.db.execute(
                "INSERT INTO events(received_at,source,external_id,kind,payload,origin_instance,"
                "conversation_id,route_id) VALUES(?,'web','x','prompt','{}',?,?,?)",
                (T0, route.instance_id, DEFAULT_CONVERSATION, route.route_id),
            )
        assert state.db.execute("PRAGMA foreign_key_check").fetchall() == []
        with pytest.raises(ValueError):
            state.insert_event("telegram", "forged-source", "main", "prompt", {}, T0, route=route)
    finally:
        state.aclose()


def test_foreign_timer_is_stored_with_origin_but_legacy_producer_cannot_misroute_it(
    tmp_path: Path,
) -> None:
    state = scoped(tmp_path / "state.db")
    try:
        route = web(state)
        ident = state.insert_timer(
            created_at=T0, due_at=T1, note="synthetic", idempotency_key="foreign:timer", route=route
        )
        assert ident is not None
        timer = state.get_timer(ident)
        assert timer is not None and timer.route_id == route.route_id
        with pytest.raises(ValueError, match="routed producer"):
            fire_timer(state, timer, datetime.fromisoformat(T1))
        unchanged = state.get_timer(ident)
        assert unchanged is not None and unchanged.status == "pending"
    finally:
        state.aclose()


def test_route_and_delivery_from_another_database_cannot_match_default_ids(tmp_path: Path) -> None:
    first, second = scoped(tmp_path / "a.db"), scoped(tmp_path / "b.db")
    try:
        assert first.default_route.scope_id != second.default_route.scope_id
        with pytest.raises(BindingMismatch):
            second.check_route(first.default_route)
        first.queue("same", "synthetic first")
        second.queue("same", "synthetic second")
        delivery = first.take(0)
        assert delivery is not None
        with pytest.raises(BindingMismatch):
            second.sent(delivery)
        assert second.db.execute("SELECT status FROM outbox").fetchone() == ("pending",)
    finally:
        first.aclose()
        second.aclose()


def test_new_route_admission_is_atomic_on_insert_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state = scoped(tmp_path / "state.db")
    try:
        route = web(state)
        monkeypatch.setattr(state, "insert_event", lambda *args, **kwargs: None)
        with pytest.raises(ValueError, match="Routed admission conflict"):
            state.admit_routed_event(route, "1", "synthetic", T0)
        assert state.db.execute("SELECT COUNT(*) FROM ingress_receipts").fetchone()[0] == 0
        assert not state.db.in_transaction
    finally:
        state.aclose()
