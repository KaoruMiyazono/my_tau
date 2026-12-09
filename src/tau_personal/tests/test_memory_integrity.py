"""Schema failure, lock contention and durable cursor/FTS integrity regressions."""

import sqlite3

import pytest

from tau_personal.memory import (
    FactInput,
    MemoryCode,
    MemoryConfig,
    MemoryFailure,
    MemoryScope,
    MemoryService,
)
from tau_personal.memory import db as db_module


@pytest.fixture
def config(tmp_path):
    return MemoryConfig(
        tmp_path / "shared", MemoryScope("owner-a", tmp_path / "workspace"), enabled=True
    )


def test_initialization_ddl_failure_rolls_back_and_closes(config, monkeypatch):
    original = db_module._SCHEMA
    monkeypatch.setattr(db_module, "_SCHEMA", (*original, "NOT VALID SQL"))
    with pytest.raises(MemoryFailure) as failure:
        MemoryService(config)
    assert failure.value.code == MemoryCode.STORAGE
    with sqlite3.connect(config.db_path) as conn:
        assert not conn.execute("SELECT name FROM sqlite_master").fetchall()
    monkeypatch.setattr(db_module, "_SCHEMA", original)
    with MemoryService(config) as service:
        assert service.stats().facts == 0


def test_unknown_existing_schema_not_adopted(config):
    config.directory.mkdir(parents=True, mode=0o700)
    with sqlite3.connect(config.db_path) as conn:
        conn.execute("CREATE TABLE unrelated(secret TEXT)")
        conn.execute("INSERT INTO unrelated VALUES('synthetic unrelated body')")
    config.db_path.chmod(0o600)
    with pytest.raises(MemoryFailure) as failure:
        MemoryService(config)
    assert failure.value.code == MemoryCode.SCHEMA
    with sqlite3.connect(config.db_path) as conn:
        assert (
            conn.execute("SELECT secret FROM unrelated").fetchone()[0] == "synthetic unrelated body"
        )
        assert not conn.execute("SELECT 1 FROM sqlite_master WHERE name='meta'").fetchone()


def test_missing_fts5_has_explicit_failure(config, monkeypatch):
    connect = sqlite3.connect

    class NoFtsConnection(sqlite3.Connection):
        def execute(self, sql, *args):
            if sql == "SELECT 1 FROM pragma_module_list WHERE name='fts5'":
                return super().execute("SELECT 1 WHERE 0")
            return super().execute(sql, *args)

    def no_fts(*args, **kwargs):
        return connect(*args, **kwargs, factory=NoFtsConnection)

    monkeypatch.setattr(sqlite3, "connect", no_fts)
    with pytest.raises(MemoryFailure) as failure:
        MemoryService(config)
    assert failure.value.code == MemoryCode.FTS


def test_busy_writer_fixed_failure_no_partial_write(config):
    with (
        MemoryService(config) as service,
        sqlite3.connect(config.db_path, isolation_level=None) as other,
    ):
        other.execute("BEGIN IMMEDIATE")
        try:
            with pytest.raises(MemoryFailure) as failure:
                service.facts.add("p", "unadmitted write")
            assert failure.value.code == MemoryCode.BUSY
            assert str(failure.value) == "memory:busy"
        finally:
            other.execute("ROLLBACK")
        assert not service.facts.list()
        assert service.stats().revision == 0
        service.facts.add("p", "subsequent independent request")
        assert service.stats().facts == 1


def test_branch_shared_entries_not_reprocessed(config):
    with MemoryService(config) as service:
        service.initialize_session("s", "existing-tail-at-enable")
        service.commit_batch(
            "s",
            ("shared-user", "shared-answer"),
            expected_revision=0,
            expected_checkpoint_version=0,
        )
    with MemoryService(config) as service:
        assert service.checkpoint("s").boundary_entry_id == "existing-tail-at-enable"
        assert service.unprocessed(
            "s", ("shared-user", "shared-answer", "branch-user", "branch-answer")
        ) == ("branch-user", "branch-answer")
        service.commit_batch(
            "s",
            ("branch-user", "branch-answer"),
            expected_revision=0,
            expected_checkpoint_version=1,
        )
        assert service.checkpoint("s").version == 2
        assert service.stats().processed_entries == 4
        assert not service.stats().mirror_pending


def test_empty_batch_advances_checkpoint_not_data_revision(config):
    with MemoryService(config) as service:
        assert service.checkpoint("unknown") is None
        service.initialize_session("s", None)
        result = service.commit_batch(
            "s", ("u", "a"), expected_revision=0, expected_checkpoint_version=0
        )
        assert result.revision == 0 and result.checkpoint_version == 1
        assert not service.stats().mirror_pending
        with pytest.raises(MemoryFailure):
            service.commit_batch(
                "s", ("u2", "a2"), expected_revision=0, expected_checkpoint_version=0
            )
        assert service.checkpoint("s").version == 1


def test_batch_global_dedup_and_fts_integrity(config):
    with MemoryService(config) as service:
        item = service.facts.add("p", "stable cobalt")
        service.initialize_session("s", None)
        result = service.commit_batch(
            "s",
            ("u", "a"),
            facts=(FactInput("p", "STABLE COBALT"), FactInput("q", "another item")),
            expected_revision=1,
            expected_checkpoint_version=0,
        )
        assert result.facts_added == 1
        assert service.stats().facts == 2
        assert service.facts.update(item.id, "stable silver")
        assert service.facts.delete(item.id)
        with sqlite3.connect(config.db_path) as conn:
            conn.execute("INSERT INTO facts_fts(facts_fts,rank) VALUES('integrity-check',1)")
            conn.execute("INSERT INTO episodes_fts(episodes_fts,rank) VALUES('integrity-check',1)")
            columns = {row[1] for row in conn.execute("PRAGMA table_info(facts)")}
            assert "content" in columns and "norm_content" not in columns


def test_noop_and_duplicate_do_not_change_versions(config):
    with MemoryService(config) as service:
        item = service.facts.add("p", "same choice")
        before = service.stats()
        assert service.facts.update(item.id, item.content, expected_version=1)
        assert service.facts.add("P", "SAME CHOICE").id == item.id
        assert not service.facts.update(999, "unknown")
        assert not service.facts.delete(999)
        assert service.stats() == before
        assert service.facts.list()[0].version == 1
