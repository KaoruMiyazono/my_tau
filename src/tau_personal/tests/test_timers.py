from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from tau_personal.alwayson.models import TimerRow
from tau_personal.channels.telegram.store import ChannelStore
from tau_personal.runtime.timers import (
    TimerLoop,
    fire_timer,
    iso_utc,
    latest_occurrence,
    local_occurrence,
    next_occurrence,
)
from tau_personal.runtime.timezones import parse_zone, zone_of
from tau_personal.tests.test_channel import store


def instant(value: str) -> datetime:
    return datetime.fromisoformat(value).astimezone(UTC)


def add_timer(
    state: ChannelStore,
    due: str = "2026-03-20T08:00:00+00:00",
    *,
    note: str = "synthetic reminder",
    **options: Any,
) -> TimerRow:
    timestamp = instant(due)
    count = state.db.execute("SELECT COUNT(*) FROM timers").fetchone()[0]
    ident = state.insert_timer(
        created_at=iso_utc(timestamp - timedelta(days=1)),
        due_at=iso_utc(timestamp),
        note=note,
        idempotency_key=f"synthetic:{count}",
        **options,
    )
    assert ident is not None
    timer = state.get_timer(ident)
    assert timer is not None
    return timer


@pytest.mark.parametrize("note", ["daily brief", "每日简报"])
def test_named_brief_timer_fires_without_reinterpreting_note(tmp_path: Path, note: str) -> None:
    state = ChannelStore(tmp_path / "channel.sqlite3", binding=(123, 7, 7, "synthetic-workspace"))
    try:
        timer = add_timer(state, note=note)
        assert fire_timer(state, timer, instant("2026-03-20T08:00:00+00:00"))
        saved = state.get_timer(timer.id)
        assert saved is not None and saved.status == "fired" and saved.note == note
        assert state.event_backlog() == 1 and state.next_timer_due() is None
        event = state.claim_next_event()
        assert event is not None and event.payload["note"] == note
    finally:
        state.aclose()


def test_timezone_priority_and_lazy_discovery(tmp_path):
    link = tmp_path / "localtime"
    target = tmp_path / "zoneinfo" / "Europe" / "Madrid"
    target.parent.mkdir(parents=True)
    target.touch()
    link.symlink_to(target)
    assert (
        str(zone_of("Asia/Shanghai", environ={"TZ": "Europe/Madrid"}, localtime=link))
        == "Asia/Shanghai"
    )
    assert str(zone_of(environ={"TZ": "+05:30"}, localtime=link)) == "UTC+05:30"
    assert str(zone_of(environ={"TZ": "invalid-zone"}, localtime=link)) == "Europe/Madrid"
    assert str(zone_of(environ={}, localtime=tmp_path / "absent")) == "UTC+08:00"
    loop = tmp_path / "loop"
    loop.symlink_to(loop)
    assert str(zone_of(environ={}, localtime=loop)) == "UTC+08:00"
    with pytest.raises(ValueError, match="Invalid zone"):
        zone_of("SYNTHETIC_SECRET", environ={"TZ": "UTC"}, localtime=link)


@pytest.mark.parametrize("value", ["", "+24:00", "-01:60", "/synthetic/private", "No/Such_Zone"])
def test_invalid_zone_never_echoes_input(value):
    with pytest.raises(ValueError) as caught:
        parse_zone(value)
    if value:
        assert value not in str(caught.value)


@pytest.mark.parametrize(
    "before,expected",
    [
        ("2026-03-28T08:00:00+00:00", "2026-03-29T07:00:00+00:00"),
        ("2026-10-24T07:00:00+00:00", "2026-10-25T08:00:00+00:00"),
    ],
)
def test_calendar_next_preserves_0900_across_both_dst_changes(tmp_path, before, expected):
    state = store(tmp_path)
    try:
        timer = add_timer(
            state, due=before, repeat="daily", zone="Europe/Madrid", local_time="09:00"
        )
        following = next_occurrence(timer, instant(before))
        assert following == instant(expected)
        assert following.astimezone(parse_zone(timer.zone)).strftime("%H:%M") == "09:00"
        loop = TimerLoop(state, on_event_queued=lambda: None, now_fn=lambda: instant(before))
        assert loop.step() == 1
        assert state.get_timer(timer.id).status == "pending"
        assert state.get_timer(timer.id).due_at == iso_utc(following)
    finally:
        state.aclose()


def test_weekdays_weekend_anchor_rolls_to_monday_without_dst_drift(tmp_path):
    state = store(tmp_path)
    try:
        timer = add_timer(
            state,
            due="2026-03-28T08:00:00+00:00",
            repeat="weekdays",
            zone="Europe/Madrid",
            local_time="09:00",
        )
        assert next_occurrence(timer, instant("2026-03-27T22:00:00+00:00")) == instant(
            "2026-03-30T07:00:00+00:00"
        )
        now = instant("2026-03-29T12:00:00+00:00")
        assert latest_occurrence(timer, now) is None
        assert not fire_timer(state, timer, now)
        assert state.get_timer(timer.id).due_at == iso_utc(instant("2026-03-30T07:00:00+00:00"))
    finally:
        state.aclose()


