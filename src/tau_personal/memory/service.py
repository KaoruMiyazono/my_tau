"""Structured synchronous service shared by Extension/Telegram/future Web adapters.

Callers own authorization. Async adapters must offload AND drain calls on cancellation.
No dialogue bodies, credentials, providers, or channel identities live in this layer.
"""

import hashlib
import json
import os
import sqlite3
import tempfile
from contextlib import suppress
from dataclasses import asdict
from datetime import UTC, date, datetime
from typing import Literal, Protocol, runtime_checkable

from . import governance
from .config import MemoryConfig
from .consolidation import ConsolidationStore, complete_job, validate_job
from .db import MemoryDatabase
from .models import (
    BatchResult,
    Checkpoint,
    Episode,
    EpisodeInput,
    Fact,
    FactInput,
    MemoryCode,
    MemoryFailure,
    MemoryStats,
    Mutation,
    MutationResult,
    Rule,
    RuleProposal,
    nonnegative,
    positive,
    text,
)
from .recall import RecallStore
from .search import _fts_query, candidates


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="microseconds")


def _hash(values: object) -> str:
    return hashlib.sha256(
        json.dumps(values, ensure_ascii=True, separators=(",", ":")).encode()
    ).hexdigest()


def _fact(row: sqlite3.Row) -> Fact:
    return Fact(
        *(
            row[key]
            for key in ("id", "subject", "content", "source", "version", "created_at", "updated_at")
        )
    )


def _episode(row: sqlite3.Row) -> Episode:
    return Episode(*(row[key] for key in ("id", "happened_at", "summary", "source", "created_at")))


def _checkpoint(row: sqlite3.Row) -> Checkpoint:
    return Checkpoint(
        *(row[key] for key in ("session_id", "boundary_entry_id", "last_entry_id", "version"))
    )


def _revision(conn: sqlite3.Connection) -> int:
    return int(conn.execute("SELECT revision FROM state WHERE id=1").fetchone()[0])


def _bump(conn: sqlite3.Connection) -> int:
    conn.execute("UPDATE state SET revision=revision+1 WHERE id=1")
    return _revision(conn)


def _subject(subject: str) -> str:
    return text(subject, 256).lower()


def _day(value: str) -> str:
    try:
        if date.fromisoformat(value).isoformat() == value:
            return value
    except (TypeError, ValueError):
        pass
    raise MemoryFailure(MemoryCode.INVALID)


def _source(source: str) -> str:
    if not isinstance(source, str) or source not in {"user", "consolidation"}:
        raise MemoryFailure(MemoryCode.INVALID)
    return source


def _suppressed(conn: sqlite3.Connection, kind: str, fingerprint: str) -> bool:
    return (
        conn.execute(
            "SELECT 1 FROM suppressions WHERE kind=? AND fingerprint=?", (kind, fingerprint)
        ).fetchone()
        is not None
    )


def _insert_fact(
    conn: sqlite3.Connection, subject: str, content: str, source: str
) -> tuple[int, bool]:
    norm = content.lower().strip()
    row = conn.execute(
        "SELECT id,content FROM facts WHERE subject=? AND content_key=?", (subject, _hash(norm))
    ).fetchone()
    if row:
        if row["content"].lower().strip() != norm:
            raise MemoryFailure(MemoryCode.CONFLICT)
        return int(row[0]), False
    fingerprint = _hash([subject, norm])
    if source == "consolidation" and _suppressed(conn, "fact", fingerprint):
        return 0, False
    conn.execute("DELETE FROM suppressions WHERE kind='fact' AND fingerprint=?", (fingerprint,))
    now = _now()
    cursor = conn.execute(
        "INSERT INTO facts(subject,content,content_key,source,created_at,updated_at) "
        "VALUES(?,?,?,?,?,?)",
        (subject, content, _hash(norm), source, now, now),
    )
    return int(cursor.lastrowid or 0), True


