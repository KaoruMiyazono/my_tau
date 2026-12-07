"""Always-on platform state on ChannelStore's sole connection, never an Agent journal."""

from __future__ import annotations

import json
import re
import sqlite3
from contextlib import AbstractContextManager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Literal, cast

from tau_agent.types import JSONValue
from tau_personal.runtime.timezones import parse_zone

Source = Literal["telegram", "timer"]
SessionMode = Literal["main", "isolated"]
Repeat = Literal["", "daily", "weekdays", "interval"]
_SCHEMA = """
BEGIN IMMEDIATE;
CREATE TABLE IF NOT EXISTS events(
 id INTEGER PRIMARY KEY AUTOINCREMENT, received_at TEXT NOT NULL,
 source TEXT NOT NULL CHECK(source IN ('telegram','timer')), external_id TEXT NOT NULL,
 session_mode TEXT NOT NULL DEFAULT 'main' CHECK(session_mode IN ('main','isolated')),
 kind TEXT NOT NULL, payload TEXT NOT NULL,
 status TEXT NOT NULL DEFAULT 'pending'
 CHECK(status IN ('pending','claimed','done','failed','cancelled')),
 UNIQUE(source,external_id));
CREATE INDEX IF NOT EXISTS events_status ON events(status,id);
CREATE TABLE IF NOT EXISTS timers(
 id INTEGER PRIMARY KEY AUTOINCREMENT, created_at TEXT NOT NULL,due_at TEXT NOT NULL,
 session_mode TEXT NOT NULL DEFAULT 'main' CHECK(session_mode IN ('main','isolated')),
 note TEXT NOT NULL,idempotency_key TEXT NOT NULL UNIQUE,
 status TEXT NOT NULL DEFAULT 'pending' CHECK(status IN ('pending','fired','cancelled')),
 repeat TEXT NOT NULL DEFAULT '' CHECK(repeat IN ('','daily','weekdays','interval')),
 interval_minutes INTEGER NOT NULL DEFAULT 0,
 local_time TEXT NOT NULL DEFAULT '',zone TEXT NOT NULL DEFAULT '');
CREATE INDEX IF NOT EXISTS timers_due ON timers(status,due_at);
CREATE TABLE IF NOT EXISTS runs(
 id INTEGER PRIMARY KEY AUTOINCREMENT,source TEXT NOT NULL CHECK(source IN ('telegram','timer')),
 session_mode TEXT NOT NULL DEFAULT 'main' CHECK(session_mode IN ('main','isolated')),
 started_at TEXT NOT NULL,ended_at TEXT NOT NULL DEFAULT '',
 status TEXT NOT NULL DEFAULT 'running',
 event_ids TEXT NOT NULL,pending_call TEXT NOT NULL DEFAULT '',
 pending_hash TEXT NOT NULL DEFAULT '');
CREATE INDEX IF NOT EXISTS runs_status ON runs(status,id);
COMMIT;
"""


def utc_stamp(value: str) -> str:
    if not isinstance(value, str) or not re.fullmatch(
        r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}\.[0-9]{6}\+00:00", value
    ):
        raise ValueError("Expected canonical UTC timestamp")
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        raise ValueError("Invalid UTC timestamp") from None
    if parsed.isoformat(timespec="microseconds") != value:
        raise ValueError("Invalid UTC timestamp")
    return value


def _mode(mode: str) -> None:
    if mode not in {"main", "isolated"}:
        raise ValueError("Invalid session mode")


def _positive(value: int) -> None:
    if type(value) is not int or not 1 <= value <= 2**63 - 1:
        raise ValueError("Invalid platform identifier")


def _ids(values: list[int]) -> None:
    if not values or len(values) > 64:
        raise ValueError("Expected bounded ordered unique event identifiers")
    for value in values:
        _positive(value)
    if values != sorted(set(values)):
        raise ValueError("Expected bounded ordered unique event identifiers")


def _text(value: str, maximum: int) -> None:
    if not isinstance(value, str) or not value.strip() or len(value) > maximum or "\x00" in value:
        raise ValueError("Invalid platform text")


