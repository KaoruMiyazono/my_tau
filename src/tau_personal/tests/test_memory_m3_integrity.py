"""Cross-scope DTO rejection and rollback of the new metadata migration."""

import sqlite3
from dataclasses import replace

import pytest

from tau_personal.memory import MemoryFailure, MemoryService
from tau_personal.memory import db as db_module
from tau_personal.tests.test_memory_recall import allow, auto_settings


def test_recall_snapshot_cannot_cross_owner_with_same_ids_and_revision(tmp_path):
    cfg = auto_settings(tmp_path)
    other = replace(cfg.memory, scope=replace(cfg.memory.scope, owner="other-owner"))
    with MemoryService(cfg.memory) as left, MemoryService(other) as right:
        allow(left, content="alpha left decision")
        allow(right, content="alpha right decision")
        left_hits = left.recall.search("alpha")
        assert left_hits.revision == right.stats().revision
        assert not right.recall.prepare("forged", "same-session", "alpha", "prefix", left_hits)
        assert right.stats().recalls_prepared == 0


def test_schema3_migration_is_atomic_and_preserves_schema2_data(tmp_path, monkeypatch):
    cfg = auto_settings(tmp_path)
    with MemoryService(cfg.memory) as service:
        service.facts.add("p", "old schema2 fact")
    with sqlite3.connect(cfg.memory.db_path) as conn:
        for table in (
            "consolidation_claims",
            "consolidation_jobs",
            "consolidation_turns",
            "auto_policy",
            "gate_calls",
            "recall_contexts",
        ):
            conn.execute(f"DROP TABLE {table}")
        conn.execute("UPDATE meta SET value='2' WHERE key='schema'")
    monkeypatch.setattr(db_module, "_M3_SCHEMA", (*db_module._M3_SCHEMA, "INVALID SQL"))
    with pytest.raises(MemoryFailure):
        MemoryService(cfg.memory)
    with sqlite3.connect(cfg.memory.db_path) as conn:
        assert conn.execute("SELECT value FROM meta WHERE key='schema'").fetchone()[0] == "2"
        assert conn.execute("SELECT content FROM facts").fetchone()[0] == "old schema2 fact"
        assert not conn.execute(
            "SELECT name FROM sqlite_master WHERE name='auto_policy'"
        ).fetchone()
