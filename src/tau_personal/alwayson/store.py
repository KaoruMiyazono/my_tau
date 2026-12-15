"""Sole platform connection owner; legacy entry points are default-route only."""

from __future__ import annotations

import hashlib
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Literal

from tau_personal.alwayson.approval_guards import require_disabled_safe
from tau_personal.alwayson.events import AlwaysOnStore
from tau_personal.alwayson.models import BindingMismatch, Delivery, LegacyBinding, ServiceScope
from tau_personal.alwayson.ports import DeliveryEncoder
from tau_personal.alwayson.schema import DEFAULT_CONVERSATION, DEFAULT_INSTANCE, DEFAULT_ROUTE


class PlatformStore(AlwaysOnStore):
    def __init__(
        self,
        path: Path,
        *,
        binding: LegacyBinding,
        encode_delivery: DeliveryEncoder,
        scope: ServiceScope | None = None,
        adopt_legacy_scope: bool = False,
        approval_access: Literal["disabled", "inspect"] = "disabled",
    ) -> None:
        if (
            type(adopt_legacy_scope) is not bool
            or scope is not None
            and not isinstance(scope, ServiceScope)
        ):
            raise ValueError("Invalid explicit service scope")
        if approval_access not in {"disabled", "inspect"}:
            raise ValueError("Unsupported approval access")
        self._approval_access = approval_access
        self._legacy_binding, self._requested_scope = binding, scope
        self._adopt_legacy_scope = adopt_legacy_scope
        self._encoders = {DEFAULT_INSTANCE: encode_delivery}
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.db = sqlite3.connect(path, isolation_level=None)
        try:
            self.db.execute("PRAGMA synchronous=FULL")
            self.db.execute("PRAGMA foreign_keys=ON")
            self._initialize_alwayson()
            if approval_access == "disabled":
                require_disabled_safe(self.db)
        except BaseException as error:
            if self.db.in_transaction:
                self.db.execute("ROLLBACK")
            self.db.close()
            if isinstance(error, BindingMismatch):
                raise self._binding_failure() from None
            raise

    @property
    def approval_access(self) -> Literal["disabled", "inspect"]:
        return self._approval_access

    def _binding_failure(self) -> Exception:
        return BindingMismatch()

    def _storage_failure(self) -> Exception:
        return RuntimeError("Platform event admission did not insert")

    @contextmanager
    def _atomic(self) -> Iterator[None]:
        self.db.execute("BEGIN IMMEDIATE")
        try:
            yield
            self.db.execute("COMMIT")
        except BaseException:
            if self.db.in_transaction:
                self.db.execute("ROLLBACK")
            raise

    def _transaction(self, statements: list[tuple[str, tuple[object, ...]]]) -> None:
        with self._atomic():
            for sql, values in statements:
                self.db.execute(sql, values)

    @property
    def offset(self) -> int:
        return int(self.cursor(DEFAULT_INSTANCE)[0])

    def advance(self, update_id: int) -> None:
        with self._write():
            offset = max(self.offset, update_id + 1)
            self.db.execute("INSERT OR REPLACE INTO meta VALUES('offset',?)", (str(offset),))
            self.db.execute(
                "UPDATE source_cursors SET value=?,version=version+1 WHERE instance_id=?",
                (str(offset), DEFAULT_INSTANCE),
            )

    def claim(
        self, message_id: int, kind: str, text: str
    ) -> Literal["new", "duplicate", "conflict"]:
        digest = hashlib.sha256((kind + "\0" + text).encode()).hexdigest()
        with self._write():
            row = self.db.execute(
                "SELECT digest FROM ingress_receipts WHERE instance_id=? AND external_id=?",
                (DEFAULT_INSTANCE, str(message_id)),
            ).fetchone()
            if row:
                return "duplicate" if row[0] is None or row[0] == digest else "conflict"
            if self.db.execute(
                "SELECT 1 FROM events WHERE source='telegram' "
                "AND origin_instance=? AND external_id=?",
                (DEFAULT_INSTANCE, f"telegram:{message_id}"),
            ).fetchone():
                return "duplicate"
            self.db.execute(
                "INSERT INTO requests VALUES(?,?,?,'accepted')", (message_id, digest, kind)
            )
            return "new"

    def admit_event(
        self, message_id: int, kind: str, text: str, received_at: str, *, capacity: int = 8
    ) -> bool:
        if (
            kind not in {"prompt", "new", "compact", "resume"}
            or type(capacity) is not int
            or capacity < 1
        ):
            raise ValueError("Invalid event admission")
        with self._atomic():
            if self.claim(message_id, kind, text) != "new":
                return False
            rejection = None
            if (
                kind in {"new", "resume", "compact"}
                and self.db.execute(
                    "SELECT 1 FROM approval_slots WHERE conversation_id=?", (DEFAULT_CONVERSATION,)
                ).fetchone()
            ):
                rejection = "请先解决当前会话的主人审批；本次未切换或调用模型。"
            if rejection is None and (
                (kind == "prompt" and (not text.strip() or len(text) > 16000))
                or (
                    kind == "resume"
                    and not (
                        text.isascii() and text.isdecimal() and len(text) <= 9 and int(text) > 0
                    )
                )
                or (kind in {"new", "compact"} and bool(text))
            ):
                rejection = "参数无效或输入超过 16000 字符；本次未执行。"
            elif rejection is None and self.event_backlog() >= capacity:
                rejection = "等待队列已满；本次未执行。"
            elif rejection is None and self.counts()[0] >= 32:
                rejection = "发送积压；本次未执行，请稍后使用新的消息重试。"
            if rejection:
                self.db.execute("UPDATE requests SET status='rejected' WHERE id=?", (message_id,))
                for sql, values in self._delivery_statements(f"{message_id}:final", rejection):
                    self.db.execute(sql, values)
                return False
            self.db.execute("UPDATE requests SET status='event' WHERE id=?", (message_id,))
            ident = self.insert_event(
                "telegram", f"telegram:{message_id}", "main", kind, {"text": text}, received_at
            )
            if ident is None:
                raise self._storage_failure()
            self.db.execute(
                "UPDATE ingress_receipts SET event_id=? "
                "WHERE instance_id=? AND legacy_message_id=?",
                (ident, DEFAULT_INSTANCE, message_id),
            )
            return True

    def legacy_session_visible(self, native_id: str) -> bool:
        row = self.db.execute(
            "SELECT conversation_id FROM native_sessions WHERE native_id=?", (native_id,)
        ).fetchone()
        return row is None or row[0] == DEFAULT_CONVERSATION

    def session_numbers(self, native_ids: list[str]) -> dict[str, int]:
        statements: list[tuple[str, tuple[object, ...]]] = []
        for native_id in native_ids:
            if self.legacy_session_visible(native_id):
                statements.extend(
                    [
                        (
                            "INSERT INTO session_numbers(native_id) SELECT ? WHERE NOT EXISTS "
                            "(SELECT 1 FROM session_numbers WHERE native_id=?)",
                            (native_id, native_id),
                        ),
                        (
                            "INSERT OR IGNORE INTO native_sessions VALUES(?,?)",
                            (native_id, DEFAULT_CONVERSATION),
                        ),
                    ]
                )
        self._transaction(statements)
        return {
            str(native_id): int(number)
            for native_id, number in self.db.execute("SELECT native_id,number FROM session_numbers")
            if self.legacy_session_visible(str(native_id))
        }

    def native_session(self, number: int) -> str | None:
        row = self.db.execute(
            "SELECT native_id FROM session_numbers WHERE number=?", (number,)
        ).fetchone()
        return str(row[0]) if row and self.legacy_session_visible(str(row[0])) else None

    @property
    def current_session(self) -> str | None:
        return self.native_route(self.default_route, "main")

    def remember_session(self, native_id: str) -> None:
        with self._write():
            self.db.execute(
                "INSERT INTO session_numbers(native_id) SELECT ? WHERE NOT EXISTS "
                "(SELECT 1 FROM session_numbers WHERE native_id=?)",
                (native_id, native_id),
            )
            self.set_native_route(self.default_route, "main", native_id)

    def queue(self, key: str, text: str) -> None:
        self._transaction(self._delivery_statements(key, text))

    def started(self, message_id: int) -> None:
        result = self.db.execute(
            "UPDATE requests SET status='running' WHERE id=? AND status='accepted'", (message_id,)
        )
        if result.rowcount != 1:
            raise RuntimeError("Request is not admitted exactly once")

    def finish(self, message_id: int, status: str, reply: str) -> None:
        row = self.db.execute("SELECT status FROM requests WHERE id=?", (message_id,)).fetchone()
        if row is None or row[0] not in {"accepted", "running"}:
            raise RuntimeError("Request is not owned by this completion")
        self._transaction(
            [
                ("UPDATE requests SET status=? WHERE id=?", (status, message_id)),
                (
                    "UPDATE outbox SET status='obsolete' WHERE channel_instance=? "
                    "AND group_key GLOB ? AND status='pending'",
                    (DEFAULT_INSTANCE, f"{message_id}:progress:*"),
                ),
                *self._delivery_statements(f"{message_id}:final", reply),
            ]
        )

    def recover(self) -> None:
        unfinished = self.db.execute(
            "SELECT id,status,kind FROM requests WHERE status IN ('accepted','running')"
        ).fetchall()
        statements: list[tuple[str, tuple[object, ...]]] = [
            (
                "UPDATE outbox SET status='obsolete' WHERE status='pending' "
                "AND group_key GLOB '*:progress:*' AND channel_instance=?",
                (DEFAULT_INSTANCE,),
            ),
            ("UPDATE outbox SET status='uncertain' WHERE status='sending'", ()),
            (
                """UPDATE outbox SET status='failed' WHERE status='pending' AND EXISTS(
              SELECT 1 FROM outbox u WHERE u.channel_instance=outbox.channel_instance
              AND u.group_key=outbox.group_key AND u.status='uncertain')""",
                (),
            ),
        ]
        for mid, status, kind in unfinished:
            statements.append(
                (
                    "UPDATE requests SET status=? WHERE id=?",
                    ("not_run" if status == "accepted" else "interrupted", mid),
                )
            )
            statements.extend(
                self._delivery_statements(
                    f"{mid}:final",
                    (
                        "重启恢复：本地记忆操作未运行或结果未确认；可能已写库，请先查询，未自动重做，未调用模型。"
                        if kind == "memory"
                        else "重启恢复：本地 MCP 操作未运行或结果未确认；未自动重连，未调用模型。"
                        if kind == "mcp"
                        else (
                            "重启恢复：本地会话统计未运行或结果未确认；未自动重新读取，未调用模型。"
                        )
                        if kind == "usage"
                        else (
                            "重启恢复：本地查询/待办操作未运行或结果未确认；"
                            "未自动重新读取或取消，未调用模型。"
                        )
                        if kind == "waiting"
                        else "重启恢复：请求未运行或执行结果未确认；未自动重新运行模型/工具。"
                    ),
                )
            )
        self._transaction(statements)

    def take(self, now: float) -> Delivery | None:
        return self.take_routed(DEFAULT_INSTANCE, now, route_id=DEFAULT_ROUTE)

    def _check_delivery(self, delivery: Delivery) -> None:
        if delivery.scope_id != self.default_route.scope_id:
            raise self._binding_failure()
        if delivery.route_id != DEFAULT_ROUTE or delivery.channel_instance != DEFAULT_INSTANCE:
            self._explicit()

    def sent(self, delivery: Delivery) -> None:
        self._check_delivery(delivery)
        self.db.execute(
            "UPDATE outbox SET status='sent' WHERE id=? AND status='sending' "
            "AND channel_instance=? AND route_id=?",
            (delivery.id, delivery.channel_instance, delivery.route_id),
        )

    def failed(self, delivery: Delivery, *, uncertain: bool) -> None:
        self._check_delivery(delivery)
        self._transaction(
            [
                (
                    "UPDATE outbox SET status=? WHERE id=? AND channel_instance=? AND route_id=?",
                    (
                        "uncertain" if uncertain else "failed",
                        delivery.id,
                        delivery.channel_instance,
                        delivery.route_id,
                    ),
                ),
                (
                    "UPDATE outbox SET status='failed' WHERE channel_instance=? "
                    "AND group_key=? AND status='pending'",
                    (delivery.channel_instance, delivery.group),
                ),
            ]
        )

    def retry(self, delivery: Delivery, due: float) -> None:
        self._check_delivery(delivery)
        if delivery.attempts >= 3:
            self.failed(delivery, uncertain=False)
        else:
            self.db.execute(
                "UPDATE outbox SET status='pending',not_before=? WHERE id=? "
                "AND channel_instance=? AND route_id=?",
                (due, delivery.id, delivery.channel_instance, delivery.route_id),
            )

    def counts(self) -> tuple[int, int]:
        pending = self.db.execute(
            "SELECT COUNT(*) FROM outbox WHERE status IN ('pending','sending')"
        ).fetchone()[0]
        failed = self.db.execute(
            "SELECT COUNT(*) FROM outbox WHERE status IN ('failed','uncertain')"
        ).fetchone()[0]
        return int(pending), int(failed)

    def aclose(self) -> None:
        self.db.close()