def _insert_episode(
    conn: sqlite3.Connection, day: str, summary: str, source: str
) -> tuple[int, bool]:
    norm = summary.lower().strip()
    row = conn.execute(
        "SELECT id,summary FROM episodes WHERE happened_at=? AND summary_key=?", (day, _hash(norm))
    ).fetchone()
    if row:
        if row["summary"].lower().strip() != norm:
            raise MemoryFailure(MemoryCode.CONFLICT)
        return int(row[0]), False
    fingerprint = _hash([day, norm])
    if source == "consolidation" and _suppressed(conn, "episode", fingerprint):
        return 0, False
    conn.execute("DELETE FROM suppressions WHERE kind='episode' AND fingerprint=?", (fingerprint,))
    cursor = conn.execute(
        "INSERT INTO episodes(happened_at,summary,summary_key,source,created_at) VALUES(?,?,?,?,?)",
        (day, summary, _hash(norm), source, _now()),
    )
    return int(cursor.lastrowid or 0), True


@runtime_checkable
class FactStore(Protocol):
    def add(self, subject: str, content: str, source: str = "user") -> Fact: ...
    def search(self, query: str, top_k: int = 4) -> tuple[Fact, ...]: ...
    def list(self, limit: int = 200) -> tuple[Fact, ...]: ...
    def search_with_ids(self, query: str, top_k: int = 8) -> tuple[Fact, ...]: ...
    def contains(self, subject: str, content: str) -> bool: ...
    def update(
        self,
        id: int,
        content: str,
        subject: str | None = None,
        *,
        expected_version: int | None = None,
    ) -> bool: ...
    def delete(self, id: int, *, expected_version: int | None = None) -> bool: ...


class SqliteFactStore:
    def __init__(self, service: "MemoryService") -> None:
        self._service = service

    def add(self, subject: str, content: str, source: str = "user") -> Fact:
        subject, content, source = _subject(subject), text(content), _source(source)
        with self._service._db.transaction() as conn:
            id, added = _insert_fact(conn, subject, content, source)
            if not id:
                raise MemoryFailure(MemoryCode.CONFLICT)
            if added:
                _bump(conn)
            result = _fact(conn.execute("SELECT * FROM facts WHERE id=?", (id,)).fetchone())
        self._service._refresh_best_effort()
        return result

    def search(self, query: str, top_k: int = 4) -> tuple[Fact, ...]:
        return self.search_with_ids(query, top_k)

    def search_with_ids(self, query: str, top_k: int = 8) -> tuple[Fact, ...]:
        sql, params = candidates(query, episode=False, top_k=top_k)
        if not _fts_query(query):
            return ()
        with self._service._db.transaction(write=False) as conn:
            return tuple(_fact(row) for row in conn.execute(sql, params))

    def list(self, limit: int = 200) -> tuple[Fact, ...]:
        positive(limit, 200)
        with self._service._db.transaction(write=False) as conn:
            return tuple(
                _fact(row)
                for row in conn.execute("SELECT * FROM facts ORDER BY id DESC LIMIT ?", (limit,))
            )

    def contains(self, subject: str, content: str) -> bool:
        subject, norm = _subject(subject), text(content).lower()
        with self._service._db.transaction(write=False) as conn:
            row = conn.execute(
                "SELECT content FROM facts WHERE subject=? AND content_key=?",
                (subject, _hash(norm)),
            ).fetchone()
            return row is not None and row["content"].lower().strip() == norm

    def update(
        self,
        id: int,
        content: str,
        subject: str | None = None,
        *,
        expected_version: int | None = None,
    ) -> bool:
        result = self._service.mutate(
            Mutation(
                "update",
                id=id,
                version=expected_version,
                subject=text(subject, 256) if subject is not None else "",
                content=content,
            )
        )
        return result.version > 0

    def delete(self, id: int, *, expected_version: int | None = None) -> bool:
        return self._service.mutate(Mutation("delete", id=id, version=expected_version)).changed


