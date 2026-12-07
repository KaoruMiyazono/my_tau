"""Validate task requests using shared timezone and occurrence calculations."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta, tzinfo
from typing import cast
from zoneinfo import ZoneInfo

from tau_personal.channels.telegram.alwayson_store import EventRow, Repeat, SessionMode, TimerRow
from tau_personal.runtime.timers import as_utc, iso_utc, next_occurrence
from tau_personal.runtime.timezones import zone_of
from tau_personal.runtime.turn_prompts import render_turn_input


@dataclass(frozen=True, slots=True)
class TimerSpec:
    due_at: str
    note: str
    repeat: Repeat
    interval_minutes: int
    local_time: str
    zone: str
    session_mode: SessionMode


def zone_label(zone: tzinfo) -> str:
    if isinstance(zone, ZoneInfo):
        return zone.key
    offset = zone.utcoffset(None)
    if offset is None or offset.total_seconds() % 60:
        raise ValueError("Unsupported zone offset")
    minutes = int(offset.total_seconds() // 60)
    return f"{'+' if minutes >= 0 else '-'}{abs(minutes) // 60:02}:{abs(minutes) % 60:02}"


def schedule_spec(
    when: object,
    note: object,
    repeat: object = "",
    interval_minutes: object = 0,
    isolated: object = None,
    *,
    now: datetime,
    zone_name: str | None = None,
) -> TimerSpec:
    if (
        not isinstance(when, str)
        or not re.fullmatch(
            r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}(?::[0-9]{2}(?:\.[0-9]{1,6})?)?(?:Z|[+-][0-9]{2}:[0-9]{2})?",
            when,
        )
        or not isinstance(note, str)
        or not note.strip()
        or len(note) > 16000
        or "\x00" in note
        or not isinstance(repeat, str)
        or repeat not in {"", "daily", "weekdays", "interval"}
        or type(interval_minutes) is not int
        or isolated is not None
        and type(isolated) is not bool
    ):
        raise ValueError("Invalid task arguments")
    if (repeat == "interval" and not 5 <= interval_minutes <= 1440) or (
        repeat != "interval" and interval_minutes != 0
    ):
        raise ValueError("Invalid task interval")
    now = as_utc(now)
    zone = zone_of(zone_name)
    parsed = datetime.fromisoformat(when)
    if parsed.tzinfo is None:
        aware = parsed.replace(tzinfo=zone, fold=0)
        if aware.astimezone(UTC).astimezone(zone).replace(tzinfo=None) != parsed:
            raise ValueError("Nonexistent local time")
        parsed = aware
    due = as_utc(parsed)
    if due <= now:
        raise ValueError("Task must be in the future")
    try:
        bound = now.replace(year=now.year + 1)
    except ValueError:
        bound = now.replace(year=now.year + 1, day=28)
    local = due.astimezone(zone)
    clock = local.strftime("%H:%M") if repeat in {"daily", "weekdays"} else ""
    label = zone_label(zone)
    mode: SessionMode = (
        "isolated"
        if (
            isolated
            if isolated is not None
            else repeat == "interval"
            or note.lstrip().casefold().startswith(("watch patrol", "腕表巡检"))
        )
        else "main"
    )
    if repeat == "weekdays" and local.weekday() >= 5:
        temporary = TimerRow(
            1,
            iso_utc(now),
            iso_utc(due),
            mode,
            note,
            "validation",
            "pending",
            cast(Repeat, repeat),
            interval_minutes,
            clock,
            label,
        )
        adjusted = next_occurrence(temporary, due - timedelta(microseconds=1))
        if adjusted is None:
            raise ValueError("No future weekday occurrence")
        due = adjusted
    if due > bound:
        raise ValueError("Task exceeds one calendar year")
    # Reject instructions that could never fit the existing native frontend boundary.
    render_turn_input(
        [
            EventRow(
                1,
                iso_utc(now),
                "timer",
                "timer:1",
                mode,
                "timer",
                {
                    "note": note,
                    "set_at": iso_utc(now),
                    "due_at": iso_utc(due),
                    "zone": label,
                    "repeat": repeat,
                },
            )
        ],
        now=now,
    )
    return TimerSpec(iso_utc(due), note, cast(Repeat, repeat), interval_minutes, clock, label, mode)
