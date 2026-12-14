"""Calendar scheduling and a metadata-only timer loop; no Host, model or delivery."""

from __future__ import annotations

import asyncio
import math
import re
from collections.abc import Awaitable, Callable
from datetime import UTC, date, datetime, time, timedelta, tzinfo
from functools import partial
from typing import TYPE_CHECKING, NoReturn

if TYPE_CHECKING:
    from tau_personal.runtime.approval_flow import ApprovalFlow

from tau_personal.alwayson.approval_guards import require_runtime_safe
from tau_personal.alwayson.models import Route, TimerRow
from tau_personal.alwayson.ports import TimerStore
from tau_personal.alwayson.schema import DEFAULT_CONVERSATION
from tau_personal.alwayson.store import PlatformStore
from tau_personal.alwayson.validation import utc_stamp
from tau_personal.runtime.diagnostics import (
    Diagnostic,
    Reason,
    SafeFailure,
    Stage,
    exception_diagnostic,
)
from tau_personal.runtime.timezones import parse_zone

LATE_HOURS = 12
WaitFn = Callable[[asyncio.Event, asyncio.Event, float], Awaitable[None]]


def utc_now() -> datetime:
    return datetime.now(UTC)


def as_utc(value: datetime) -> datetime:
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("Expected aware datetime")
    return value.astimezone(UTC)


def iso_utc(value: datetime) -> str:
    return utc_stamp(as_utc(value).isoformat(timespec="microseconds"))


def local_occurrence(day: date, local_time: str, zone: tzinfo) -> datetime | None:
    """Choose the first fold; skip nonexistent wall times instead of inventing a shift."""
    if not re.fullmatch(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]", local_time):
        raise ValueError("Invalid local clock time")
    hour, minute = map(int, local_time.split(":"))
    wall = datetime.combine(day, time(hour, minute), tzinfo=zone).replace(fold=0)
    result = wall.astimezone(UTC)
    if result.astimezone(zone).replace(tzinfo=None) != wall.replace(tzinfo=None):
        return None
    return result


def _anchor(timer: TimerRow) -> datetime:
    return datetime.fromisoformat(utc_stamp(timer.due_at))


def _interval(timer: TimerRow) -> timedelta:
    if type(timer.interval_minutes) is not int or not 5 <= timer.interval_minutes <= 1440:
        raise ValueError("Invalid interval timer")
    return timedelta(minutes=timer.interval_minutes)


def _calendar_candidate(timer: TimerRow, day: date, zone: tzinfo) -> datetime | None:
    if timer.repeat not in {"daily", "weekdays"}:
        raise ValueError("Invalid calendar timer")
    if timer.repeat == "weekdays" and day.weekday() >= 5:
        return None
    candidate = local_occurrence(day, timer.local_time, zone)
    anchor = _anchor(timer)
    local_anchor = anchor.astimezone(zone)
    if local_anchor.date() == day and local_anchor.strftime("%H:%M") == timer.local_time:
        # The explicit first due instant may carry seconds or select the second fold.
        return anchor
    return candidate


