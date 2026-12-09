"""Channel-neutral automatic-read policy, durable metadata, no model/UI dependencies."""

import json
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from .models import MemoryCode, MemoryFailure, RecallHits, RecallPolicy, positive, text
from .privacy import sensitive
from .search import _fts_query, candidates, policy_predicate

if TYPE_CHECKING:
    from .service import MemoryService


class RecallStore:
    def __init__(self, service: "MemoryService") -> None:
        self._service = service

    def policies(self) -> tuple[RecallPolicy, ...]:
        with self._service._db.transaction(write=False) as conn:
            return tuple(
                RecallPolicy(
                    row["kind"],
                    row["item_id"],
                    row["version"],
                    row["category"],
                    bool(row["allowed"]),
                )
                for row in conn.execute("SELECT * FROM auto_policy ORDER BY kind,item_id LIMIT 200")
            )

    def has_eligible(self) -> bool:
        with self._service._db.transaction(write=False) as conn:
            for episode in (False, True):
                table = "episodes" if episode else "facts"
                if conn.execute(
                    f"SELECT 1 FROM {table} f WHERE " + policy_predicate(episode) + " LIMIT 1"
                ).fetchone():
                    return True
            return False

    def search(self, query: str, *, facts_limit: int = 4, episodes_limit: int = 3) -> RecallHits:
        from .service import _episode, _fact, _revision

        with self._service._db.transaction(write=False) as conn:
            if not _fts_query(query):
                return RecallHits(_revision(conn), (), ())
            fact_sql, fact_params = candidates(
                query, episode=False, top_k=facts_limit, automatic=True
            )
            episode_sql, episode_params = candidates(
                query, episode=True, top_k=episodes_limit, automatic=True
            )
            facts = tuple(_fact(row) for row in conn.execute(fact_sql, fact_params))
            episodes = tuple(_episode(row) for row in conn.execute(episode_sql, episode_params))
            return RecallHits(
                _revision(conn),
                tuple(item for item in facts if not sensitive(item.subject + " " + item.content)),
                tuple(item for item in episodes if not sensitive(item.summary)),
            )

    def prepare(
        self, key: str, session_id: str, original: str, prefix: str, hits: RecallHits
    ) -> bool:
        from .service import _hash, _revision

        with self._service._db.transaction() as conn:
            if _revision(conn) != hits.revision:
                return False
            # A DTO from another scope (even with the same revision/row IDs)
            # must not be accepted as this workspace's authorized snapshot.
            for fact in hits.facts:
                row = conn.execute(
                    "SELECT f.* FROM facts f WHERE f.id=? AND " + policy_predicate(False),
                    (fact.id,),
                ).fetchone()
                if row is None or (row["version"], row["subject"], row["content"]) != (
                    fact.version,
                    fact.subject,
                    fact.content,
                ):
                    return False
            for episode in hits.episodes:
                row = conn.execute(
                    "SELECT f.* FROM episodes f WHERE f.id=? AND " + policy_predicate(True),
                    (episode.id,),
                ).fetchone()
                if row is None or (row["happened_at"], row["summary"]) != (
                    episode.happened_at,
                    episode.summary,
                ):
                    return False
            items = [
                {"kind": "fact", "id": item.id, "version": item.version} for item in hits.facts
            ] + [{"kind": "episode", "id": item.id, "version": 1} for item in hits.episodes]
            conn.execute(
                "INSERT INTO recall_contexts(key,session_id,input_hash,prefix_hash,items) "
                "VALUES(?,?,?,?,?)",
                (
                    text(key, 64),
                    text(session_id, 256),
                    _hash(original),
                    _hash(prefix),
                    json.dumps(items),
                ),
            )
            return True

    def begin_gate(self, session_id: str) -> int:
        with self._service._db.transaction() as conn:
            cursor = conn.execute(
                "INSERT INTO gate_calls(session_id,status,created_at) VALUES(?,'started',?)",
                (text(session_id, 256), datetime.now(UTC).isoformat()),
            )
            return int(cursor.lastrowid or 0)

    def finish_gate(
        self,
        id: int,
        status: str,
        input_tokens: int | None = None,
        output_tokens: int | None = None,
    ) -> None:
        positive(id)
        if status not in {"retrieve", "skip", "invalid", "error", "timeout", "cancelled"}:
            raise MemoryFailure(MemoryCode.INVALID)
        for value in (input_tokens, output_tokens):
            if value is not None and (type(value) is not int or not 0 <= value <= 2**63 - 1):
                raise MemoryFailure(MemoryCode.INVALID)
        with self._service._db.transaction() as conn:
            cursor = conn.execute(
                "UPDATE gate_calls SET status=?,input_tokens=?,output_tokens=? "
                "WHERE id=? AND status='started'",
                (status, input_tokens, output_tokens, id),
            )
            if cursor.rowcount != 1:
                raise MemoryFailure(MemoryCode.CONFLICT)
