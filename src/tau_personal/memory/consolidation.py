"""Durable source admission and auxiliary job ledger. No dialogue body or provider."""

import json
import re
import sqlite3
from typing import TYPE_CHECKING
from uuid import uuid4

from .models import ConsolidationPlan, MemoryCode, MemoryFailure, TurnRecord, nonnegative, text

if TYPE_CHECKING:
    from .service import MemoryService


class ConsolidationStore:
    def __init__(self, service: "MemoryService") -> None:
        self._service = service

    def admit_turn(self, session_id: str, prior_leaf: str | None, original: str) -> str:
        from .service import _hash

        key = uuid4().hex
        with self._service._db.transaction() as conn:
            if (
                conn.execute(
                    "SELECT 1 FROM consolidation_state WHERE session_id=?", (session_id,)
                ).fetchone()
                is None
            ):
                raise MemoryFailure(MemoryCode.INVALID)
            conn.execute(
                "INSERT INTO consolidation_turns(key,session_id,prior_leaf,input_hash,status) "
                "VALUES(?,?,?,?,'admitted')",
                (key, text(session_id, 256), prior_leaf, _hash(original)),
            )
        return key

    def strip_recall(self, session_id: str, entry_id: str, value: str) -> tuple[str, str]:
        """Strip only our hash-verified, single-use prefix; never a greedy tag regex."""
        from .service import _hash

        match = re.match(r'<recalled_memory id="([0-9a-f]{32})">\n', value)
        if not match or "</recalled_memory>\n\n" not in value:
            return value, ""
        end = value.index("</recalled_memory>\n\n") + len("</recalled_memory>\n\n")
        prefix, original = value[:end], value[end:]
        with self._service._db.transaction() as conn:
            row = conn.execute(
                "SELECT * FROM recall_contexts WHERE key=? AND session_id=?", (match[1], session_id)
            ).fetchone()
            if (
                row is None
                or row["prefix_hash"] != _hash(prefix)
                or row["input_hash"] != _hash(original)
                or row["native_entry_id"] not in {None, entry_id}
            ):
                return value, ""
            conn.execute(
                "UPDATE recall_contexts SET native_entry_id=?,status='bound' WHERE key=?",
                (entry_id, match[1]),
            )
            return original, prefix

    def complete_turn(
        self, key: str, original: str, entry_ids: tuple[str, ...], digest: str, happened_at: str
    ) -> bool:
        from .service import _day, _hash

        self._service._entries("validation", entry_ids)
        with self._service._db.transaction() as conn:
            row = conn.execute("SELECT * FROM consolidation_turns WHERE key=?", (key,)).fetchone()
            if row is None or row["status"] != "admitted" or row["input_hash"] != _hash(original):
                return False
            conn.execute(
                "UPDATE consolidation_turns SET status='complete',entry_ids=?,digest=?,"
                "happened_at=? WHERE key=?",
                (json.dumps(entry_ids), text(digest, 64), _day(happened_at), key),
            )
            return True

    def admitted(self, session_id: str) -> tuple[tuple[str, str | None], ...]:
        with self._service._db.transaction(write=False) as conn:
            return tuple(
                (row[0], row[1])
                for row in conn.execute(
                    "SELECT key,prior_leaf FROM consolidation_turns WHERE session_id=? "
                    "AND status='admitted' ORDER BY seq",
                    (session_id,),
                )
            )

    def exclude_turn(self, key: str) -> None:
        with self._service._db.transaction() as conn:
            conn.execute(
                "UPDATE consolidation_turns SET status='incomplete' "
                "WHERE key=? AND status='admitted'",
                (key,),
            )

    def plan(
        self, session_id: str, active_ids: frozenset[str], *, force: bool = False, limit: int = 4
    ) -> ConsolidationPlan | None:
        from .service import _revision

        if type(limit) is not int or not 1 <= limit <= 4:
            raise MemoryFailure(MemoryCode.INVALID)
        with self._service._db.transaction(write=False) as conn:
            checkpoint = conn.execute(
                "SELECT version FROM consolidation_state WHERE session_id=?", (session_id,)
            ).fetchone()
            if checkpoint is None:
                return None
            selected: list[TurnRecord] = []
            size = 0
            seen = 0
            full = False
            for row in conn.execute(
                "SELECT * FROM consolidation_turns WHERE session_id=? "
                "AND status='complete' ORDER BY seq",
                (session_id,),
            ):
                ids = tuple(json.loads(row["entry_ids"]))
                if not set(ids) <= active_ids:
                    continue
                placeholders = ",".join("?" for _ in ids)
                if conn.execute(
                    "SELECT 1 FROM consolidation_claims WHERE session_id=? AND entry_id IN ("
                    + placeholders
                    + ") LIMIT 1",
                    (session_id, *ids),
                ).fetchone():
                    raise MemoryFailure(MemoryCode.CONFLICT)
                seen += 1
                full = full or size + len(ids) > 256 or len(selected) >= limit
                if not full:
                    selected.append(
                        TurnRecord(row["key"], session_id, ids, row["digest"], row["happened_at"])
                    )
                    size += len(ids)
                if seen == 4 or force and len(selected) == limit:
                    break
            if not selected or not force and seen < 4:
                return None
            return ConsolidationPlan(
                session_id,
                tuple(selected),
                _revision(conn),
                checkpoint[0],
                self._service.config.scope.key,
            )

    def admit_job(self, plan: ConsolidationPlan, *, remote: bool = True) -> str:
        from .service import _revision

        key = uuid4().hex
        if plan.scope_key != self._service.config.scope.key:
            raise MemoryFailure(MemoryCode.SCOPE_MISMATCH)
        self._service._entries(plan.session_id, plan.entry_ids)
        if type(remote) is not bool or not 1 <= len(plan.turns) <= 4:
            raise MemoryFailure(MemoryCode.INVALID)
        with self._service._db.transaction() as conn:
            checkpoint = conn.execute(
                "SELECT version FROM consolidation_state WHERE session_id=?", (plan.session_id,)
            ).fetchone()
            if (
                _revision(conn) != plan.revision
                or checkpoint is None
                or checkpoint[0] != plan.checkpoint_version
            ):
                raise MemoryFailure(MemoryCode.CONFLICT)
            for turn in plan.turns:
                row = conn.execute(
                    "SELECT * FROM consolidation_turns WHERE key=? AND status='complete'",
                    (turn.key,),
                ).fetchone()
                if (
                    row is None
                    or tuple(json.loads(row["entry_ids"])) != turn.entry_ids
                    or row["digest"] != turn.digest
                    or row["session_id"] != plan.session_id
                ):
                    raise MemoryFailure(MemoryCode.CONFLICT)
            placeholders = ",".join("?" for _ in plan.entry_ids)
            for table in ("consolidation_claims", "processed_entries"):
                if conn.execute(
                    "SELECT 1 FROM "
                    + table
                    + " WHERE session_id=? AND entry_id IN ("
                    + placeholders
                    + ") LIMIT 1",
                    (plan.session_id, *plan.entry_ids),
                ).fetchone():
                    raise MemoryFailure(MemoryCode.CONFLICT)
            conn.execute(
                "INSERT INTO consolidation_jobs VALUES(?,?,?,?,?,?,'started',NULL,NULL,?)",
                (
                    key,
                    plan.session_id,
                    json.dumps(plan.entry_ids),
                    json.dumps([turn.key for turn in plan.turns]),
                    plan.revision,
                    plan.checkpoint_version,
                    int(remote),
                ),
            )
            conn.executemany(
                "INSERT INTO consolidation_claims VALUES(?,?,?)",
                [(plan.session_id, entry, key) for entry in plan.entry_ids],
            )
        return key

    def finish_job(
        self,
        key: str,
        status: str,
        input_tokens: int | None = None,
        output_tokens: int | None = None,
    ) -> None:
        if status not in {"failed", "invalid", "cancelled", "timeout", "conflict"}:
            raise MemoryFailure(MemoryCode.INVALID)
        for value in (input_tokens, output_tokens):
            if value is not None:
                nonnegative(value)
        with self._service._db.transaction() as conn:
            conn.execute(
                "UPDATE consolidation_jobs SET status=?,input_tokens=?,output_tokens=? "
                "WHERE key=? AND status='started'",
                (status, input_tokens, output_tokens, key),
            )


def validate_job(
    conn: sqlite3.Connection,
    key: str,
    session_id: str,
    ids: tuple[str, ...],
    revision: int,
    checkpoint_version: int,
) -> None:
    row = conn.execute("SELECT * FROM consolidation_jobs WHERE key=?", (key,)).fetchone()
    if (
        row is None
        or row["status"] not in {"started", "done"}
        or row["session_id"] != session_id
        or tuple(json.loads(row["entry_ids"])) != ids
        or row["revision"] != revision
        or row["checkpoint_version"] != checkpoint_version
    ):
        raise MemoryFailure(MemoryCode.CONFLICT)


def complete_job(conn: sqlite3.Connection, key: str, usage: tuple[int | None, int | None]) -> None:
    row = conn.execute("SELECT turn_keys FROM consolidation_jobs WHERE key=?", (key,)).fetchone()
    conn.execute(
        "UPDATE consolidation_jobs SET status='done',input_tokens=?,output_tokens=? WHERE key=?",
        (*usage, key),
    )
    conn.executemany(
        "UPDATE consolidation_turns SET status='processed' WHERE key=?",
        [(item,) for item in json.loads(row[0])],
    )