def test_calendar_gap_is_skipped_and_fold_fires_once_at_first_occurrence(tmp_path):
    zone = parse_zone("Europe/Madrid")
    assert local_occurrence(instant("2026-03-29T12:00:00+00:00").date(), "02:30", zone) is None
    state = store(tmp_path)
    try:
        gap = add_timer(
            state,
            due="2026-03-28T01:30:00+00:00",
            repeat="daily",
            zone="Europe/Madrid",
            local_time="02:30",
        )
        assert next_occurrence(gap, instant(gap.due_at)) == instant("2026-03-30T00:30:00+00:00")
        state.cancel_waiting_item("t", gap.id)
        fold = add_timer(
            state,
            due="2026-10-25T00:30:00+00:00",
            repeat="daily",
            zone="Europe/Madrid",
            local_time="02:30",
        )
        assert fire_timer(state, fold, instant("2026-10-25T00:30:00+00:00"))
        assert not fire_timer(state, fold, instant("2026-10-25T01:30:00+00:00"))
        assert (
            state.db.execute("SELECT external_id FROM events").fetchone()[0]
            == f"timer:{fold.id}:2026-10-25"
        )
    finally:
        state.aclose()


@pytest.mark.parametrize("hour,second,count", [(19, 0, 1), (19, 59, 1), (20, 0, 0), (21, 0, 0)])
def test_week_offline_calendar_only_latest_and_strict_12h_boundary(tmp_path, hour, second, count):
    state = store(tmp_path)
    try:
        timer = add_timer(state, repeat="daily", zone="Europe/Madrid", local_time="09:00")
        now = datetime(2026, 3, 27, hour, 59 if second else 0, second, tzinfo=UTC)
        loop = TimerLoop(state, on_event_queued=lambda: None, now_fn=lambda: now)
        assert loop.step() == count and loop.step() == 0
        rows = state.db.execute("SELECT external_id FROM events").fetchall()
        assert rows == ([(f"timer:{timer.id}:2026-03-27",)] if count else [])
        assert state.get_timer(timer.id).due_at == "2026-03-28T08:00:00.000000+00:00"
    finally:
        state.aclose()


@pytest.mark.parametrize(
    "minutes,now,count",
    [
        (15, "2026-03-27T08:07:00+00:00", 1),
        (5, "2026-03-27T08:07:00+00:00", 1),
        (1440, "2026-03-27T09:00:00+00:00", 0),
        (120, "2026-03-27T09:00:00+00:00", 0),
        (120, "2026-03-27T08:59:59+00:00", 1),
    ],
)
def test_interval_week_offline_arithmetic_catchup_and_strict_window(tmp_path, minutes, now, count):
    state = store(tmp_path)
    try:
        timer = add_timer(state, repeat="interval", interval_minutes=minutes)
        now = instant(now)
        occurrence = latest_occurrence(timer, now)
        assert occurrence is not None
        assert fire_timer(state, timer, now) == bool(count)
        assert state.get_timer(timer.id).session_mode == "isolated"
        assert instant(state.get_timer(timer.id).due_at) == occurrence + timedelta(minutes=minutes)
        assert (occurrence - instant(timer.due_at)) % timedelta(minutes=minutes) == timedelta(0)
        assert instant(state.get_timer(timer.id).due_at) > now
        assert state.db.execute("SELECT COUNT(*) FROM events").fetchone()[0] == count
        if count:
            epoch_min = (occurrence - datetime(1970, 1, 1, tzinfo=UTC)) // timedelta(minutes=1)
            row = state.db.execute("SELECT external_id FROM events").fetchone()
            assert row[0] == f"timer:{timer.id}:{epoch_min}"
    finally:
        state.aclose()


def test_one_shot_has_no_ttl_and_cancelled_or_fired_snapshots_do_nothing(tmp_path):
    state = store(tmp_path)
    try:
        timer = add_timer(state)
        now = instant(timer.due_at) + timedelta(days=7)
        assert fire_timer(state, timer, now)
        assert not fire_timer(state, timer, now)
        assert state.get_timer(timer.id).status == "fired"
        other = add_timer(state)
        state.cancel_waiting_item("t", other.id)
        assert not fire_timer(state, other, now)
        assert state.current_session is None and state.patrol_session is None
        assert state.db.execute("SELECT COUNT(*) FROM outbox").fetchone()[0] == 0
    finally:
        state.aclose()


@pytest.mark.parametrize(
    "due,local_time",
    [
        ("2026-03-20T08:00:15.250000+00:00", "09:00"),
        ("2026-10-25T01:30:00+00:00", "02:30"),
    ],
)
def test_explicit_first_due_preserves_seconds_or_second_fold(tmp_path, due, local_time):
    state = store(tmp_path)
    try:
        timer = add_timer(
            state, due=due, repeat="daily", zone="Europe/Madrid", local_time=local_time
        )
        now = instant(due)
        assert latest_occurrence(timer, now) == now
        assert fire_timer(state, timer, now)
        assert instant(state.get_timer(timer.id).due_at) > now
        assert not fire_timer(state, timer, now)
    finally:
        state.aclose()


def test_naive_instants_and_invalid_calendar_clock_fail_without_reading_history(tmp_path):
    state = store(tmp_path)
    try:
        timer = add_timer(state, repeat="daily", zone="UTC", local_time="09:00")
        with pytest.raises(ValueError):
            next_occurrence(timer, datetime(2026, 3, 27))
        with pytest.raises(ValueError):
            next_occurrence(replace(timer, local_time="SYNTHETIC_SECRET"), instant(timer.due_at))
    finally:
        state.aclose()