@dataclass(frozen=True, slots=True)
class EventRow:
    id: int
    received_at: str
    source: Source
    external_id: str
    session_mode: SessionMode
    kind: str
    payload: dict[str, JSONValue] = field(repr=False)
    status: str = "pending"

    @property
    def batchable(self) -> bool:
        text = self.payload.get("text")
        return (
            self.source == "telegram"
            and self.kind == "prompt"
            and isinstance(text, str)
            and bool(text.strip())
            and len(text) <= 16000
            and not text.lstrip().startswith("/")
            and self.payload.get("batchable", True) is True
        )


@dataclass(frozen=True, slots=True)
class TimerRow:
    id: int
    created_at: str
    due_at: str
    session_mode: SessionMode
    note: str = field(repr=False)
    idempotency_key: str = field(repr=False)
    status: str
    repeat: Repeat
    interval_minutes: int
    local_time: str
    zone: str


def _event(row: tuple[object, ...]) -> EventRow:
    return EventRow(
        int(cast(int, row[0])),
        str(row[1]),
        cast(Source, row[2]),
        str(row[3]),
        cast(SessionMode, row[4]),
        str(row[5]),
        json.loads(str(row[6])),
        str(row[7]),
    )


def _timer(row: tuple[object, ...]) -> TimerRow:
    return TimerRow(
        int(cast(int, row[0])),
        str(row[1]),
        str(row[2]),
        cast(SessionMode, row[3]),
        str(row[4]),
        str(row[5]),
        str(row[6]),
        cast(Repeat, row[7]),
        int(cast(int, row[8])),
        str(row[9]),
        str(row[10]),
    )


