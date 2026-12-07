import json
import sqlite3

import pytest

from tau_personal.tests.test_alwayson_store import T0, T1, T2, event, timer
from tau_personal.tests.test_channel import store


def test_recovery_returns_only_unstarted_timer_claims_never_execution_started_turns(tmp_path):
    state = store(tmp_path)
    timer_id = timer(state)
    unstarted = event(
        state, timer_id, source="timer", kind="timer", payload={"note": "synthetic unstarted"}
    )
    state.claim_next_event()
    running_timer = event(
        state, 2, source="timer", kind="timer", payload={"note": "SYNTHETIC_STARTED"}
    )
    state.claim_next_event()
    timer_run = state.start_run("timer", "main", [running_timer], T1)
    telegram = event(state, 3, text="SYNTHETIC_STARTED_TELEGRAM")
    state.claim_next_event()
    tg_run = state.start_run("telegram", "main", [telegram], T1)
    unstarted_tg = event(state, 4, text="SYNTHETIC_UNSTARTED_TELEGRAM")
    state.claim_next_event()
    state.queue(f"run:{timer_run}:progress:0", "obsolete progress")
    state.aclose()
    reopened = store(tmp_path)
    try:
        assert reopened.recover_events(T2) == 4
        assert reopened.get_event(unstarted).status == "pending"
        assert reopened.get_event(unstarted).payload == {"note": "synthetic unstarted"}
        for eid in [running_timer, telegram, unstarted_tg]:
            assert (
                reopened.get_event(eid).status == "failed" and reopened.get_event(eid).payload == {}
            )
        statuses = dict(reopened.db.execute("SELECT id,status FROM runs"))
        assert statuses == {timer_run: "failed", tg_run: "failed"}
        groups = [
            row[0]
            for row in reopened.db.execute("SELECT group_key FROM outbox WHERE status='pending'")
        ]
        assert groups == [f"event:{telegram}:restart", f"event:{unstarted_tg}:restart"]
        assert reopened.recover_events(T2) == 0
        assert (
            reopened.db.execute("SELECT COUNT(*) FROM outbox WHERE status='pending'").fetchone()[0]
            == 2
        )
        with pytest.raises(ValueError):
            reopened.finish_run(timer_run, "done", T2, "must not publish", False)
    finally:
        reopened.aclose()


def test_cancelled_timer_does_not_resurrect_pending_or_claimed_unstarted_occurrences(tmp_path):
    state = store(tmp_path)
    try:
        tid = timer(state, repeat="interval", interval_minutes=15)
        a = event(state, tid, source="timer", kind="timer")
        state.claim_next_event()
        b = state.insert_event(
            "timer", f"timer:{tid}:12345", "main", "timer", {"note": "synthetic pending"}, T1
        )
        assert state.cancel_waiting_item("t", tid)
        assert state.get_event(b).status == "cancelled" and state.get_event(b).payload == {}
        assert state.get_event(a).status == "claimed"
        assert state.recover_events(T2) == 1 and state.get_event(a).status == "cancelled"
        assert state.claim_next_event() is None
    finally:
        state.aclose()


def test_event_insert_then_timer_update_crash_boundary_is_idempotent(tmp_path):
    state = store(tmp_path)
    tid = timer(state)
    eid = state.insert_event(
        "timer", f"timer:{tid}", "main", "timer", {"timer_id": tid, "note": "synthetic"}, T1
    )
    state.aclose()
    state = store(tmp_path)
    try:
        assert (
            state.insert_event(
                "timer", f"timer:{tid}", "main", "timer", {"timer_id": tid, "note": "synthetic"}, T1
            )
            is None
        )
        assert state.mark_timer_fired(tid)
        assert state.db.execute("SELECT COUNT(*) FROM events").fetchone()[0] == 1
        assert state.get_event(eid).status == "pending" and state.get_timer(tid).status == "fired"
    finally:
        state.aclose()


def test_finish_run_delivery_failure_rolls_back_run_events_and_progress(tmp_path, monkeypatch):
    state = store(tmp_path)
    try:
        eid = event(state)
        state.claim_next_event()
        run = state.start_run("telegram", "main", [eid], T1)

        def broken(key, text):
            raise RuntimeError("synthetic injection")

        monkeypatch.setattr(state, "_delivery_statements", broken)
        with pytest.raises(RuntimeError):
            state.finish_run(run, "failed", T2, "synthetic failure", False)
        assert state.db.execute("SELECT status FROM runs").fetchone()[0] == "running"
        assert state.get_event(eid).status == "claimed" and state.get_event(eid).payload
    finally:
        state.aclose()


@pytest.mark.parametrize(
    "kind,source", [("timer", "telegram"), ("prompt", "timer"), ("watch", "telegram")]
)
def test_event_source_and_kind_are_validated_before_insert(tmp_path, kind, source):
    state = store(tmp_path)
    try:
        with pytest.raises(ValueError):
            state.insert_event(source, "synthetic", "main", kind, {}, T0)
        assert state.db.execute("SELECT COUNT(*) FROM events").fetchone()[0] == 0
    finally:
        state.aclose()


