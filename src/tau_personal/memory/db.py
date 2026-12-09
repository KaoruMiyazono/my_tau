"""One connection per service; SQLite transactions arbitrate across processes."""

import os
import sqlite3
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Literal

from .config import MemoryConfig
from .models import MemoryCode, MemoryFailure

_SCHEMA = (
    "CREATE TABLE meta(key TEXT PRIMARY KEY, value TEXT NOT NULL)",
    "CREATE TABLE state(id INTEGER PRIMARY KEY CHECK(id=1), revision INTEGER NOT NULL, "
    "exported_revision INTEGER NOT NULL)",
    "INSERT INTO state VALUES(1,0,-1)",
    "CREATE TABLE facts(id INTEGER PRIMARY KEY AUTOINCREMENT, subject TEXT NOT NULL, "
    "content TEXT NOT NULL, content_key TEXT NOT NULL, source TEXT NOT NULL "
    "CHECK(source IN ('user','consolidation')), version INTEGER NOT NULL DEFAULT 1, "
    "created_at TEXT NOT NULL, updated_at TEXT NOT NULL, UNIQUE(subject,content_key))",
    "CREATE VIRTUAL TABLE facts_fts USING fts5(subject,content,content=facts,content_rowid=id)",
    "CREATE TRIGGER facts_ai AFTER INSERT ON facts BEGIN "
    "INSERT INTO facts_fts(rowid,subject,content) VALUES(new.id,new.subject,new.content); END",
    "CREATE TRIGGER facts_ad AFTER DELETE ON facts BEGIN "
    "INSERT INTO facts_fts(facts_fts,rowid,subject,content) "
    "VALUES('delete',old.id,old.subject,old.content); END",
    "CREATE TRIGGER facts_au AFTER UPDATE ON facts BEGIN "
    "INSERT INTO facts_fts(facts_fts,rowid,subject,content) "
    "VALUES('delete',old.id,old.subject,old.content); "
    "INSERT INTO facts_fts(rowid,subject,content) VALUES(new.id,new.subject,new.content); END",
    "CREATE TABLE episodes(id INTEGER PRIMARY KEY AUTOINCREMENT, happened_at TEXT NOT NULL, "
    "summary TEXT NOT NULL, summary_key TEXT NOT NULL, source TEXT NOT NULL "
    "CHECK(source IN ('user','consolidation')), created_at TEXT NOT NULL, "
    "UNIQUE(happened_at,summary_key))",
    "CREATE VIRTUAL TABLE episodes_fts USING fts5(summary,content=episodes,content_rowid=id)",
    "CREATE TRIGGER episodes_ai AFTER INSERT ON episodes BEGIN "
    "INSERT INTO episodes_fts(rowid,summary) VALUES(new.id,new.summary); END",
    "CREATE TRIGGER episodes_ad AFTER DELETE ON episodes BEGIN "
    "INSERT INTO episodes_fts(episodes_fts,rowid,summary) VALUES('delete',old.id,old.summary); END",
    "CREATE TABLE consolidation_state(session_id TEXT PRIMARY KEY, boundary_entry_id TEXT, "
    "last_entry_id TEXT, version INTEGER NOT NULL DEFAULT 0)",
    "CREATE TABLE batches(batch_id TEXT PRIMARY KEY, session_id TEXT NOT NULL "
    "REFERENCES consolidation_state(session_id), payload_hash TEXT NOT NULL, "
    "facts_added INTEGER NOT NULL, episodes_added INTEGER NOT NULL, "
    "checkpoint_version INTEGER NOT NULL, revision INTEGER NOT NULL)",
    "CREATE TABLE processed_entries(session_id TEXT NOT NULL "
    "REFERENCES consolidation_state(session_id), "
    "entry_id TEXT NOT NULL, batch_id TEXT NOT NULL REFERENCES batches(batch_id), "
    "PRIMARY KEY(session_id,entry_id))",
    "CREATE TABLE suppressions(kind TEXT NOT NULL CHECK(kind IN ('fact','episode')), "
    "fingerprint TEXT NOT NULL, PRIMARY KEY(kind,fingerprint))",
)


