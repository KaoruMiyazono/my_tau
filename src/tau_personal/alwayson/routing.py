"""V2 storage-only SDK routes/receipts. No Source, Sender or identity authentication."""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from collections.abc import Iterator
from contextlib import AbstractContextManager, contextmanager
from datetime import UTC, datetime
from typing import Literal
from uuid import uuid4

from tau_personal.alwayson.approval_guards import observe_clock
from tau_personal.alwayson.models import BindingMismatch, Delivery, Route, ServiceScope
from tau_personal.alwayson.ports import DeliveryEncoder
from tau_personal.alwayson.schema import DEFAULT_CONVERSATION, DEFAULT_INSTANCE, DEFAULT_ROUTE


class RoutingStore:
    db: sqlite3.Connection
    _requested_scope: ServiceScope | None
    _encoders: dict[str, DeliveryEncoder]

    def _atomic(self) -> AbstractContextManager[None]:
        raise NotImplementedError

    @contextmanager
    def _write(self) -> Iterator[None]:
        if self.db.in_transaction:
            yield
        else:
            with self._atomic():
                yield

    def _explicit(self) -> None:
        if self._requested_scope is None:
            raise BindingMismatch()

    @property
    def default_route(self) -> Route:
        return self.route(DEFAULT_ROUTE)

    def route(self, route_id: str) -> Route:
        row = self.db.execute(
            """SELECT r.instance_id,r.conversation_id,r.id,s.version,r.version,s.id
          FROM reply_routes r JOIN channel_bindings c ON c.id=r.instance_id
          JOIN service_scope s ON s.id=c.scope_id WHERE r.id=?""",
            (route_id,),
        ).fetchone()
        if row is None:
            raise ValueError("Unknown platform route")
        if row[0] != DEFAULT_INSTANCE or row[2] != DEFAULT_ROUTE:
            self._explicit()
        return Route(str(row[0]), str(row[1]), str(row[2]), int(row[3]), int(row[4]), str(row[5]))

    def check_route(self, route: Route) -> None:
        if self.route(route.route_id) != route:
            raise BindingMismatch()

    def register_instance(
        self,
        instance_id: str,
        kind: Literal["telegram", "web"],
        binding_ref: str,
        *,
        encode_delivery: DeliveryEncoder,
    ) -> None:
        self._explicit()
        if (
            not re.fullmatch(r"(?:telegram|web):[a-z][a-z0-9_-]{0,31}", instance_id)
            or instance_id.partition(":")[0] != kind
            or not binding_ref
            or len(binding_ref) > 2000
            or "\x00" in binding_ref
        ):
            raise ValueError("Invalid channel registration")
        digest = hashlib.sha256(binding_ref.encode()).hexdigest()
        with self._write():
            row = self.db.execute(
                "SELECT kind,binding_hash FROM channel_bindings WHERE id=?", (instance_id,)
            ).fetchone()
            if row is not None and row != (kind, digest):
                raise BindingMismatch()
            if row is None:
                scope_id = self.db.execute("SELECT id FROM service_scope").fetchone()[0]
                self.db.execute(
                    "INSERT INTO channel_bindings(id,scope_id,kind,binding_hash) VALUES(?,?,?,?)",
                    (instance_id, scope_id, kind, digest),
                )
                self.db.execute(
                    "INSERT INTO source_cursors(instance_id,value) VALUES(?,'')", (instance_id,)
                )
        self._encoders[instance_id] = encode_delivery

    def conversation(self, instance_id: str, peer_ref: str, target_ref: str) -> Route:
        self._explicit()
        if not all(
            isinstance(v, str) and v.strip() and len(v) <= 2000 and "\x00" not in v
            for v in (peer_ref, target_ref)
        ):
            raise ValueError("Invalid conversation binding")
        with self._write():
            if not self.db.execute(
                "SELECT 1 FROM channel_bindings WHERE id=?", (instance_id,)
            ).fetchone():
                raise ValueError("Unknown channel registration")
            existing = self.db.execute(
                """SELECT r.id,r.target_ref FROM conversations c JOIN reply_routes r
              ON r.conversation_id=c.id WHERE c.instance_id=? AND c.peer_ref=?""",
                (instance_id, peer_ref),
            ).fetchone()
            if existing:
                if existing[1] != target_ref:
                    raise BindingMismatch()  # never retarget old pending notifications
                return self.route(str(existing[0]))
            cid, rid = uuid4().hex, uuid4().hex
            self.db.execute("INSERT INTO conversations VALUES(?,?,?)", (cid, instance_id, peer_ref))
            self.db.execute(
                "INSERT INTO reply_routes(id,instance_id,conversation_id,target_ref) "
                "VALUES(?,?,?,?)",
                (rid, instance_id, cid, target_ref),
            )
            for mode in ("main", "isolated"):
                self.db.execute(
                    "INSERT INTO native_routes(conversation_id,mode) VALUES(?,?)", (cid, mode)
                )
            return self.route(rid)

    def cursor(self, instance_id: str) -> tuple[str, int]:
        if instance_id != DEFAULT_INSTANCE:
            self._explicit()
        row = self.db.execute(
            "SELECT value,version FROM source_cursors WHERE instance_id=?", (instance_id,)
        ).fetchone()
        if row is None:
            raise ValueError("Unknown cursor")
        return str(row[0]), int(row[1])

    def advance_cursor(self, instance_id: str, value: str, *, expected_version: int) -> bool:
        self._explicit()
        if (
            instance_id == DEFAULT_INSTANCE
            or not isinstance(value, str)
            or len(value) > 4000
            or "\x00" in value
        ):
            raise ValueError("Invalid source cursor update")
        return (
            self.db.execute(
                "UPDATE source_cursors SET value=?,version=version+1 "
                "WHERE instance_id=? AND version=?",
                (value, instance_id, expected_version),
            ).rowcount
            == 1
        )

    def native_route(self, route: Route, mode: Literal["main", "isolated"]) -> str | None:
        self.check_route(route)
        row = self.db.execute(
            "SELECT native_id FROM native_routes WHERE conversation_id=? AND mode=?",
            (route.conversation_id, mode),
        ).fetchone()
        return str(row[0]) if row is not None and row[0] is not None else None

    def set_native_route(
        self, route: Route, mode: Literal["main", "isolated"], native_id: str
    ) -> None:
        self.check_route(route)
        if mode not in {"main", "isolated"} or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", native_id):
            raise ValueError("Invalid native route")
        with self._write():
            if self.db.execute(
                "SELECT 1 FROM native_sessions WHERE native_id=? AND conversation_id!=?",
                (native_id, route.conversation_id),
            ).fetchone():
                raise BindingMismatch()
            self.db.execute(
                "INSERT OR IGNORE INTO native_sessions VALUES(?,?)",
                (native_id, route.conversation_id),
            )
            self.db.execute(
                """INSERT INTO native_routes(conversation_id,mode,native_id) VALUES(?,?,?)
              ON CONFLICT(conversation_id,mode) DO UPDATE
              SET native_id=excluded.native_id,version=version+1
              WHERE native_id IS NOT excluded.native_id""",
                (route.conversation_id, mode, native_id),
            )
            if route.conversation_id == DEFAULT_CONVERSATION:
                key = "current_session" if mode == "main" else "patrol_session"
                self.db.execute("INSERT OR REPLACE INTO meta VALUES(?,?)", (key, native_id))

    def claim_ingress(
        self, route: Route, external_id: str, operation: str, text: str
    ) -> Literal["new", "duplicate", "conflict"]:
        self.check_route(route)
        if (
            not external_id
            or len(external_id) > 200
            or "\x00" in external_id
            or not operation
            or len(operation) > 100
            or len(text) > 16000
        ):
            raise ValueError("Invalid ingress reference")
        if route == self.default_route and re.fullmatch(r"[1-9][0-9]{0,18}", external_id):
            return self.claim(int(external_id), operation, text)
        self._explicit()
        digest = hashlib.sha256(
            json.dumps(
                [2, route.conversation_id, route.route_id, operation, text],
                ensure_ascii=False,
                separators=(",", ":"),
            ).encode()
        ).hexdigest()
        with self._write():
            row = self.db.execute(
                "SELECT digest FROM ingress_receipts WHERE instance_id=? AND external_id=?",
                (route.instance_id, external_id),
            ).fetchone()
            if row is not None:
                return "duplicate" if row[0] is None or row[0] == digest else "conflict"
            event = self.db.execute(
                "SELECT kind,conversation_id,route_id FROM events "
                "WHERE origin_instance=? AND external_id=? AND source IN ('telegram','web')",
                (route.instance_id, external_id),
            ).fetchone()
            if event is not None:
                return (
                    "duplicate"
                    if event == (operation, route.conversation_id, route.route_id)
                    else "conflict"
                )
            self.db.execute(
                "INSERT INTO ingress_receipts(instance_id,external_id,digest,digest_version,"
                "operation,status) VALUES(?,?,?,2,?,'accepted')",
                (route.instance_id, external_id, digest, operation),
            )
            return "new"

    def claim(
        self, message_id: int, kind: str, text: str
    ) -> Literal["new", "duplicate", "conflict"]:
        raise NotImplementedError

    def admit_event(
        self, message_id: int, kind: str, text: str, received_at: str, *, capacity: int = 8
    ) -> bool:
        raise NotImplementedError

    def queue_routed(self, route: Route, key: str, text: str) -> None:
        self.check_route(route)
        with self._write():
            for sql, values in self._delivery_statements(key, text, route=route):
                self.db.execute(sql, values)

    def _delivery_statements(
        self, key: str, text: str, *, route: Route | None = None
    ) -> list[tuple[str, tuple[object, ...]]]:
        selected = route or self.default_route
        self.check_route(selected)
        encoder = self._encoders.get(selected.instance_id)
        if encoder is None:
            raise ValueError("No delivery encoder registered")
        existing = self.db.execute(
            "SELECT DISTINCT route_id FROM outbox WHERE channel_instance=? AND group_key=?",
            (selected.instance_id, key),
        ).fetchall()
        if any(row[0] != selected.route_id for row in existing):
            raise BindingMismatch()
        return [
            (
                "INSERT OR IGNORE INTO outbox(group_key,part,text,channel_instance,route_id) "
                "VALUES(?,?,?,?,?)",
                (key, i, part, selected.instance_id, selected.route_id),
            )
            for i, part in enumerate(encoder(text))
        ]

    def take_routed(
        self, instance_id: str, now: float, *, route_id: str | None = None
    ) -> Delivery | None:
        if instance_id != DEFAULT_INSTANCE or route_id != DEFAULT_ROUTE:
            self._explicit()
        with self._write():
            approval_now = datetime.fromtimestamp(now, UTC).isoformat(timespec="microseconds")
            if self.db.execute("SELECT 1 FROM meta WHERE key='approval_clock'").fetchone():
                approval_now = observe_clock(self.db, approval_now)
            row = self.db.execute(
                """SELECT id,group_key,text,attempts,channel_instance,route_id
             FROM outbox AS candidate WHERE channel_instance=? AND (? IS NULL OR route_id=?)
             AND status='pending' AND not_before<=?
             AND ((group_key NOT GLOB 'approval:*:request'
                   AND group_key NOT GLOB 'approval:*:remind')
             OR EXISTS(
               SELECT 1 FROM approval_requests a JOIN runs r ON r.id=a.run_id
               WHERE candidate.group_key IN ('approval:'||a.run_id||':request',
                                            'approval:'||a.run_id||':remind')
               AND candidate.channel_instance=r.origin_instance AND candidate.route_id=r.route_id
               AND a.ready_at IS NOT NULL AND r.status='parked' AND a.expires_at>?)
             ) AND NOT EXISTS(
             SELECT 1 FROM outbox AS prior WHERE prior.channel_instance=candidate.channel_instance
             AND prior.group_key=candidate.group_key AND prior.part<candidate.part
             AND prior.status!='sent')
             ORDER BY id LIMIT 1""",
                (
                    instance_id,
                    route_id,
                    route_id,
                    now,
                    approval_now,
                ),
            ).fetchone()
            if row is None:
                return None
            self.db.execute(
                "UPDATE outbox SET status='sending',attempts=attempts+1 "
                "WHERE id=? AND status='pending'",
                (row[0],),
            )
            return Delivery(
                int(row[0]),
                str(row[1]),
                str(row[2]),
                int(row[3]) + 1,
                str(row[4]),
                str(row[5]),
                self.default_route.scope_id,
            )