def test_run_source_mode_and_batch_ownership_cannot_be_mixed(tmp_path):
    state = store(tmp_path)
    try:
        a = event(state, 1)
        b = event(state, 2, kind="new")
        state.claim_next_event()
        state.claim_next_event()
        for source, mode, ids in [
            ("timer", "main", [a]),
            ("telegram", "isolated", [a]),
            ("telegram", "main", [a, b]),
            ("telegram", "main", [b, a]),
        ]:
            with pytest.raises(ValueError):
                state.start_run(source, mode, ids, T1)
        assert state.db.execute("SELECT COUNT(*) FROM runs").fetchone()[0] == 0
    finally:
        state.aclose()


def test_new_tables_initialization_failure_closes_connection_and_rolls_back_partial_schema(
    tmp_path, monkeypatch
):
    from tau_personal.channels.telegram.store import ChannelStore

    path = tmp_path / "schema-fault.sqlite3"

    def broken(self):
        self.db.execute("BEGIN IMMEDIATE")
        self.db.execute("CREATE TABLE synthetic_partial(id INTEGER)")
        raise RuntimeError("synthetic initialization failure")

    monkeypatch.setattr(ChannelStore, "_initialize_alwayson", broken)
    with pytest.raises(RuntimeError):
        ChannelStore(path, binding=(123, 7, 7, "synthetic-workspace"))
    with sqlite3.connect(path) as db:
        assert (
            db.execute("SELECT name FROM sqlite_master WHERE name='synthetic_partial'").fetchone()
            is None
        )


def test_completed_run_with_unknown_delivery_never_executes_or_publishes_again(tmp_path):
    state = store(tmp_path)
    eid = event(state)
    state.claim_next_event()
    run = state.start_run("telegram", "main", [eid], T1)
    state.finish_run(run, "done", T2, "synthetic completed answer", False)
    state.take(0)
    state.aclose()
    reopened = store(tmp_path)
    try:
        reopened.recover()
        assert reopened.recover_events(T2) == 0
        assert reopened.claim_next_event() is None and reopened.take(0) is None
        assert reopened.db.execute("SELECT status FROM outbox").fetchone()[0] == "uncertain"
        assert reopened.get_event(eid).status == "done"
        with pytest.raises(ValueError):
            reopened.finish_run(run, "done", T2, "duplicate", False)
        assert reopened.db.execute("SELECT COUNT(*) FROM outbox").fetchone()[0] == 1
    finally:
        reopened.aclose()


def test_failed_run_commits_terminal_payload_clear_and_failed_delivery(tmp_path):
    state = store(tmp_path)
    try:
        eid = event(state)
        state.claim_next_event()
        run = state.start_run("telegram", "main", [eid], T1)
        state.finish_run(run, "failed", T2, "synthetic safe failure", False)
        assert state.get_event(eid).status == "failed" and state.get_event(eid).payload == {}
        assert state.db.execute("SELECT group_key FROM outbox").fetchone()[0] == f"run:{run}:failed"
    finally:
        state.aclose()


def test_two_connections_do_not_override_a_timer_already_fired_or_message_sending(tmp_path):
    first = store(tmp_path)
    second = store(tmp_path)
    try:
        tid = timer(first)
        first.queue("synthetic-cas", "synthetic message")
        assert first.get_timer(tid).status == "pending"
        assert second.mark_timer_fired(tid)
        assert not first.cancel_waiting_item("t", tid)
        delivery = second.take(0)
        assert not first.cancel_waiting_item("m", delivery.id)
        assert first.get_timer(tid).status == "fired"
    finally:
        first.aclose()
        second.aclose()


@pytest.mark.parametrize("ids", [[True], [1.0], [2**63], [0], [1, 1]])
def test_bad_platform_ids_fail_before_sql_without_mutating_state(tmp_path, ids):
    state = store(tmp_path)
    try:
        with pytest.raises(ValueError):
            state.start_run("telegram", "main", ids, T1)
        assert state.db.execute("SELECT COUNT(*) FROM runs").fetchone()[0] == 0
    finally:
        state.aclose()


def test_recovery_clock_rollback_never_gives_negative_run_duration(tmp_path):
    state = store(tmp_path)
    try:
        eid = event(state, source="timer", kind="timer")
        state.claim_next_event()
        run = state.start_run("timer", "main", [eid], T1)
        state.recover_events(T0)
        ended = state.db.execute("SELECT ended_at FROM runs WHERE id=?", (run,)).fetchone()[0]
        assert ended == T1
        assert json.loads(state.db.execute("SELECT event_ids FROM runs").fetchone()[0]) == [eid]
    finally:
        state.aclose()