_M2_SCHEMA = (
    "CREATE TABLE rules(id INTEGER PRIMARY KEY AUTOINCREMENT, rule TEXT NOT NULL UNIQUE, "
    "created_at TEXT NOT NULL)",
    "CREATE TABLE rule_proposals(id INTEGER PRIMARY KEY AUTOINCREMENT, rule TEXT NOT NULL, "
    "status TEXT NOT NULL CHECK(status IN ('pending','confirmed','cancelled')), "
    "rule_id INTEGER REFERENCES rules(id), created_at TEXT NOT NULL)",
    "CREATE TABLE mutations(key TEXT PRIMARY KEY, payload_hash TEXT NOT NULL, "
    "result TEXT NOT NULL)",
)


_M3_SCHEMA = (
    "CREATE TABLE auto_policy(kind TEXT NOT NULL CHECK(kind IN ('fact','episode')), "
    "item_id INTEGER NOT NULL, version INTEGER NOT NULL, content_key TEXT NOT NULL, "
    "category TEXT NOT NULL, allowed INTEGER NOT NULL CHECK(allowed IN (0,1)), "
    "PRIMARY KEY(kind,item_id))",
    "CREATE TABLE gate_calls(id INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT NOT NULL, "
    "status TEXT NOT NULL, input_tokens INTEGER, output_tokens INTEGER, created_at TEXT NOT NULL)",
    "CREATE TABLE recall_contexts(key TEXT PRIMARY KEY, session_id TEXT NOT NULL, "
    "input_hash TEXT NOT NULL, prefix_hash TEXT NOT NULL, items TEXT NOT NULL, "
    "status TEXT NOT NULL DEFAULT 'prepared')",
)


_M4_SCHEMA = (
    "ALTER TABLE recall_contexts ADD COLUMN native_entry_id TEXT",
    "CREATE TABLE consolidation_turns(seq INTEGER PRIMARY KEY AUTOINCREMENT, "
    "key TEXT NOT NULL UNIQUE, "
    "session_id TEXT NOT NULL, prior_leaf TEXT, input_hash TEXT NOT NULL, status TEXT NOT NULL, "
    "entry_ids TEXT NOT NULL DEFAULT '[]', digest TEXT, happened_at TEXT)",
    "CREATE TABLE consolidation_jobs(key TEXT PRIMARY KEY, session_id TEXT NOT NULL, "
    "entry_ids TEXT NOT NULL, turn_keys TEXT NOT NULL, revision INTEGER NOT NULL, "
    "checkpoint_version INTEGER NOT NULL, status TEXT NOT NULL, input_tokens INTEGER, "
    "output_tokens INTEGER, remote INTEGER NOT NULL)",
    "CREATE TABLE consolidation_claims(session_id TEXT NOT NULL, entry_id TEXT NOT NULL, "
    "job_key TEXT NOT NULL REFERENCES consolidation_jobs(key), PRIMARY KEY(session_id,entry_id))",
)


def storage_failure(error: sqlite3.Error) -> MemoryFailure:
    code = getattr(error, "sqlite_errorcode", 0) or 0
    return MemoryFailure(
        MemoryCode.BUSY
        if code & 255 in {sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED}
        else MemoryCode.STORAGE
    )


def _enable_wal(conn: sqlite3.Connection) -> None:
    # Simultaneous first opens can return SQLITE_BUSY immediately on WAL mode
    # conversion, even with busy_timeout. Only retry this idempotent setup PRAGMA,
    # never a transaction, tool, model request or unknown execution.
    deadline = time.monotonic() + 3
    while True:
        try:
            mode = conn.execute("PRAGMA journal_mode=WAL").fetchone()[0]
            if mode.lower() != "wal":
                raise MemoryFailure(MemoryCode.STORAGE)
            return
        except sqlite3.OperationalError as error:
            remaining = deadline - time.monotonic()
            if storage_failure(error).code != MemoryCode.BUSY or remaining <= 0:
                raise
            time.sleep(min(0.02, remaining))


