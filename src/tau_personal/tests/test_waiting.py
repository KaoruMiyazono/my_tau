import sqlite3

import pytest

from tau_personal.runtime.diagnostics import SafeFailure
from tau_personal.runtime.timers import TimerLoop
from tau_personal.runtime.waiting import (
    MAX_WAITING,
    cancel_waiting,
    format_waiting_text,
    list_waiting,
)
from tau_personal.tests.test_channel import store
from tau_personal.tests.test_timers import add_timer, instant


def test_waiting_metadata_has_stable_group_id_no_message_body_and_safe_timer_preview(tmp_path):
    state = store(tmp_path)
    try:
        timer = add_timer(state, repeat="daily", zone="Europe/Madrid", local_time="09:00")
        state.db.execute(
            "UPDATE timers SET note=? WHERE id=?", ("api_key=SYNTHETIC_SECRET", timer.id)
        )
        state.queue("private-synthetic-group", "RAW_HEALTH_DIRECT_ONLY " * 500)
        anchor = state.db.execute("SELECT MIN(id) FROM outbox").fetchone()[0]

        def metadata_only(action, table, column, *args):
            return (
                sqlite3.SQLITE_DENY
                if action == sqlite3.SQLITE_READ and table == "outbox" and column == "text"
                else sqlite3.SQLITE_OK
            )

        state.db.set_authorizer(metadata_only)
        items = list_waiting(state)
        text = format_waiting_text(items, "+08:00")
        assert {i.id for i in items} == {f"t{timer.id}", f"m{anchor}"}
        assert (
            "SYNTHETIC_SECRET" not in text
            and "RAW_HEALTH" not in text
            and "private-synthetic-group" not in text
        )
        assert "2026-03-20T16:00:00+08:00" in text and "Europe/Madrid" in text
        assert all("what=" not in repr(i) for i in items)
        state.db.execute("UPDATE outbox SET status='sent' WHERE id=?", (anchor,))
        assert next(i for i in list_waiting(state) if i.id.startswith("m")).id == f"m{anchor}"
        assert "不可取消" in format_waiting_text(list_waiting(state), "UTC")
        assert state.current_session is None and state.patrol_session is None
    finally:
        state.aclose()


def test_timer_cancel_wakes_loop_and_prevents_future_fire(tmp_path):
    state = store(tmp_path)
    try:
        timer = add_timer(state, repeat="interval", interval_minutes=15)
        loop = TimerLoop(state, on_event_queued=lambda: None, now_fn=lambda: instant(timer.due_at))
        result = cancel_waiting(state, f"t{timer.id}", wake=loop.wake)
        assert "后续不再重复" in result and loop.wake_event.is_set()
        assert loop.step() == 0 and list_waiting(state) == []
        assert "未取消" in cancel_waiting(state, f"t{timer.id}")
        assert state.db.execute("SELECT COUNT(*) FROM events").fetchone()[0] == 0
    finally:
        state.aclose()


@pytest.mark.parametrize(
    "ident",
    [
        "t0",
        "t01",
        "m-1",
        "t1;DROP TABLE timers",
        "../../synthetic",
        "r0",
        "T1",
        "m9223372036854775808",
        "t" + "1" * 40,
    ],
)
def test_bad_ids_are_not_interpolated_or_echoed(tmp_path, ident):
    state = store(tmp_path)
    try:
        assert "无效" in cancel_waiting(state, ident)
        assert state.db.execute("SELECT COUNT(*) FROM timers").fetchone()[0] == 0
    finally:
        state.aclose()


def test_waiting_optimistic_cancellation_rejects_already_fired_and_reserved_namespace(tmp_path):
    first = store(tmp_path)
    second = store(tmp_path)
    try:
        timer = add_timer(first)
        assert list_waiting(first)[0].id == f"t{timer.id}"
        second.mark_timer_fired(timer.id)
        assert "未取消" in cancel_waiting(first, f"t{timer.id}")
        assert "尚不支持" in cancel_waiting(first, "r1")
        assert first.get_timer(timer.id).status == "fired"
        assert format_waiting_text(list_waiting(first), "UTC").startswith("当前没有")
    finally:
        first.aclose()
        second.aclose()


def test_failed_group_is_visible_but_not_automatically_retried_and_cancel_is_whole_group(tmp_path):
    state = store(tmp_path)
    try:
        state.queue("synthetic-failed", "x" * 8000)
        delivery = state.take(0)
        state.failed(delivery, uncertain=False)
        items = list_waiting(state)
        assert len(items) == 1 and items[0].status == "failed"
        assert "不自动重试" in format_waiting_text(items, "UTC")
        assert "整组未发送" in cancel_waiting(state, items[0].id)
        assert list_waiting(state) == [] and state.take(1e9) is None
    finally:
        state.aclose()


@pytest.mark.parametrize("status", ["sent", "sending", "uncertain", "obsolete"])
def test_mixed_group_waiting_never_promises_retraction(tmp_path, status):
    state = store(tmp_path)
    try:
        state.queue("synthetic-mixed", "x" * 8000)
        anchor = state.db.execute("SELECT MIN(id) FROM outbox").fetchone()[0]
        state.db.execute("UPDATE outbox SET status=? WHERE id=?", (status, anchor))
        items = list_waiting(state)
        assert len(items) == 1 and items[0].status == status
        assert "未取消" in cancel_waiting(state, items[0].id)
    finally:
        state.aclose()


def test_retry_time_is_localized_without_inventing_message_creation_time(tmp_path):
    state = store(tmp_path)
    try:
        state.queue("synthetic-retry", "SYNTHETIC_BODY")
        delivery = state.take(0)
        state.retry(delivery, instant("2026-03-20T08:00:00+00:00").timestamp())
        text = format_waiting_text(list_waiting(state), "-04:00")
        assert "2026-03-20T04:00:00-04:00" in text and "SYNTHETIC_BODY" not in text
    finally:
        state.aclose()


def test_waiting_read_and_cancel_faults_use_fixed_diagnostics(tmp_path, monkeypatch):
    state = store(tmp_path)

    def broken(*args):
        raise sqlite3.OperationalError("SYNTHETIC_SECRET")

    monkeypatch.setattr(state, "cancel_waiting_item", broken)
    with pytest.raises(SafeFailure) as caught:
        cancel_waiting(state, "m1")
    assert "SYNTHETIC_SECRET" not in str(caught.value)
    state.aclose()
    with pytest.raises(SafeFailure):
        list_waiting(state)


def test_view_is_bounded_and_reports_truncation_not_complete_totals(tmp_path):
    state = store(tmp_path)
    try:
        for _ in range(MAX_WAITING + 3):
            add_timer(state)
        items = list_waiting(state)
        assert len(items) == MAX_WAITING + 1
        text = format_waiting_text(items, "UTC")
        assert "仍有待办未显示" in text
        assert sum(line.startswith("t") for line in text.splitlines()) == MAX_WAITING
    finally:
        state.aclose()