class AlwaysOnStore:
    """Method mixin only: ChannelStore owns connection, transactions and deliveries."""

    db: sqlite3.Connection

    def _atomic(self) -> AbstractContextManager[None]:
        raise NotImplementedError

    def _delivery_statements(self, key: str, text: str) -> list[tuple[str, tuple[object, ...]]]:
        raise NotImplementedError

    def _initialize_alwayson(self) -> None:
        self.db.executescript(_SCHEMA)

    def event_backlog(self) -> int:
        return int(
            self.db.execute("SELECT COUNT(*) FROM events WHERE status='pending'").fetchone()[0]
        )

    def get_event(self, event_id: int) -> EventRow | None:
        _positive(event_id)
        row = self.db.execute("SELECT * FROM events WHERE id=?", (event_id,)).fetchone()
        return _event(row) if row else None

    def insert_event(
        self,
        source: Source,
        external_id: str,
        session_mode: SessionMode,
        kind: str,
        payload: dict[str, JSONValue],
        received_at: str,
    ) -> int | None:
        utc_stamp(received_at)
        _mode(session_mode)
        _text(external_id, 200)
        if source not in {"telegram", "timer"} or kind not in {
            "prompt",
            "new",
            "compact",
            "resume",
            "timer",
        }:
            raise ValueError("Invalid event source or kind")
        if (source == "timer") != (kind == "timer"):
            raise ValueError("Invalid event source/kind pairing")
        if not isinstance(payload, dict):
            raise ValueError("Invalid event payload")
        try:
            encoded = json.dumps(
                payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
            )
        except (ValueError, TypeError):
            raise ValueError("Invalid event payload") from None
        if len(encoded.encode("utf-8")) > 64 * 1024:
            raise ValueError("Event payload exceeds bound")
        result = self.db.execute(
            "INSERT OR IGNORE INTO events(received_at,source,external_id,session_mode,"
            "kind,payload) VALUES(?,?,?,?,?,?)",
            (received_at, source, external_id, session_mode, kind, encoded),
        )
        return (
            int(result.lastrowid) if result.rowcount == 1 and result.lastrowid is not None else None
        )

    def claim_next_event(self) -> EventRow | None:
        """Claim is reversible only until start_run persists execution admission."""
        with self._atomic():
            row = self.db.execute(
                "SELECT * FROM events WHERE status='pending' ORDER BY id LIMIT 1"
            ).fetchone()
            if row is None:
                return None
            self.db.execute(
                "UPDATE events SET status='claimed' WHERE id=? AND status='pending'", (row[0],)
            )
            event = _event(row)
            return EventRow(
                event.id,
                event.received_at,
                event.source,
                event.external_id,
                event.session_mode,
                event.kind,
                event.payload,
                "claimed",
            )

    def claim_batchable_prompts(
        self, session_mode: SessionMode, *, limit: int = 8, remaining_chars: int | None = None
    ) -> list[EventRow]:
        """Claim a bounded contiguous prefix; commands and other modes are barriers."""
        _mode(session_mode)
        if type(limit) is not int or not 1 <= limit <= 64:
            raise ValueError("Invalid batch bound")
        if remaining_chars is not None and (
            type(remaining_chars) is not int or not 0 <= remaining_chars <= 16000
        ):
            raise ValueError("Invalid remaining batch budget")
        with self._atomic():
            rows = self.db.execute(
                "SELECT * FROM events WHERE status='pending' ORDER BY id LIMIT ?", (limit,)
            ).fetchall()
            result = []
            for row in rows:
                event = _event(row)
                if event.session_mode != session_mode or not event.batchable:
                    break
                cost = len(str(event.payload["text"])) + 2
                if remaining_chars is not None:
                    if cost > remaining_chars:
                        break
                    remaining_chars -= cost
                self.db.execute(
                    "UPDATE events SET status='claimed' WHERE id=? AND status='pending'",
                    (event.id,),
                )
                result.append(
                    EventRow(
                        event.id,
                        event.received_at,
                        event.source,
                        event.external_id,
                        event.session_mode,
                        event.kind,
                        event.payload,
                        "claimed",
                    )
                )
            return result

    def _running_events(self) -> set[int]:
        return {
            int(item)
            for row in self.db.execute("SELECT event_ids FROM runs WHERE status='running'")
            for item in json.loads(row[0])
        }

    def mark_events(self, ids: list[int], status: str) -> None:
        _ids(ids)
        if status not in {"pending", "done", "failed", "cancelled"}:
            raise ValueError("Invalid event transition")
        with self._atomic():
            if self._running_events().intersection(ids):
                raise ValueError("Active run owns events")
            for event_id in ids:
                event = self.get_event(event_id)
                if event is None or event.status not in (
                    {"claimed"} if status == "pending" else {"pending", "claimed"}
                ):
                    raise ValueError("Event transition is not owned")
                if status == "pending":
                    self.db.execute("UPDATE events SET status=? WHERE id=?", (status, event_id))
                else:
                    self.db.execute(
                        "UPDATE events SET status=?,payload='{}' WHERE id=?", (status, event_id)
                    )

    def start_run(
        self, source: Source, session_mode: SessionMode, event_ids: list[int], started_at: str
    ) -> int:
        """The consumer must commit this before opening a Host or invoking any action."""
        utc_stamp(started_at)
        _mode(session_mode)
        _ids(event_ids)
        if source not in {"telegram", "timer"}:
            raise ValueError("Invalid run source")
        with self._atomic():
            if self._running_events().intersection(event_ids):
                raise ValueError("Events already have active owner")
            events = [self.get_event(event_id) for event_id in event_ids]
            for event in events:
                if (
                    event is None
                    or event.status != "claimed"
                    or event.source != source
                    or event.session_mode != session_mode
                ):
                    raise ValueError("Run does not own claimed events")
                if len(events) > 1 and not event.batchable:
                    raise ValueError("Only plain prompts may share a run")
            cursor = self.db.execute(
                "INSERT INTO runs(source,session_mode,started_at,event_ids) VALUES(?,?,?,?)",
                (source, session_mode, started_at, json.dumps(event_ids, separators=(",", ":"))),
            )
            assert cursor.lastrowid is not None
            return int(cursor.lastrowid)

    def finish_run(
        self, run_id: int, status: str, ended_at: str, reply_text: str | None, silent: bool
    ) -> None:
        """Commit terminal state, logical payload clearing and delivery together."""
        _positive(run_id)
        utc_stamp(ended_at)
        if (
            status not in {"done", "failed"}
            or type(silent) is not bool
            or (reply_text is not None and not isinstance(reply_text, str))
        ):
            raise ValueError("Invalid run completion")
        with self._atomic():
            row = self.db.execute(
                "SELECT source,started_at,event_ids FROM runs WHERE id=? AND status='running'",
                (run_id,),
            ).fetchone()
            if row is None or ended_at < row[1]:
                raise ValueError("Run completion is not owned")
            if silent and row[0] != "timer":
                raise ValueError("Only timer turns may suppress delivery")
            ids = json.loads(row[2])
            events = [self.get_event(event_id) for event_id in ids]
            if any(event is None or event.status != "claimed" for event in events):
                raise ValueError("Run events are not claimed")
            self.db.execute(
                "UPDATE runs SET status=?,ended_at=? WHERE id=?", (status, ended_at, run_id)
            )
            for event_id in ids:
                self.db.execute(
                    "UPDATE events SET status=?,payload='{}' WHERE id=?",
                    ("done" if status == "done" else "failed", event_id),
                )
            self.db.execute(
                "UPDATE outbox SET status='obsolete' WHERE group_key GLOB ? AND status='pending'",
                (f"run:{run_id}:progress:*",),
            )
            if not silent and reply_text:
                key = f"run:{run_id}:" + ("final" if status == "done" else "failed")
                for sql, values in self._delivery_statements(key, reply_text):
                    self.db.execute(sql, values)

    def recover_events(self, now_iso: str | None = None) -> int:
        """Never rerun an execution-started timer; only unstarted timer claims may return."""
        stamp = utc_stamp(
            now_iso if now_iso is not None else datetime.now(UTC).isoformat(timespec="microseconds")
        )
        with self._atomic():
            running = self._running_events()
            rows = self.db.execute("SELECT * FROM events WHERE status='claimed'").fetchall()
            for raw in rows:
                event = _event(raw)
                target = "failed"
                if event.source == "timer" and event.id not in running:
                    timer_id = (
                        event.external_id.split(":")[1]
                        if event.external_id.startswith("timer:")
                        else ""
                    )
                    timer = (
                        self.get_timer(int(timer_id))
                        if timer_id.isascii() and timer_id.isdecimal() and int(timer_id) > 0
                        else None
                    )
                    target = (
                        "cancelled"
                        if timer is not None and timer.status == "cancelled"
                        else "pending"
                    )
                if target == "pending":
                    self.db.execute("UPDATE events SET status='pending' WHERE id=?", (event.id,))
                else:
                    self.db.execute(
                        "UPDATE events SET status=?,payload='{}' WHERE id=?", (target, event.id)
                    )
                    if event.source == "telegram":
                        for sql, values in self._delivery_statements(
                            f"event:{event.id}:restart",
                            "重启恢复：事件执行未确认；未自动重做模型或工具。",
                        ):
                            self.db.execute(sql, values)
            for run_id, started in self.db.execute(
                "SELECT id,started_at FROM runs WHERE status='running'"
            ).fetchall():
                self.db.execute(
                    "UPDATE runs SET status='failed',ended_at=? WHERE id=?",
                    (max(stamp, started), run_id),
                )
                self.db.execute(
                    "UPDATE outbox SET status='obsolete' "
                    "WHERE group_key GLOB ? AND status='pending'",
                    (f"run:{run_id}:progress:*",),
                )
            return len(rows)

    def get_timer(self, timer_id: int) -> TimerRow | None:
        _positive(timer_id)
        row = self.db.execute("SELECT * FROM timers WHERE id=?", (timer_id,)).fetchone()
        return _timer(row) if row else None

    def timer_for_key(self, key: str) -> TimerRow | None:
        _text(key, 200)
        row = self.db.execute("SELECT * FROM timers WHERE idempotency_key=?", (key,)).fetchone()
        return _timer(row) if row else None

    def insert_timer(
        self,
        *,
        created_at: str,
        due_at: str,
        note: str,
        idempotency_key: str,
        session_mode: SessionMode | None = None,
        repeat: Repeat = "",
        interval_minutes: int = 0,
        local_time: str = "",
        zone: str = "",
    ) -> int | None:
        utc_stamp(created_at)
        utc_stamp(due_at)
        _text(note, 16000)
        _text(idempotency_key, 200)
        mode = (
            session_mode
            if session_mode is not None
            else "isolated"
            if repeat == "interval"
            else "main"
        )
        _mode(mode)
        if (
            due_at <= created_at
            or repeat not in {"", "daily", "weekdays", "interval"}
            or type(interval_minutes) is not int
        ):
            raise ValueError("Invalid timer specification")
        if zone:
            parse_zone(zone)
        if repeat in {"daily", "weekdays"}:
            if (
                not zone
                or not re.fullmatch(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]", local_time)
                or interval_minutes != 0
            ):
                raise ValueError("Invalid calendar timer")
        elif repeat == "interval":
            if not 5 <= interval_minutes <= 1440 or local_time:
                raise ValueError("Invalid interval timer")
        elif interval_minutes != 0 or local_time:
            raise ValueError("Invalid one-shot timer")
        cursor = self.db.execute(
            "INSERT OR IGNORE INTO timers(created_at,due_at,session_mode,note,idempotency_key,"
            "repeat,interval_minutes,local_time,zone) VALUES(?,?,?,?,?,?,?,?,?)",
            (
                created_at,
                due_at,
                mode,
                note,
                idempotency_key,
                repeat,
                interval_minutes,
                local_time,
                zone,
            ),
        )
        return (
            int(cursor.lastrowid) if cursor.rowcount == 1 and cursor.lastrowid is not None else None
        )

    def due_timers(self, now_iso: str, *, limit: int = 128) -> list[TimerRow]:
        utc_stamp(now_iso)
        if type(limit) is not int or not 1 <= limit <= 1000:
            raise ValueError("Invalid timer query bound")
        return [
            _timer(row)
            for row in self.db.execute(
                "SELECT * FROM timers WHERE status='pending' AND due_at<=? "
                "ORDER BY due_at,id LIMIT ?",
                (now_iso, limit),
            )
        ]

    def next_timer_due(self) -> str | None:
        row = self.db.execute("SELECT MIN(due_at) FROM timers WHERE status='pending'").fetchone()
        return str(row[0]) if row and row[0] is not None else None

    def advance_timer(self, timer_id: int, next_due_iso: str) -> bool:
        _positive(timer_id)
        utc_stamp(next_due_iso)
        return (
            self.db.execute(
                "UPDATE timers SET due_at=? WHERE id=? AND status='pending' "
                "AND repeat!='' AND due_at<?",
                (next_due_iso, timer_id, next_due_iso),
            ).rowcount
            == 1
        )

    def mark_timer_fired(self, timer_id: int) -> bool:
        _positive(timer_id)
        return (
            self.db.execute(
                "UPDATE timers SET status='fired' WHERE id=? AND status='pending' AND repeat=''",
                (timer_id,),
            ).rowcount
            == 1
        )

    def cancel_waiting_item(self, prefix: str, item_id: int) -> bool:
        """Cancel future/unstarted work, never execution or externally attempted delivery."""
        _positive(item_id)
        if prefix not in {"t", "m", "r"}:
            raise ValueError("Invalid waiting namespace")
        if prefix == "r":
            return False
        with self._atomic():
            if prefix == "t":
                result = self.db.execute(
                    "UPDATE timers SET status='cancelled' WHERE id=? AND status='pending'",
                    (item_id,),
                )
                if result.rowcount != 1:
                    return False
                self.db.execute(
                    "UPDATE events SET status='cancelled',payload='{}' "
                    "WHERE status='pending' AND source='timer' "
                    "AND (external_id=? OR external_id GLOB ?)",
                    (f"timer:{item_id}", f"timer:{item_id}:*"),
                )
                return True
            row = self.db.execute("SELECT group_key FROM outbox WHERE id=?", (item_id,)).fetchone()
            if row is None:
                return False
            statuses = {
                r[0]
                for r in self.db.execute("SELECT status FROM outbox WHERE group_key=?", (row[0],))
            }
            if not statuses or not statuses <= {"pending", "failed"}:
                return False
            return (
                self.db.execute(
                    "UPDATE outbox SET status='cancelled' WHERE group_key=? "
                    "AND status IN ('pending','failed')",
                    (row[0],),
                ).rowcount
                > 0
            )

    @property
    def patrol_session(self) -> str | None:
        row = self.db.execute("SELECT value FROM meta WHERE key='patrol_session'").fetchone()
        return str(row[0]) if row else None

    def remember_patrol_session(self, native_id: str) -> None:
        if not isinstance(native_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", native_id):
            raise ValueError("Invalid native session identifier")
        self.db.execute("INSERT OR REPLACE INTO meta VALUES('patrol_session',?)", (native_id,))