class MemoryDatabase:
    def __init__(self, config: MemoryConfig) -> None:
        if not config.enabled:
            raise MemoryFailure(MemoryCode.DISABLED)
        self.lock = threading.Lock()
        self._conn: sqlite3.Connection | None = None
        try:
            config.root.mkdir(parents=True, exist_ok=True, mode=0o700)
            if config.directory.is_symlink():
                raise MemoryFailure(MemoryCode.UNSAFE_PATH)
            config.directory.mkdir(mode=0o700, exist_ok=True)
            for name in (
                "memory.db",
                "memory.db-wal",
                "memory.db-shm",
                "MEMORY.md",
                "learned_rules.md",
            ):
                path = config.directory / name
                if path.is_symlink() or path.exists() and not path.is_file():
                    raise MemoryFailure(MemoryCode.UNSAFE_PATH)
            try:
                fd = os.open(config.db_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            except FileExistsError:
                pass
            else:
                os.close(fd)
            if config.db_path.stat().st_mode & 0o077 or config.directory.stat().st_mode & 0o077:
                raise MemoryFailure(MemoryCode.UNSAFE_PATH)
            conn = sqlite3.connect(
                config.db_path, check_same_thread=False, isolation_level=None, timeout=3
            )
            self._conn = conn
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA busy_timeout=3000")
            conn.execute("PRAGMA foreign_keys=ON")
            if not conn.execute("SELECT 1 FROM pragma_module_list WHERE name='fts5'").fetchone():
                raise MemoryFailure(MemoryCode.FTS)
            _enable_wal(conn)
            conn.execute("PRAGMA synchronous=FULL")
            with self.transaction() as connection:
                tables = {
                    row[0]
                    for row in connection.execute(
                        "SELECT name FROM sqlite_master WHERE type='table'"
                    )
                }
                if "meta" not in tables:
                    if tables:
                        raise MemoryFailure(MemoryCode.SCHEMA)
                    for statement in _SCHEMA:
                        connection.execute(statement)
                    connection.executemany(
                        "INSERT INTO meta VALUES(?,?)",
                        [("schema", "1"), ("scope", config.scope.binding)],
                    )
                meta = dict(connection.execute("SELECT key,value FROM meta"))
                if meta.get("schema") not in {"1", "2", "3", "4"}:
                    raise MemoryFailure(MemoryCode.SCHEMA)
                if meta.get("scope") != config.scope.binding:
                    raise MemoryFailure(MemoryCode.SCOPE_MISMATCH)
                if meta["schema"] == "1":
                    for statement in _M2_SCHEMA:
                        connection.execute(statement)
                    connection.execute("UPDATE meta SET value='2' WHERE key='schema'")
                    connection.execute("UPDATE state SET exported_revision=-1 WHERE id=1")
                if meta["schema"] in {"1", "2"}:
                    for statement in _M3_SCHEMA:
                        connection.execute(statement)
                    connection.execute("UPDATE meta SET value='3' WHERE key='schema'")
                if meta["schema"] in {"1", "2", "3"}:
                    for statement in _M4_SCHEMA:
                        connection.execute(statement)
                    connection.execute("UPDATE meta SET value='4' WHERE key='schema'")
        except (sqlite3.Error, OSError) as error:
            self.close()
            if isinstance(error, sqlite3.Error):
                raise storage_failure(error) from None
            raise MemoryFailure(MemoryCode.STORAGE) from None
        except BaseException:
            self.close()
            raise

    @contextmanager
    def transaction(self, *, write: bool = True) -> Iterator[sqlite3.Connection]:
        with self.lock:
            conn = self._conn
            if conn is None:
                raise MemoryFailure(MemoryCode.CLOSED)
            try:
                conn.execute("BEGIN IMMEDIATE" if write else "BEGIN")
                yield conn
                conn.execute("COMMIT")
            except BaseException as error:
                if conn.in_transaction:
                    try:
                        conn.rollback()
                    except sqlite3.Error as rollback_error:
                        raise storage_failure(rollback_error) from None
                if isinstance(error, sqlite3.Error):
                    raise storage_failure(error) from None
                raise

    def close(self) -> None:
        with self.lock:
            if self._conn is not None:
                try:
                    self._conn.close()
                except sqlite3.Error as error:
                    raise storage_failure(error) from None
                finally:
                    self._conn = None

    def __enter__(self) -> "MemoryDatabase":
        return self

    def __exit__(self, *args: object) -> Literal[False]:
        self.close()
        return False
