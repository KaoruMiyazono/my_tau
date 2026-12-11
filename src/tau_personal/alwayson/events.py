"""V2 platform events/timers/runs; compatibility claims stay on the default route."""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime
from typing import cast

from tau_agent.types import JSONValue
from tau_personal.alwayson.migrations import migrate
from tau_personal.alwayson.models import (
    EventRow,
    LegacyBinding,
    Repeat,
    Route,
    SessionMode,
    Source,
    TimerRow,
)
from tau_personal.alwayson.routing import RoutingStore
from tau_personal.alwayson.schema import (
    DEFAULT_CONVERSATION,
    DEFAULT_INSTANCE,
    EVENT_COLUMNS,
    TIMER_COLUMNS,
)
from tau_personal.alwayson.validation import parse_zone, utc_stamp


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
        str(row[8]),
        str(row[9]),
        str(row[10]),
        int(cast(int, row[11])) if row[11] is not None else None,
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
        str(row[11]),
        str(row[12]),
        str(row[13]),
    )


class AlwaysOnStore(RoutingStore):
    """Method mixin only: PlatformStore owns connection, transactions and deliveries."""

    _legacy_binding: LegacyBinding
    _adopt_legacy_scope: bool

    def _initialize_alwayson(self) -> None:
        migrate(
            self.db,
            self._legacy_binding,
            self._requested_scope,
            adopt_legacy_scope=self._adopt_legacy_scope,
        )

    def event_backlog(self) -> int:
        return int(
            self.db.execute("SELECT COUNT(*) FROM events WHERE status='pending'").fetchone()[0]
        )

    def get_event(self, event_id: int) -> EventRow | None:
        _positive(event_id)
        row = self.db.execute(
            f"SELECT {EVENT_COLUMNS} FROM events WHERE id=?", (event_id,)
        ).fetchone()
        return _event(row) if row else None

    def insert_event(
        self,
        source: Source,
        external_id: str,
        session_mode: SessionMode,
        kind: str,
        payload: dict[str, JSONValue],
        received_at: str,
        *,
        route: Route | None = None,
    ) -> int | None:
        utc_stamp(received_at)
        selected = route or self.default_route
        self.check_route(selected)
        _mode(session_mode)
        _text(external_id, 200)
        if source not in {"telegram", "timer", "web"} or kind not in {
            "prompt",
            "new",
            "compact",
            "resume",
            "timer",
        }:
            raise ValueError("Invalid event source or kind")
        if (source == "timer") != (kind == "timer"):
            raise ValueError("Invalid event source/kind pairing")
        if source != "timer":
            kind_row = self.db.execute(
                "SELECT kind FROM channel_bindings WHERE id=?", (selected.instance_id,)
            ).fetchone()
            if kind_row is None or kind_row[0] != source:
                raise ValueError("Invalid source binding")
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
            "kind,payload,origin_instance,conversation_id,route_id) VALUES(?,?,?,?,?,?,?,?,?)",
            (
                received_at,
                source,
                external_id,
                session_mode,
                kind,
                encoded,
                selected.instance_id,
                selected.conversation_id,
                selected.route_id,
            ),
        )
        return (
            int(result.lastrowid) if result.rowcount == 1 and result.lastrowid is not None else None
        )

    def admit_routed_event(
        self, route: Route, external_id: str, text: str, received_at: str, *, capacity: int = 8
    ) -> int | None:
        """Storage-only admission for ordinary prompts; adapter auth is not supplied here."""
        self.check_route(route)
        utc_stamp(received_at)
        if not text.strip() or len(text) > 16000 or type(capacity) is not int or capacity < 1:
            raise ValueError("Invalid routed input")
        if route == self.default_route and re.fullmatch(r"[1-9][0-9]{0,18}", external_id):
            if not self.admit_event(
                int(external_id), "prompt", text, received_at, capacity=capacity
            ):
                return None
            row = self.db.execute(
                "SELECT id FROM events WHERE source='telegram' "
                "AND origin_instance=? AND external_id=?",
                (DEFAULT_INSTANCE, "telegram:" + external_id),
            ).fetchone()
            return int(row[0]) if row is not None else None
        with self._write():
            if self.claim_ingress(route, external_id, "prompt", text) != "new":
                return None
            if (
                self.event_backlog() >= capacity
                or self.db.execute(
                    "SELECT COUNT(*) FROM outbox WHERE status IN ('pending','sending')"
                ).fetchone()[0]
                >= 32
            ):
                self.db.execute(
                    "UPDATE ingress_receipts SET status='rejected' "
                    "WHERE instance_id=? AND external_id=?",
                    (route.instance_id, external_id),
                )
                return None
            kind_row = self.db.execute(
                "SELECT kind FROM channel_bindings WHERE id=?", (route.instance_id,)
            ).fetchone()
            assert kind_row is not None
            ident = self.insert_event(
                cast(Source, kind_row[0]),
                external_id,
                "main",
                "prompt",
                {"text": text},
                received_at,
                route=route,
            )
            if ident is None:
                raise ValueError("Routed admission conflict")
            self.db.execute(
                "UPDATE ingress_receipts SET status='event',event_id=? "
                "WHERE instance_id=? AND external_id=?",
                (ident, route.instance_id, external_id),
            )
            return ident

    def claim_next_event(self) -> EventRow | None:
        return self._claim_event(legacy=True)

    def claim_routed_event(self) -> EventRow | None:
        self._explicit()
        return self._claim_event(legacy=False)

    def _claim_event(self, *, legacy: bool) -> EventRow | None:
        with self._atomic():
            where = " AND conversation_id=? AND source IN ('telegram','timer')" if legacy else ""
            row = self.db.execute(
                f"SELECT {EVENT_COLUMNS} FROM events WHERE status='pending'{where} "
                "AND source!='approval' AND NOT EXISTS(SELECT 1 FROM approval_slots s "
                "WHERE s.conversation_id=events.conversation_id) ORDER BY id LIMIT 1",
                (DEFAULT_CONVERSATION,) if legacy else (),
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
                event.origin_instance,
                event.conversation_id,
                event.route_id,
                event.parent_run_id,
            )

    def claim_batchable_prompts(
        self,
        session_mode: SessionMode,
        *,
        limit: int = 8,
        remaining_chars: int | None = None,
        route: Route | None = None,
    ) -> list[EventRow]:
        """Claim a bounded contiguous prefix; commands and other modes are barriers."""
        _mode(session_mode)
        if type(limit) is not int or not 1 <= limit <= 64:
            raise ValueError("Invalid batch bound")
        if remaining_chars is not None and (
            type(remaining_chars) is not int or not 0 <= remaining_chars <= 16000
        ):
            raise ValueError("Invalid remaining batch budget")
        if route is not None:
            self.check_route(route)
        with self._atomic():
            where = " AND conversation_id=?" if route is None else ""
            rows = self.db.execute(
                f"SELECT {EVENT_COLUMNS} FROM events WHERE status='pending'{where} "
                "AND NOT EXISTS(SELECT 1 FROM approval_slots s "
                "WHERE s.conversation_id=events.conversation_id) ORDER BY id LIMIT ?",
                (DEFAULT_CONVERSATION, limit) if route is None else (limit,),
            ).fetchall()
            result = []
            for row in rows:
                event = _event(row)
                if (
                    event.session_mode != session_mode
                    or not event.batchable
                    or route is not None
                    and (
                        event.route_id != route.route_id
                        or event.origin_instance != route.instance_id
                    )
                ):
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
                        event.origin_instance,
                        event.conversation_id,
                        event.route_id,
                        event.parent_run_id,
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
        if source not in {"telegram", "timer", "web"}:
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
            first = events[0]
            assert first is not None
            route = self.route(first.route_id)
            if self.db.execute(
                "SELECT 1 FROM approval_slots WHERE conversation_id=?", (route.conversation_id,)
            ).fetchone():
                raise ValueError("Conversation requires approval disposition")
            if any(
                event is not None
                and (event.origin_instance, event.conversation_id, event.route_id)
                != (route.instance_id, route.conversation_id, route.route_id)
                for event in events
            ):
                raise ValueError("Mixed run routes")
            cursor = self.db.execute(
                "INSERT INTO runs(source,session_mode,started_at,event_ids,origin_instance,"
                "conversation_id,route_id,native_session_id) VALUES(?,?,?,?,?,?,?,?)",
                (
                    source,
                    session_mode,
                    started_at,
                    json.dumps(event_ids, separators=(",", ":")),
                    route.instance_id,
                    route.conversation_id,
                    route.route_id,
                    None,  # caller binds the public Native ID after actual prepare/adopt
                ),
            )
            assert cursor.lastrowid is not None
            return int(cursor.lastrowid)

    def bind_run_session(self, run_id: int, native_id: str) -> None:
        """Bind once from an actual public Native owner; never infer from a moving pointer."""
        _positive(run_id)
        with self._write():
            row = self.db.execute(
                "SELECT conversation_id,native_session_id FROM runs "
                "WHERE id=? AND status='running'",
                (run_id,),
            ).fetchone()
            owner = self.db.execute(
                "SELECT conversation_id FROM native_sessions WHERE native_id=?", (native_id,)
            ).fetchone()
            if row is None or owner != (row[0],) or row[1] not in (None, native_id):
                raise ValueError("Native run binding is not owned")
            self.db.execute("UPDATE runs SET native_session_id=? WHERE id=?", (native_id, run_id))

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
                "SELECT source,started_at,event_ids,origin_instance,conversation_id,route_id "
                "FROM runs WHERE id=? AND status='running'",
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
                "UPDATE outbox SET status='obsolete' WHERE channel_instance=? "
                "AND group_key GLOB ? AND status='pending'",
                (row[3], f"run:{run_id}:progress:*"),
            )
            if not silent and reply_text:
                key = f"run:{run_id}:" + ("final" if status == "done" else "failed")
                selected = self.route(str(row[5]))
                statements = (
                    self._delivery_statements(key, reply_text)
                    if selected == self.default_route
                    else self._delivery_statements(key, reply_text, route=selected)
                )
                for sql, values in statements:
                    self.db.execute(sql, values)

    def recover_events(self, now_iso: str | None = None, *, routed: bool = False) -> int:
        """Never rerun an execution-started timer; only unstarted timer claims may return."""
        stamp = utc_stamp(
            now_iso if now_iso is not None else datetime.now(UTC).isoformat(timespec="microseconds")
        )
        if routed:
            self._explicit()
        where = "" if routed else " AND conversation_id=?"
        context_values = () if routed else (DEFAULT_CONVERSATION,)
        with self._atomic():
            running = self._running_events()
            rows = self.db.execute(
                f"SELECT {EVENT_COLUMNS} FROM events WHERE status='claimed' "
                f"AND source!='approval'{where}",
                context_values,
            ).fetchall()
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
                    if event.source in {"telegram", "web"}:
                        key = f"event:{event.id}:restart"
                        notice = "重启恢复：事件执行未确认；未自动重做模型或工具。"
                        selected = self.route(event.route_id)
                        statements = (
                            self._delivery_statements(key, notice)
                            if selected == self.default_route
                            else self._delivery_statements(key, notice, route=selected)
                        )
                        for sql, values in statements:
                            self.db.execute(sql, values)
            for run_id, started, instance, route_id in self.db.execute(
                "SELECT id,started_at,origin_instance,route_id FROM runs "
                f"WHERE status='running'{where}",
                context_values,
            ).fetchall():
                self.db.execute(
                    "UPDATE runs SET status='failed',ended_at=? WHERE id=?",
                    (max(stamp, started), run_id),
                )
                self.db.execute(
                    "UPDATE outbox SET status='obsolete' WHERE channel_instance=? "
                    "AND route_id=? AND group_key GLOB ? AND status='pending'",
                    (instance, route_id, f"run:{run_id}:progress:*"),
                )
            return len(rows)

    def get_timer(self, timer_id: int) -> TimerRow | None:
        _positive(timer_id)
        row = self.db.execute(
            f"SELECT {TIMER_COLUMNS} FROM timers WHERE id=?", (timer_id,)
        ).fetchone()
        return _timer(row) if row else None

    def timer_for_key(self, key: str) -> TimerRow | None:
        _text(key, 200)
        row = self.db.execute(
            f"SELECT {TIMER_COLUMNS} FROM timers WHERE idempotency_key=?", (key,)
        ).fetchone()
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
        route: Route | None = None,
    ) -> int | None:
        selected = route or self.default_route
        self.check_route(selected)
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
            "repeat,interval_minutes,local_time,zone,origin_instance,conversation_id,route_id) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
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
                selected.instance_id,
                selected.conversation_id,
                selected.route_id,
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
                f"SELECT {TIMER_COLUMNS} FROM timers WHERE status='pending' "
                "AND conversation_id=? AND due_at<=? "
                "ORDER BY due_at,id LIMIT ?",
                (DEFAULT_CONVERSATION, now_iso, limit),
            )
        ]

    def due_routed_timers(self, now_iso: str, *, limit: int = 128) -> list[TimerRow]:
        self._explicit()
        utc_stamp(now_iso)
        if type(limit) is not int or not 1 <= limit <= 128:
            raise ValueError("Invalid timer batch")
        return [
            _timer(row)
            for row in self.db.execute(
                f"SELECT {TIMER_COLUMNS} FROM timers WHERE status='pending' AND due_at<=? "
                "ORDER BY due_at,id LIMIT ?",
                (now_iso, limit),
            )
        ]

    def next_routed_timer_due(self) -> str | None:
        self._explicit()
        row = self.db.execute("SELECT MIN(due_at) FROM timers WHERE status='pending'").fetchone()
        return str(row[0]) if row and row[0] is not None else None

    def next_timer_due(self) -> str | None:
        row = self.db.execute(
            "SELECT MIN(due_at) FROM timers WHERE status='pending' AND conversation_id=?",
            (DEFAULT_CONVERSATION,),
        ).fetchone()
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

    def cancel_waiting_item(self, prefix: str, item_id: int, *, route: Route | None = None) -> bool:
        """Cancel future/unstarted work, never execution or externally attempted delivery."""
        _positive(item_id)
        if prefix not in {"t", "m", "r"}:
            raise ValueError("Invalid waiting namespace")
        if prefix == "r":
            return False
        selected = route or self.default_route
        self.check_route(selected)
        with self._atomic():
            if prefix == "t":
                result = self.db.execute(
                    "UPDATE timers SET status='cancelled' WHERE id=? AND status='pending' "
                    "AND conversation_id=?",
                    (item_id, selected.conversation_id),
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
            row = self.db.execute(
                "SELECT group_key FROM outbox WHERE id=? AND channel_instance=? AND route_id=?",
                (item_id, selected.instance_id, selected.route_id),
            ).fetchone()
            if row is None:
                return False
            statuses = {
                r[0]
                for r in self.db.execute(
                    "SELECT status FROM outbox WHERE channel_instance=? AND group_key=?",
                    (selected.instance_id, row[0]),
                )
            }
            if not statuses or not statuses <= {"pending", "failed"}:
                return False
            return (
                self.db.execute(
                    "UPDATE outbox SET status='cancelled' WHERE channel_instance=? AND group_key=? "
                    "AND status IN ('pending','failed')",
                    (selected.instance_id, row[0]),
                ).rowcount
                > 0
            )

    @property
    def patrol_session(self) -> str | None:
        return self.native_route(self.default_route, "isolated")

    def remember_patrol_session(self, native_id: str) -> None:
        if not isinstance(native_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", native_id):
            raise ValueError("Invalid native session identifier")
        self.set_native_route(self.default_route, "isolated", native_id)
