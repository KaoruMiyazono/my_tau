import json
import sqlite3

import pytest

from tau_personal.channels.telegram.alwayson_store import utc_stamp
from tau_personal.channels.telegram.store import ChannelStore
from tau_personal.tests.test_channel import store

T0 = "2026-03-27T07:00:00.000000+00:00"
T1 = "2026-03-27T08:00:00.000000+00:00"
T2 = "2026-03-27T09:00:00.000000+00:00"


def event(
    state,
    number=1,
    *,
    source="telegram",
    mode="main",
    kind="prompt",
    text="synthetic prompt",
    payload=None,
):
    value = state.insert_event(
        source,
        f"{source}:{number}",
        mode,
        kind,
        payload if payload is not None else {"text": text},
        T0,
    )
    assert value is not None
    return value


def timer(state, number=1, **kwargs):
    value = state.insert_timer(
        created_at=T0,
        due_at=T1,
        note="synthetic task",
        idempotency_key=f"synthetic:{number}",
        **kwargs,
    )
    assert value is not None
    return value


def test_old_four_table_database_migrates_without_changing_existing_records(tmp_path):
    path = tmp_path / "legacy.sqlite3"
    db = sqlite3.connect(path)
    db.executescript("""
    CREATE TABLE meta(key TEXT PRIMARY KEY,value TEXT NOT NULL);
    CREATE TABLE requests(id INTEGER PRIMARY KEY,digest TEXT NOT NULL,
    kind TEXT NOT NULL,status TEXT NOT NULL);
    CREATE TABLE session_numbers(number INTEGER PRIMARY KEY AUTOINCREMENT,
    native_id TEXT NOT NULL UNIQUE);
    CREATE TABLE outbox(id INTEGER PRIMARY KEY,group_key TEXT NOT NULL,part INTEGER NOT NULL,
    text TEXT NOT NULL,status TEXT NOT NULL DEFAULT 'pending',attempts INTEGER NOT NULL DEFAULT 0,
    not_before REAL NOT NULL DEFAULT 0,UNIQUE(group_key,part));
    INSERT INTO requests VALUES(8,'synthetic-digest','watch','succeeded');
    INSERT INTO session_numbers VALUES(7,'synthetic-main');
    INSERT INTO outbox VALUES(4,'old-final',0,'synthetic old answer','pending',2,7);
    """)
    binding = (123, 7, 7, "synthetic-workspace")
    db.execute(
        "INSERT INTO meta VALUES(?,?)",
        ("binding", json.dumps([1, *binding], separators=(",", ":"))),
    )
    db.execute("INSERT INTO meta VALUES('current_session','synthetic-main')")
    db.commit()
    db.close()
    state = ChannelStore(path, binding=binding)
    try:
        names = {
            row[0] for row in state.db.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        assert {
            "events",
            "timers",
            "runs",
            "meta",
            "requests",
            "session_numbers",
            "outbox",
        } <= names
        assert (
            state.current_session == "synthetic-main"
            and state.native_session(7) == "synthetic-main"
        )
        assert state.db.execute("SELECT digest,status FROM requests WHERE id=8").fetchone() == (
            "synthetic-digest",
            "succeeded",
        )
        assert state.take(6) is None
        delivery = state.take(7)
        assert delivery.text == "synthetic old answer" and delivery.attempts == 3
        assert state.db.execute("PRAGMA synchronous").fetchone()[0] == 2
        assert state.patrol_session is None
    finally:
        state.aclose()


@pytest.mark.parametrize(
    "value",
    [
        "2026-03-27T07:00:00Z",
        "2026-03-27T07:00:00+00:00",
        "2026-03-27T07:00:00.000000+08:00",
        "2026-02-30T07:00:00.000000+00:00",
        "2026-03-27T07:00:00.000000",
        "SYNTHETIC_SECRET",
    ],
)
def test_timestamps_require_real_canonical_utc_without_echo(value):
    with pytest.raises(ValueError) as caught:
        utc_stamp(value)
    assert value not in str(caught.value)
    assert utc_stamp(T0) == T0


def test_event_unique_claim_and_redacted_repr(tmp_path):
    state = store(tmp_path)
    try:
        first = event(state, text="SYNTHETIC_SECRET")
        assert (
            state.insert_event("telegram", "telegram:1", "main", "prompt", {"text": "other"}, T1)
            is None
        )
        value = state.claim_next_event()
        assert value.id == first and value.status == "claimed" and value.batchable
        assert "SYNTHETIC" not in repr(value) and value.payload["text"] == "SYNTHETIC_SECRET"
        assert state.claim_next_event() is None
        assert state.db.execute("SELECT COUNT(*) FROM events").fetchone()[0] == 1
    finally:
        state.aclose()


@pytest.mark.parametrize(
    "barrier",
    [
        {"kind": "new"},
        {"kind": "compact"},
        {"kind": "resume"},
        {"source": "timer", "kind": "timer"},
        {"mode": "isolated"},
        {"text": "/skill:development-workflow synthetic"},
        {"payload": {"text": "synthetic", "batchable": False}},
    ],
)
def test_batch_claims_only_contiguous_plain_prefix_without_crossing_barriers(tmp_path, barrier):
    state = store(tmp_path)
    try:
        first = event(state, 1)
        extra = event(state, 2)
        blocked = event(state, 3, **barrier)
        last = event(state, 4)
        assert state.claim_next_event().id == first
        assert [row.id for row in state.claim_batchable_prompts("main")] == [extra]
        assert state.get_event(blocked).status == state.get_event(last).status == "pending"
        state.mark_events([first, extra], "pending")
        assert state.get_event(first).payload == {"text": "synthetic prompt"}
        assert state.claim_next_event().id == first
    finally:
        state.aclose()


def test_active_run_cannot_be_unclaimed_or_started_twice_and_completion_is_atomic(tmp_path):
    state = store(tmp_path)
    try:
        a = event(state, 1, text="SYNTHETIC_PRIVATE_A")
        b = event(state, 2, text="SYNTHETIC_PRIVATE_B")
        state.claim_next_event()
        state.claim_batchable_prompts("main")
        run = state.start_run("telegram", "main", [a, b], T1)
        for action in [
            lambda: state.mark_events([a], "pending"),
            lambda: state.start_run("telegram", "main", [a], T1),
            lambda: state.finish_run(run, "done", T0, "bad end", False),
            lambda: state.finish_run(run, "done", T2, None, True),
        ]:
            with pytest.raises(ValueError):
                action()
        state.queue(f"run:{run}:progress:0", "synthetic progress")
        state.db.executescript(
            "CREATE TRIGGER fail_run_final BEFORE INSERT ON outbox "
            "WHEN NEW.group_key LIKE 'run:%:final' "
            "BEGIN SELECT RAISE(ABORT,'synthetic injection'); END;"
        )
        with pytest.raises(sqlite3.IntegrityError):
            state.finish_run(run, "done", T2, "synthetic answer", False)
        assert (
            state.db.execute("SELECT status FROM runs WHERE id=?", (run,)).fetchone()[0]
            == "running"
        )
        assert state.get_event(a).payload["text"] == "SYNTHETIC_PRIVATE_A"
        assert state.get_event(b).status == "claimed"
        assert state.db.execute("SELECT status FROM outbox").fetchone()[0] == "pending"
        state.db.execute("DROP TRIGGER fail_run_final")
        state.finish_run(run, "done", T2, "synthetic answer", False)
        assert state.get_event(a).status == state.get_event(b).status == "done"
        assert state.get_event(a).payload == state.get_event(b).payload == {}
        assert list(state.db.execute("SELECT group_key,status FROM outbox ORDER BY id")) == [
            (f"run:{run}:progress:0", "obsolete"),
            (f"run:{run}:final", "pending"),
        ]
        with pytest.raises(ValueError):
            state.finish_run(run, "done", T2, "duplicate", False)
        assert (
            state.db.execute(
                "SELECT COUNT(*) FROM outbox WHERE group_key LIKE '%:final'"
            ).fetchone()[0]
            == 1
        )
    finally:
        state.aclose()


@pytest.mark.parametrize(
    "silent,reply,count",
    [(True, "SILENT", 0), (True, "discard", 0), (False, None, 0), (False, "synthetic alert", 1)],
)
def test_timer_run_finish_has_no_ack_and_flag_controls_atomic_delivery(
    tmp_path, silent, reply, count
):
    state = store(tmp_path)
    try:
        ident = event(
            state,
            source="timer",
            kind="timer",
            mode="isolated",
            payload={"note": "SYNTHETIC_PRIVATE"},
        )
        state.claim_next_event()
        run = state.start_run("timer", "isolated", [ident], T1)
        state.finish_run(run, "done", T2, reply, silent)
        assert state.get_event(ident).status == "done" and state.get_event(ident).payload == {}
        assert state.db.execute("SELECT COUNT(*) FROM outbox").fetchone()[0] == count
        assert state.current_session is None and state.patrol_session is None
    finally:
        state.aclose()


def test_mark_events_rolls_back_whole_invalid_transition_and_scrubs_terminal_payload(tmp_path):
    state = store(tmp_path)
    try:
        a = event(state, 1)
        b = event(state, 2)
        state.claim_next_event()
        with pytest.raises(ValueError):
            state.mark_events([a, b], "pending")
        assert state.get_event(a).status == "claimed"
        state.mark_events([a, b], "cancelled")
        assert state.get_event(a).payload == state.get_event(b).payload == {}
    finally:
        state.aclose()


@pytest.mark.parametrize(
    "options",
    [
        {"repeat": "annual"},
        {"repeat": "daily", "zone": "Europe/Madrid", "local_time": "25:00"},
        {"repeat": "daily", "zone": "No/Such_Zone", "local_time": "09:00"},
        {"repeat": "daily", "local_time": "09:00"},
        {"repeat": "interval", "interval_minutes": 4},
        {"repeat": "interval", "interval_minutes": 1441},
        {"repeat": "interval", "interval_minutes": True},
        {"interval_minutes": 15},
        {"local_time": "08:00"},
    ],
)
def test_invalid_timer_fields_do_not_insert_or_echo(tmp_path, options):
    state = store(tmp_path)
    try:
        with pytest.raises(ValueError):
            timer(state, **options)
        assert state.db.execute("SELECT COUNT(*) FROM timers").fetchone()[0] == 0
    finally:
        state.aclose()


def test_timer_idempotence_due_order_cas_cancel_and_patrol_pointer(tmp_path):
    state = store(tmp_path)
    try:
        first = timer(state)
        assert (
            state.insert_timer(
                created_at=T0, due_at=T1, note="different ignored", idempotency_key="synthetic:1"
            )
            is None
        )
        daily = timer(state, 2, repeat="daily", zone="Europe/Madrid", local_time="09:00")
        interval = timer(state, 3, repeat="interval", interval_minutes=15)
        assert state.get_timer(interval).session_mode == "isolated"
        assert state.next_timer_due() == T1 and state.due_timers(T0) == []
        assert [t.id for t in state.due_timers(T1)] == [first, daily, interval]
        assert "synthetic task" not in repr(state.get_timer(first))
        assert state.mark_timer_fired(first) and not state.mark_timer_fired(first)
        assert not state.mark_timer_fired(daily)
        assert state.advance_timer(daily, T2) and not state.advance_timer(daily, T1)
        assert state.cancel_waiting_item("t", interval) and not state.advance_timer(interval, T2)
        assert not state.cancel_waiting_item("t", first)
        state.remember_session("main-synthetic")
        state.remember_patrol_session("patrol-synthetic")
        assert (
            state.current_session == "main-synthetic" and state.patrol_session == "patrol-synthetic"
        )
        assert not state.cancel_waiting_item("r", 1)
    finally:
        state.aclose()


@pytest.mark.parametrize("blocked", ["sending", "sent", "uncertain"])
def test_waiting_message_cancel_never_claims_to_retract_external_or_unknown_delivery(
    tmp_path, blocked
):
    state = store(tmp_path)
    try:
        state.queue("synthetic-long", "x" * 8000)
        ids = [row[0] for row in state.db.execute("SELECT id FROM outbox ORDER BY id")]
        state.db.execute("UPDATE outbox SET status=? WHERE id=?", (blocked, ids[0]))
        assert not state.cancel_waiting_item("m", ids[1])
        assert (
            state.db.execute("SELECT status FROM outbox WHERE id=?", (ids[1],)).fetchone()[0]
            == "pending"
        )
    finally:
        state.aclose()


def test_waiting_message_cancels_whole_unsent_group_not_one_chunk(tmp_path):
    state = store(tmp_path)
    try:
        state.queue("synthetic-long", "x" * 8000)
        state.queue("other", "other")
        ids = [
            row[0]
            for row in state.db.execute(
                "SELECT id FROM outbox WHERE group_key='synthetic-long' ORDER BY part"
            )
        ]
        state.db.execute("UPDATE outbox SET status='failed' WHERE id=?", (ids[0],))
        assert state.cancel_waiting_item("m", ids[1])
        assert {
            row[0]
            for row in state.db.execute(
                "SELECT status FROM outbox WHERE group_key='synthetic-long'"
            )
        } == {"cancelled"}
        assert state.take(0).group == "other"
        assert not state.cancel_waiting_item("m", ids[1])
    finally:
        state.aclose()