class SqliteEpisodeStore:
    """No update operation: episodes can only be inserted or removed."""

    def __init__(self, service: "MemoryService") -> None:
        self._service = service

    def add(self, happened_at: str, summary: str, source: str = "user") -> Episode:
        happened_at, summary, source = _day(happened_at), text(summary), _source(source)
        with self._service._db.transaction() as conn:
            id, added = _insert_episode(conn, happened_at, summary, source)
            if not id:
                raise MemoryFailure(MemoryCode.CONFLICT)
            if added:
                _bump(conn)
            result = _episode(conn.execute("SELECT * FROM episodes WHERE id=?", (id,)).fetchone())
        self._service._refresh_best_effort()
        return result

    def recent(self, limit: int = 3) -> tuple[Episode, ...]:
        positive(limit, 200)
        with self._service._db.transaction(write=False) as conn:
            return tuple(
                _episode(row)
                for row in conn.execute(
                    "SELECT * FROM episodes ORDER BY happened_at DESC,id DESC LIMIT ?", (limit,)
                )
            )

    def search(self, query: str, top_k: int = 3) -> tuple[Episode, ...]:
        # Only an explicitly empty manual query means recent, never punctuation.
        return self.recent(top_k) if query == "" else self.search_with_ids(query, top_k)

    def search_with_ids(self, query: str, top_k: int = 8) -> tuple[Episode, ...]:
        sql, params = candidates(query, episode=True, top_k=top_k)
        if not _fts_query(query):
            return ()
        with self._service._db.transaction(write=False) as conn:
            return tuple(_episode(row) for row in conn.execute(sql, params))

    def delete(self, id: int) -> bool:
        return self._service.mutate(Mutation("delete", kind="episode", id=id)).changed