def next_occurrence(timer: TimerRow, after: datetime) -> datetime | None:
    """Next occurrence strictly after an instant, never before the stored due anchor."""
    after = as_utc(after)
    anchor = _anchor(timer)
    if timer.repeat == "":
        return anchor if anchor > after else None
    if timer.repeat == "interval":
        interval = _interval(timer)
        return anchor if after < anchor else anchor + ((after - anchor) // interval + 1) * interval
    zone = parse_zone(timer.zone)
    first = max(after.astimezone(zone).date(), anchor.astimezone(zone).date())
    # At most one weekly cycle plus timezone gap days; not proportional to downtime.
    for offset in range(9):
        candidate = _calendar_candidate(timer, first + timedelta(days=offset), zone)
        if candidate is not None and candidate >= anchor and candidate > after:
            return candidate
    raise ValueError("No supported calendar occurrence")


def latest_occurrence(timer: TimerRow, now: datetime) -> datetime | None:
    """Most recent eligible occurrence, not a replay of every missed interval/day."""
    now = as_utc(now)
    anchor = _anchor(timer)
    if now < anchor:
        return None
    if timer.repeat == "":
        return anchor
    if timer.repeat == "interval":
        interval = _interval(timer)
        return anchor + ((now - anchor) // interval) * interval
    zone = parse_zone(timer.zone)
    today = now.astimezone(zone).date()
    for offset in range(9):
        candidate = _calendar_candidate(timer, today - timedelta(days=offset), zone)
        if candidate is not None and anchor <= candidate <= now:
            return candidate
    return None


def fire_timer(
    store: TimerStore,
    timer: TimerRow,
    now: datetime,
    *,
    route: Route | None = None,
    approvals: ApprovalFlow | None = None,
) -> bool:
    """Insert first, then advance. No await between writes; one connection/event-loop owner."""
    now = as_utc(now)
    if isinstance(store, PlatformStore):
        if approvals is not None:
            approvals.check_start(store)
        else:
            require_runtime_safe(store.db, store.approval_access)
    if route is None and timer.conversation_id != DEFAULT_CONVERSATION:
        raise ValueError("Routed timers require a routed producer")
    current = store.get_timer(timer.id)
    if current is None or current.status != "pending" or _anchor(current) > now:
        return False
    timer = current  # Do not act on a stale cancelled/fired/advanced snapshot.
    if route is None and timer.conversation_id != DEFAULT_CONVERSATION:
        raise ValueError("Routed timers require a routed producer")
    insert_event = store.insert_event
    if route is not None:
        if not isinstance(store, PlatformStore):
            raise ValueError("Routed timers require the platform owner")
        store.check_route(route)
        if (timer.origin_instance, timer.conversation_id, timer.route_id) != (
            route.instance_id,
            route.conversation_id,
            route.route_id,
        ):
            raise ValueError("Timer route mismatch")
        insert_event = partial(store.insert_event, route=route)
    if is_retired_timer_note(timer.note):
        store.cancel_waiting_item("t", timer.id, route=route)
        return False
    occurrence = latest_occurrence(timer, now)
    queued = False
    if occurrence is not None:
        window = (
            timedelta(minutes=min(timer.interval_minutes * 2, 60))
            if timer.repeat == "interval"
            else timedelta(hours=LATE_HOURS)
        )
        # One-shot reminders are delivered once even after a long outage (no TTL in V1).
        if timer.repeat == "" or now - occurrence < window:
            suffix = (
                ""
                if timer.repeat == ""
                else f":{(occurrence - datetime(1970, 1, 1, tzinfo=UTC)) // timedelta(minutes=1)}"
                if timer.repeat == "interval"
                else ":" + occurrence.astimezone(parse_zone(timer.zone)).date().isoformat()
            )
            queued = (
                insert_event(
                    "timer",
                    f"timer:{timer.id}{suffix}",
                    timer.session_mode,
                    "timer",
                    {
                        "timer_id": timer.id,
                        "note": timer.note,
                        "repeat": timer.repeat,
                        "set_at": timer.created_at,
                        "due_at": iso_utc(occurrence),
                        "zone": timer.zone,
                        "interval_minutes": timer.interval_minutes,
                    },
                    iso_utc(now),
                )
                is not None
            )
    if timer.repeat == "":
        store.mark_timer_fired(timer.id)
    else:
        following = next_occurrence(timer, now)
        if following is None:
            raise ValueError("Missing next timer occurrence")
        store.advance_timer(timer.id, iso_utc(following))
    return queued


def is_retired_timer_note(note: object) -> bool:
    # These four prefixes selected health-only templates in old stores, even
    # where the actual note made no mention of health. Never reinterpret them.
    return isinstance(note, str) and note.lstrip().casefold().startswith(
        ("daily brief", "每日简报", "watch patrol", "腕表巡检")
    )


async def wait_any(stop: asyncio.Event, wake: asyncio.Event, timeout: float) -> None:
    """Always join both event waiters, including on timeout or caller cancellation."""
    async with asyncio.TaskGroup() as group:
        tasks = [group.create_task(stop.wait()), group.create_task(wake.wait())]
        try:
            await asyncio.wait(tasks, timeout=timeout, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for task in tasks:
                task.cancel()


class TimerLoop:
    CHECK_SECONDS = 30.0

    def __init__(
        self,
        store: TimerStore,
        *,
        on_event_queued: Callable[[], None],
        now_fn: Callable[[], datetime] = utc_now,
        wait_fn: WaitFn = wait_any,
        check_seconds: float = CHECK_SECONDS,
        can_queue: Callable[[], bool] | None = None,
        routed: bool = False,
        approvals: ApprovalFlow | None = None,
    ) -> None:
        if (
            isinstance(check_seconds, bool)
            or not math.isfinite(check_seconds)
            or check_seconds <= 0
        ):
            raise ValueError("Invalid timer check interval")
        if routed and not isinstance(store, PlatformStore):
            raise ValueError("Routed timers require the platform owner")
        if approvals is not None and (
            not isinstance(store, PlatformStore) or approvals.store is not store
        ):
            raise ValueError("Approval producer owner mismatch")
        self.approvals = approvals
        self._routed = store if routed and isinstance(store, PlatformStore) else None
        self._store = store
        self._on_event_queued = on_event_queued
        self._now = now_fn
        self._wait = wait_fn
        self._check_seconds = check_seconds
        self.wake_event = asyncio.Event()
        self.stop_event = asyncio.Event()
        self._running = False
        self._can_queue = can_queue
        self.blocked = False

    def wake(self) -> None:
        self.wake_event.set()

    def stop(self) -> None:
        self.stop_event.set()
        self.wake_event.set()

    def step(self) -> int:
        try:
            if isinstance(self._store, PlatformStore):
                if self.approvals is not None:
                    self.approvals.check_start(self._store)
                else:
                    require_runtime_safe(self._store.db, self._store.approval_access)
            now = as_utc(self._now())
            queued = (
                self.approvals.outcomes.sweep(iso_utc(now)) if self.approvals is not None else 0
            )
            self.blocked = False
            due = (
                self._routed.due_routed_timers(iso_utc(now))
                if self._routed is not None
                else self._store.due_timers(iso_utc(now))
            )
            for timer in due:
                if self._can_queue is not None and not self._can_queue():
                    self.blocked = True
                    break
                queued += fire_timer(
                    self._store,
                    timer,
                    now,
                    route=self._routed.route(timer.route_id) if self._routed is not None else None,
                    approvals=self.approvals,
                )
            return queued
        except Exception as error:
            self._fail(error)

    def sleep_seconds(self) -> float:
        try:
            if self.blocked:
                return self._check_seconds
            due = (
                self._routed.next_routed_timer_due()
                if self._routed is not None
                else self._store.next_timer_due()
            )
            if due is None:
                return self._check_seconds
            return max(
                0.0,
                min(
                    self._check_seconds,
                    (datetime.fromisoformat(utc_stamp(due)) - as_utc(self._now())).total_seconds(),
                ),
            )
        except Exception as error:
            self._fail(error)

    @staticmethod
    def _fail(error: Exception) -> NoReturn:
        reason = Reason.INVALID if isinstance(error, (ValueError, OverflowError)) else None
        diagnostic = (
            Diagnostic(Stage.STATE, reason) if reason else exception_diagnostic(error, Stage.STATE)
        )
        raise SafeFailure(diagnostic) from None

    async def run_forever(self) -> None:
        if self._running:
            raise SafeFailure(Diagnostic(Stage.STATE, Reason.CONDITION))
        self._running = True
        try:
            while not self.stop_event.is_set():
                # Clear BEFORE reads: a wake arriving during step/callback remains latched.
                self.wake_event.clear()
                if self.step() > 0:
                    self._on_event_queued()
                if not self.stop_event.is_set():
                    await self._wait(self.stop_event, self.wake_event, self.sleep_seconds())
        except Exception as error:
            self._fail(error)
        finally:
            self._running = False
