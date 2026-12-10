"""Sole platform DB owner with explicit delivery encoding; Native owns Agent history."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Literal

from tau_personal.alwayson.events import AlwaysOnStore
from tau_personal.alwayson.models import BindingMismatch, Delivery, LegacyBinding
from tau_personal.alwayson.ports import DeliveryEncoder


class PlatformStore(AlwaysOnStore):
    """One process/connection owner; SQLite transactions precede external effects."""

    def __init__(
        self, path: Path, *, binding: LegacyBinding, encode_delivery: DeliveryEncoder
    ) -> None:
        self._encode_delivery = encode_delivery
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.db = sqlite3.connect(path, isolation_level=None)
        try:
            self.db.executescript("""
                PRAGMA synchronous=FULL;
                CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY,value TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS requests(
                    id INTEGER PRIMARY KEY,digest TEXT NOT NULL,
                    kind TEXT NOT NULL,status TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS session_numbers(
                    number INTEGER PRIMARY KEY AUTOINCREMENT,
                    native_id TEXT NOT NULL UNIQUE);
                CREATE TABLE IF NOT EXISTS outbox(
                    id INTEGER PRIMARY KEY,group_key TEXT NOT NULL,part INTEGER NOT NULL,
                    text TEXT NOT NULL,status TEXT NOT NULL DEFAULT 'pending',
                    attempts INTEGER NOT NULL DEFAULT 0,not_before REAL NOT NULL DEFAULT 0,
                    UNIQUE(group_key,part));
            """)
            encoded = json.dumps([1, *binding], separators=(",", ":"))
            row = self.db.execute("SELECT value FROM meta WHERE key='binding'").fetchone()
            if row is not None and row[0] != encoded:
                raise self._binding_failure()
            if row is None:
                self.db.execute("INSERT INTO meta VALUES('binding',?)", (encoded,))
            self._initialize_alwayson()
        except BaseException:
            if self.db.in_transaction:
                self.db.execute("ROLLBACK")
            self.db.close()
            raise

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
        row = self.db.execute("SELECT value FROM meta WHERE key='offset'").fetchone()
        return 0 if row is None else int(row[0])

    def advance(self, update_id: int) -> None:
        offset = max(self.offset, update_id + 1)
        self.db.execute("INSERT OR REPLACE INTO meta VALUES('offset',?)", (str(offset),))

    def claim(
        self, message_id: int, kind: str, text: str
    ) -> Literal["new", "duplicate", "conflict"]:
        digest = hashlib.sha256((kind + "\0" + text).encode()).hexdigest()
        row = self.db.execute("SELECT digest FROM requests WHERE id=?", (message_id,)).fetchone()
        if row:
            return "duplicate" if row[0] == digest else "conflict"
        if self.db.execute(
            "SELECT 1 FROM events WHERE source='telegram' AND external_id=?",
            (f"telegram:{message_id}",),
        ).fetchone():
            return "duplicate"
        self.db.execute("INSERT INTO requests VALUES(?,?,?,'accepted')", (message_id, digest, kind))
        return "new"

    def admit_event(
        self, message_id: int, kind: str, text: str, received_at: str, *, capacity: int = 8
    ) -> bool:
        """One transaction reserves global message dedup and either an event or rejection."""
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
            elif self.event_backlog() >= capacity:
                rejection = "等待队列已满；本次未执行。"
            elif self.counts()[0] >= 32:
                rejection = "发送积压；本次未执行，请稍后使用新的消息重试。"
            if rejection:
                self.db.execute("UPDATE requests SET status='rejected' WHERE id=?", (message_id,))
                for sql, values in self._delivery_statements(f"{message_id}:final", rejection):
                    self.db.execute(sql, values)
                return False
            # This row is a digest-only ledger, NOT a second execution owner.
            self.db.execute("UPDATE requests SET status='event' WHERE id=?", (message_id,))
            ident = self.insert_event(
                "telegram", f"telegram:{message_id}", "main", kind, {"text": text}, received_at
            )
            if ident is None:
                raise self._storage_failure()
            return True

    def session_numbers(self, native_ids: list[str]) -> dict[str, int]:
        self._transaction(
            [
                (
                    "INSERT INTO session_numbers(native_id) SELECT ? WHERE NOT EXISTS "
                    "(SELECT 1 FROM session_numbers WHERE native_id=?)",
                    (native_id, native_id),
                )
                for native_id in native_ids
            ]
        )
        return {
            str(native_id): int(number)
            for native_id, number in self.db.execute("SELECT native_id,number FROM session_numbers")
        }

    def native_session(self, number: int) -> str | None:
        row = self.db.execute(
            "SELECT native_id FROM session_numbers WHERE number=?", (number,)
        ).fetchone()
        return str(row[0]) if row else None

    @property
    def current_session(self) -> str | None:
        row = self.db.execute("SELECT value FROM meta WHERE key='current_session'").fetchone()
        return str(row[0]) if row else None

    def remember_session(self, native_id: str) -> None:
        self._transaction(
            [
                (
                    "INSERT INTO session_numbers(native_id) SELECT ? WHERE NOT EXISTS "
                    "(SELECT 1 FROM session_numbers WHERE native_id=?)",
                    (native_id, native_id),
                ),
                ("INSERT OR REPLACE INTO meta VALUES('current_session',?)", (native_id,)),
            ]
        )

    def queue(self, key: str, text: str) -> None:
        self._transaction(self._delivery_statements(key, text))

    def _delivery_statements(self, key: str, text: str) -> list[tuple[str, tuple[object, ...]]]:
        return [
            ("INSERT OR IGNORE INTO outbox(group_key,part,text) VALUES(?,?,?)", (key, i, part))
            for i, part in enumerate(self._encode_delivery(text))
        ]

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
                    "UPDATE outbox SET status='obsolete' "
                    "WHERE group_key GLOB ? AND status='pending'",
                    (f"{message_id}:progress:*",),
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
                "UPDATE outbox SET status='obsolete' "
                "WHERE status='pending' AND group_key GLOB '*:progress:*'",
                (),
            ),
            ("UPDATE outbox SET status='uncertain' WHERE status='sending'", ()),
            (
                "UPDATE outbox SET status='failed' WHERE status='pending' AND group_key IN "
                "(SELECT group_key FROM outbox WHERE status='uncertain')",
                (),
            ),
        ]
        for mid, status, kind in unfinished:
            recovered = "not_run" if status == "accepted" else "interrupted"
            statements.append(("UPDATE requests SET status=? WHERE id=?", (recovered, mid)))
            statements.extend(
                self._delivery_statements(
                    f"{mid}:final",
                    (
                        "重启恢复：本地记忆操作未运行或结果未确认；可能已写库，请先查询，未自动重做，未调用模型。"
                        if kind == "memory"
                        else (
                            "重启恢复：本地查询/待办操作未运行或结果未确认；"
                            "未自动重新读取或取消，未调用模型。"
                        )
                        if kind in {"watch", "health", "waiting"}
                        else "重启恢复：请求未运行或执行结果未确认；未自动重新运行模型/工具。"
                    ),
                )
            )
        self._transaction(statements)

    def take(self, now: float) -> Delivery | None:
        row = self.db.execute(
            """SELECT id,group_key,text,attempts FROM outbox AS candidate
            WHERE status='pending' AND not_before<=? AND NOT EXISTS(
                SELECT 1 FROM outbox AS prior WHERE prior.group_key=candidate.group_key
                AND prior.part<candidate.part AND prior.status!='sent') ORDER BY id LIMIT 1""",
            (now,),
        ).fetchone()
        if row is None:
            return None
        self.db.execute(
            "UPDATE outbox SET status='sending',attempts=attempts+1 WHERE id=?", (row[0],)
        )
        return Delivery(int(row[0]), str(row[1]), str(row[2]), int(row[3]) + 1)

    def sent(self, delivery: Delivery) -> None:
        self.db.execute(
            "UPDATE outbox SET status='sent' WHERE id=? AND status='sending'", (delivery.id,)
        )

    def failed(self, delivery: Delivery, *, uncertain: bool) -> None:
        self._transaction(
            [
                (
                    "UPDATE outbox SET status=? WHERE id=?",
                    ("uncertain" if uncertain else "failed", delivery.id),
                ),
                (
                    "UPDATE outbox SET status='failed' WHERE group_key=? AND status='pending'",
                    (delivery.group,),
                ),
            ]
        )

    def retry(self, delivery: Delivery, due: float) -> None:
        if delivery.attempts >= 3:
            self.failed(delivery, uncertain=False)
        else:
            self.db.execute(
                "UPDATE outbox SET status='pending',not_before=? WHERE id=?", (due, delivery.id)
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