class MemoryService:
    def __init__(self, config: MemoryConfig) -> None:
        self.config = config
        self._db = MemoryDatabase(config)
        self.facts = SqliteFactStore(self)
        self.episodes = SqliteEpisodeStore(self)
        self.recall = RecallStore(self)
        self.consolidation = ConsolidationStore(self)
        self._refresh_best_effort()

    def close(self) -> None:
        self._db.close()

    def __enter__(self) -> "MemoryService":
        return self

    def __exit__(self, *args: object) -> Literal[False]:
        self.close()
        return False

    def stats(self) -> MemoryStats:
        with self._db.transaction(write=False) as conn:
            counts = [
                conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
                for table in (
                    "facts",
                    "episodes",
                    "consolidation_state",
                    "batches",
                    "processed_entries",
                    "suppressions",
                )
            ]
            row = conn.execute("SELECT * FROM state WHERE id=1").fetchone()
            return MemoryStats(
                facts=counts[0],
                episodes=counts[1],
                sessions=counts[2],
                batches=counts[3],
                processed_entries=counts[4],
                suppressions=counts[5],
                revision=row["revision"],
                exported_revision=row["exported_revision"],
                mirror_pending=row["revision"] != row["exported_revision"],
                rules=conn.execute("SELECT count(*) FROM rules").fetchone()[0],
                pending_rules=conn.execute(
                    "SELECT count(*) FROM rule_proposals WHERE status='pending'"
                ).fetchone()[0],
                mutations=conn.execute("SELECT count(*) FROM mutations").fetchone()[0],
                gate_requests=conn.execute("SELECT count(*) FROM gate_calls").fetchone()[0],
                gate_unfinished=conn.execute(
                    "SELECT count(*) FROM gate_calls WHERE status='started'"
                ).fetchone()[0],
                gate_with_usage=conn.execute(
                    "SELECT count(*) FROM gate_calls WHERE input_tokens IS NOT NULL"
                ).fetchone()[0],
                gate_input_tokens=conn.execute(
                    "SELECT coalesce(sum(input_tokens),0) FROM gate_calls"
                ).fetchone()[0],
                gate_output_tokens=conn.execute(
                    "SELECT coalesce(sum(output_tokens),0) FROM gate_calls"
                ).fetchone()[0],
                recalls_prepared=conn.execute("SELECT count(*) FROM recall_contexts").fetchone()[0],
                consolidation_turns_pending=conn.execute(
                    "SELECT count(*) FROM consolidation_turns WHERE status='complete'"
                ).fetchone()[0],
                consolidation_requests=conn.execute(
                    "SELECT count(*) FROM consolidation_jobs WHERE remote=1"
                ).fetchone()[0],
                consolidation_with_usage=conn.execute(
                    "SELECT count(*) FROM consolidation_jobs WHERE input_tokens IS NOT NULL"
                ).fetchone()[0],
                consolidation_input_tokens=conn.execute(
                    "SELECT coalesce(sum(input_tokens),0) FROM consolidation_jobs"
                ).fetchone()[0],
                consolidation_output_tokens=conn.execute(
                    "SELECT coalesce(sum(output_tokens),0) FROM consolidation_jobs"
                ).fetchone()[0],
                consolidation_jobs=conn.execute(
                    "SELECT count(*) FROM consolidation_jobs"
                ).fetchone()[0],
                consolidation_unresolved=conn.execute(
                    "SELECT count(*) FROM consolidation_jobs WHERE status!='done'"
                ).fetchone()[0],
            )

    def rules(self) -> tuple[Rule, ...]:
        with self._db.transaction(write=False) as conn:
            return tuple(
                Rule(row["id"], row["rule"], row["created_at"])
                for row in conn.execute("SELECT * FROM rules ORDER BY id")
            )

    def rules_text(self) -> str:
        with self._db.transaction(write=False) as conn:
            return governance.rules_text(conn)

    def proposals(self) -> tuple[RuleProposal, ...]:
        with self._db.transaction(write=False) as conn:
            return tuple(
                RuleProposal(row["id"], row["rule"], row["status"], row["rule_id"])
                for row in conn.execute(
                    "SELECT * FROM rule_proposals WHERE status='pending' ORDER BY id LIMIT 128"
                )
            )

    def mutate(self, request: Mutation, *, key: str | None = None) -> MutationResult:
        request = governance.normalize(request)
        if key is not None:
            key = text(key, 256)
        payload = asdict(request)
        if request.action != "set_recall":
            # Preserve existing schema-2 mutation identities after adding fields.
            payload.pop("category")
            payload.pop("recall_allowed")
        payload_hash = _hash(payload)
        with self._db.transaction() as conn:
            prior = (
                conn.execute("SELECT * FROM mutations WHERE key=?", (key,)).fetchone()
                if key
                else None
            )
            if prior:
                if prior["payload_hash"] != payload_hash:
                    raise MemoryFailure(MemoryCode.CONFLICT)
                result = governance.receipt(prior["result"], replayed=True)
            else:
                result = governance.apply(conn, request)
                if result.changed:
                    _bump(conn)
                if key:
                    conn.execute(
                        "INSERT INTO mutations VALUES(?,?,?)",
                        (key, payload_hash, governance.serialize(result)),
                    )
        self._refresh_best_effort()
        return result

    def initialize_session(self, session_id: str, boundary_entry_id: str | None) -> Checkpoint:
        """Persist the first opt-in boundary; reopening never moves it forward/back."""
        session_id = text(session_id, 256)
        if boundary_entry_id is not None:
            boundary_entry_id = text(boundary_entry_id, 256)
        with self._db.transaction() as conn:
            conn.execute(
                "INSERT OR IGNORE INTO consolidation_state"
                "(session_id,boundary_entry_id,last_entry_id) VALUES(?,?,?)",
                (session_id, boundary_entry_id, boundary_entry_id),
            )
            return _checkpoint(
                conn.execute(
                    "SELECT * FROM consolidation_state WHERE session_id=?", (session_id,)
                ).fetchone()
            )

    def checkpoint(self, session_id: str) -> Checkpoint | None:
        with self._db.transaction(write=False) as conn:
            row = conn.execute(
                "SELECT * FROM consolidation_state WHERE session_id=?", (text(session_id, 256),)
            ).fetchone()
            return _checkpoint(row) if row else None

    def unprocessed(self, session_id: str, entry_ids: tuple[str, ...]) -> tuple[str, ...]:
        """Caller selects the post-boundary active branch using native public APIs."""
        session_id, entry_ids = self._entries(session_id, entry_ids)
        with self._db.transaction(write=False) as conn:
            rows = conn.execute(
                "SELECT entry_id FROM processed_entries WHERE session_id=? AND entry_id IN ("
                + ",".join("?" for _ in entry_ids)
                + ")",
                (session_id, *entry_ids),
            )
            processed = {row[0] for row in rows}
            return tuple(entry for entry in entry_ids if entry not in processed)

    @staticmethod
    def _entries(session_id: str, entry_ids: tuple[str, ...]) -> tuple[str, tuple[str, ...]]:
        session_id = text(session_id, 256)
        if not isinstance(entry_ids, tuple) or not 1 <= len(entry_ids) <= 256:
            raise MemoryFailure(MemoryCode.INVALID)
        normalized = tuple(text(entry, 256) for entry in entry_ids)
        if len(set(normalized)) != len(normalized):
            raise MemoryFailure(MemoryCode.INVALID)
        return session_id, normalized

    def commit_batch(
        self,
        session_id: str,
        entry_ids: tuple[str, ...],
        *,
        facts: tuple[FactInput, ...] = (),
        episodes: tuple[EpisodeInput, ...] = (),
        expected_revision: int,
        expected_checkpoint_version: int,
        job_key: str | None = None,
        auxiliary_usage: tuple[int | None, int | None] = (None, None),
    ) -> BatchResult:
        """Atomic primitive only; does not invoke an LLM or collect native history.

        A stale/overlapping batch fails closed. Never automatically repeat a model
        call. Exact suppressed fingerprints stay suppressed across later batches.
        """
        session_id, entry_ids = self._entries(session_id, entry_ids)
        nonnegative(expected_revision)
        nonnegative(expected_checkpoint_version)
        if not isinstance(auxiliary_usage, tuple) or len(auxiliary_usage) != 2:
            raise MemoryFailure(MemoryCode.INVALID)
        for value in auxiliary_usage:
            if value is not None:
                nonnegative(value)
        if (
            not isinstance(facts, tuple)
            or not isinstance(episodes, tuple)
            or len(facts) > 64
            or len(episodes) > 8
        ):
            raise MemoryFailure(MemoryCode.INVALID)
        if not all(isinstance(item, FactInput) for item in facts) or not all(
            isinstance(item, EpisodeInput) for item in episodes
        ):
            raise MemoryFailure(MemoryCode.INVALID)
        fact_values = tuple((_subject(item.subject), text(item.content)) for item in facts)
        episode_values = tuple((_day(item.happened_at), text(item.summary)) for item in episodes)
        batch_id = _hash([session_id, entry_ids])
        payload_hash = _hash([fact_values, episode_values])
        with self._db.transaction() as conn:
            if job_key is not None:
                validate_job(
                    conn,
                    job_key,
                    session_id,
                    entry_ids,
                    expected_revision,
                    expected_checkpoint_version,
                )
            existing = conn.execute(
                "SELECT * FROM batches WHERE batch_id=?", (batch_id,)
            ).fetchone()
            if existing:
                if existing["payload_hash"] != payload_hash:
                    raise MemoryFailure(MemoryCode.CONFLICT)
                result = BatchResult(
                    batch_id,
                    existing["facts_added"],
                    existing["episodes_added"],
                    existing["checkpoint_version"],
                    existing["revision"],
                    replayed=True,
                )
            else:
                checkpoint = conn.execute(
                    "SELECT * FROM consolidation_state WHERE session_id=?", (session_id,)
                ).fetchone()
                if (
                    checkpoint is None
                    or checkpoint["version"] != expected_checkpoint_version
                    or _revision(conn) != expected_revision
                ):
                    raise MemoryFailure(MemoryCode.CONFLICT)
                overlap = conn.execute(
                    "SELECT 1 FROM processed_entries WHERE session_id=? AND entry_id IN ("
                    + ",".join("?" for _ in entry_ids)
                    + ")",
                    (session_id, *entry_ids),
                ).fetchone()
                if overlap:
                    raise MemoryFailure(MemoryCode.CONFLICT)
                novel_contents = {
                    content
                    for subject, content in fact_values
                    if _insert_fact(conn, subject, content, "consolidation")[1]
                }
                fact_count = len(novel_contents)
                episode_count = sum(
                    _insert_episode(conn, day, summary, "consolidation")[1]
                    for day, summary in episode_values
                    # Automatic extractive episodes must not resurrect a suppressed
                    # fact under another class, or echo an existing fact as novelty.
                    if job_key is None or summary in novel_contents
                )
                revision = _bump(conn) if fact_count or episode_count else _revision(conn)
                version = expected_checkpoint_version + 1
                conn.execute(
                    "UPDATE consolidation_state SET last_entry_id=?,version=? WHERE session_id=?",
                    (entry_ids[-1], version, session_id),
                )
                conn.execute(
                    "INSERT INTO batches VALUES(?,?,?,?,?,?,?)",
                    (
                        batch_id,
                        session_id,
                        payload_hash,
                        fact_count,
                        episode_count,
                        version,
                        revision,
                    ),
                )
                conn.executemany(
                    "INSERT INTO processed_entries VALUES(?,?,?)",
                    [(session_id, entry, batch_id) for entry in entry_ids],
                )
                result = BatchResult(batch_id, fact_count, episode_count, version, revision)
            if job_key is not None and not result.replayed:
                complete_job(conn, job_key, auxiliary_usage)
        self._refresh_best_effort()
        return result

    def _refresh_best_effort(self) -> None:
        # Data/checkpoints already committed. Dirty revision remains in WAL.
        # No regeneration or data replay on a derived-file failure.
        with suppress(MemoryFailure, OSError):
            self.refresh_mirror()

    def refresh_mirror(self) -> bool:
        """Serialize export across processes with the same SQLite writer lock.

        File replace and DB commit are NOT atomic together. Crash repair renders
        from DB again; no fact/episode or model operation needs replaying.
        """
        path = self.config.mirror_path
        temp_path: str | None = None
        try:
            with self._db.transaction() as conn:
                if path.is_symlink() or path.exists() and not path.is_file():
                    raise MemoryFailure(MemoryCode.UNSAFE_PATH)
                lines = ["# Memory", "", "## Facts", ""]
                for row in conn.execute("SELECT * FROM facts ORDER BY id"):
                    lines.append(f"- f{row['id']} [{row['subject']}] {row['content']}")
                lines.extend(["", "## Episodes", ""])
                for row in conn.execute("SELECT * FROM episodes ORDER BY happened_at,id"):
                    lines.append(f"- e{row['id']} ({row['happened_at']}) {row['summary']}")
                data = ("\n".join(lines) + "\n").encode("utf-8")
                changed = (
                    not path.exists()
                    or path.stat().st_size != len(data)
                    or path.read_bytes() != data
                )
                if changed:
                    fd, temp_path = tempfile.mkstemp(prefix=".memory-", dir=self.config.directory)
                    with os.fdopen(fd, "wb") as output:
                        output.write(data)
                        output.flush()
                        os.fsync(output.fileno())
                    os.replace(temp_path, path)
                    temp_path = None
                    directory_fd = os.open(self.config.directory, os.O_RDONLY)
                    try:
                        os.fsync(directory_fd)
                    finally:
                        os.close(directory_fd)
                rules_path = self.config.directory / "learned_rules.md"
                if rules_path.is_symlink() or rules_path.exists() and not rules_path.is_file():
                    raise MemoryFailure(MemoryCode.UNSAFE_PATH)
                rules_data = governance.rules_text(conn).encode("utf-8")
                if (
                    not rules_path.exists()
                    or rules_path.stat().st_size != len(rules_data)
                    or rules_path.read_bytes() != rules_data
                ):
                    fd, temp_path = tempfile.mkstemp(prefix=".memory-", dir=self.config.directory)
                    with os.fdopen(fd, "wb") as output:
                        output.write(rules_data)
                        output.flush()
                        os.fsync(output.fileno())
                    os.replace(temp_path, rules_path)
                    temp_path = None
                    changed = True
                    directory_fd = os.open(self.config.directory, os.O_RDONLY)
                    try:
                        os.fsync(directory_fd)
                    finally:
                        os.close(directory_fd)
                conn.execute("UPDATE state SET exported_revision=revision WHERE id=1")
                return changed
        except (OSError, MemoryFailure) as error:
            # Mark externally damaged mirrors dirty even without a data change.
            # If storage is unavailable the marker itself cannot be guaranteed.
            with suppress(MemoryFailure), self._db.transaction() as conn:
                conn.execute("UPDATE state SET exported_revision=-1 WHERE id=1")
            if isinstance(error, MemoryFailure):
                raise
            raise MemoryFailure(MemoryCode.STORAGE) from None
        finally:
            if temp_path is not None:
                try:
                    os.unlink(temp_path)
                except OSError:
                    raise MemoryFailure(MemoryCode.STORAGE) from None

    def stats_data(self) -> dict[str, int | bool]:
        """JSON-ready metadata; never includes bodies, paths, owner or credentials."""
        return asdict(self.stats())
