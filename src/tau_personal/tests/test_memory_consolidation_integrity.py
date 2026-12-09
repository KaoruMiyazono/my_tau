"""SQLite source claims, migration/transaction rollback and unknown send recovery."""

import sqlite3
from dataclasses import replace

import pytest

from tau_personal.memory import FactInput, MemoryCode, MemoryFailure, MemoryService
from tau_personal.memory import db as db_module
from tau_personal.tests.test_memory_concurrency import config_for, run_workers


def seed(service):
    service.initialize_session("m4-session", "enable-boundary")
    key = service.consolidation.admit_turn("m4-session", "enable-boundary", "PRIVATE_BODY_MARKER")
    assert service.consolidation.complete_turn(
        key, "PRIVATE_BODY_MARKER", ("u", "a"), "digest", "2026-01-01"
    )
    return service.consolidation.plan("m4-session", frozenset({"u", "a"}), force=True)


def test_two_processes_only_one_job_admission(tmp_path):
    config = config_for(tmp_path)
    with MemoryService(config) as service:
        seed(service)
    assert sorted(run_workers(config, "m4_claim")) == ["admitted", "conflict"]
    with MemoryService(config) as service:
        assert service.stats().consolidation_jobs == 1
        assert service.stats().batches == 0


def test_crash_after_job_admission_cannot_automatically_reclaim(tmp_path):
    config = config_for(tmp_path)
    with MemoryService(config) as service:
        seed(service)
    assert run_workers(config, "m4_crash", 1) == [""]
    with MemoryService(config) as service:
        with pytest.raises(MemoryFailure) as failure:
            service.consolidation.plan("m4-session", frozenset({"u", "a"}), force=True)
        assert failure.value.code == MemoryCode.CONFLICT
        assert service.stats().consolidation_unresolved == 1
        assert service.checkpoint("m4-session").version == 0
    with sqlite3.connect(config.db_path) as conn:
        assert conn.execute("SELECT status FROM consolidation_jobs").fetchone()[0] == "started"


def test_atomic_commit_rollback_keeps_job_and_sources_unprocessed(tmp_path):
    config = config_for(tmp_path)
    with MemoryService(config) as service:
        plan = seed(service)
        job = service.consolidation.admit_job(plan)
        with sqlite3.connect(config.db_path) as conn:
            conn.execute(
                "CREATE TRIGGER synthetic_failure AFTER INSERT ON processed_entries "
                "BEGIN SELECT RAISE(ABORT,'synthetic failure'); END"
            )
        with pytest.raises(MemoryFailure):
            service.commit_batch(
                plan.session_id,
                plan.entry_ids,
                facts=(FactInput("p", "我偏好 Alpha。"),),
                expected_revision=plan.revision,
                expected_checkpoint_version=plan.checkpoint_version,
                job_key=job,
            )
        assert not service.facts.search("Alpha")
        assert service.checkpoint("m4-session").version == 0
        assert service.stats().processed_entries == 0
        with sqlite3.connect(config.db_path) as conn:
            assert conn.execute("SELECT status FROM consolidation_jobs").fetchone()[0] == "started"
            assert (
                conn.execute("SELECT status FROM consolidation_turns").fetchone()[0] == "complete"
            )


def test_commit_receipt_and_usage_cannot_resurrect_later_deleted_fact(tmp_path):
    config = config_for(tmp_path)
    with MemoryService(config) as service:
        plan = seed(service)
        job = service.consolidation.admit_job(plan)
        kwargs = dict(
            facts=(FactInput("p", "我偏好 Alpha。"),),
            expected_revision=plan.revision,
            expected_checkpoint_version=plan.checkpoint_version,
            job_key=job,
            auxiliary_usage=(10, 7),
        )
        service.commit_batch(plan.session_id, plan.entry_ids, **kwargs)
        fact = service.facts.list()[0]
        service.facts.delete(fact.id, expected_version=1)
        assert service.commit_batch(plan.session_id, plan.entry_ids, **kwargs).replayed
        assert not service.facts.list()
        assert service.stats().consolidation_input_tokens == 10
        assert service.stats().consolidation_output_tokens == 7
        assert service.stats().consolidation_unresolved == 0
        service.consolidation.finish_job(job, "cancelled")
        assert service.stats().consolidation_unresolved == 0


def test_source_ledger_contains_metadata_only_and_forbids_cross_scope_plan(tmp_path):
    config = config_for(tmp_path)
    with MemoryService(config) as service:
        plan = seed(service)
        assert "PRIVATE_BODY_MARKER" not in repr(plan)
        with pytest.raises(MemoryFailure):
            service.consolidation.admit_job(replace(plan, scope_key="foreign-scope"))
        assert service.stats().consolidation_jobs == 0
        with sqlite3.connect(config.db_path) as conn:
            assert "PRIVATE_BODY_MARKER" not in str(
                conn.execute("SELECT * FROM consolidation_turns").fetchall()
            )
        # Off-path native identities cannot satisfy even an explicit flush.
        assert (
            service.consolidation.plan(plan.session_id, frozenset({"different"}), force=True)
            is None
        )


def test_source_limit_selects_whole_turn_prefix_without_advancing_tail(tmp_path):
    config = config_for(tmp_path)
    with MemoryService(config) as service:
        service.initialize_session("s", None)
        active = set()
        for number in range(4):
            ids = tuple(f"{number}-{index}" for index in range(100))
            active.update(ids)
            key = service.consolidation.admit_turn("s", None, "synthetic")
            assert service.consolidation.complete_turn(
                key, "synthetic", ids, "digest", "2026-01-01"
            )
        plan = service.consolidation.plan("s", frozenset(active))
        assert len(plan.turns) == 2 and len(plan.entry_ids) == 200
        job = service.consolidation.admit_job(plan, remote=False)
        service.commit_batch(
            "s", plan.entry_ids, expected_revision=0, expected_checkpoint_version=0, job_key=job
        )
        assert len(service.unprocessed("s", tuple(active - set(plan.entry_ids)))) == 200
        assert service.stats().consolidation_turns_pending == 2


def to_schema3(config):
    with sqlite3.connect(config.db_path) as conn:
        for table in ("consolidation_claims", "consolidation_jobs", "consolidation_turns"):
            conn.execute(f"DROP TABLE {table}")
        conn.execute("ALTER TABLE recall_contexts DROP COLUMN native_entry_id")
        conn.execute("UPDATE meta SET value='3' WHERE key='schema'")


@pytest.mark.parametrize("fail", [False, True])
def test_schema4_migration_atomic_and_preserves_old_memory(tmp_path, monkeypatch, fail):
    config = config_for(tmp_path)
    with MemoryService(config) as service:
        service.facts.add("p", "existing synthetic memory")
        service.initialize_session("s", "old-boundary")
    to_schema3(config)
    if fail:
        monkeypatch.setattr(db_module, "_M4_SCHEMA", (*db_module._M4_SCHEMA, "INVALID SQL"))
        with pytest.raises(MemoryFailure):
            MemoryService(config)
        with sqlite3.connect(config.db_path) as conn:
            assert conn.execute("SELECT value FROM meta WHERE key='schema'").fetchone()[0] == "3"
            assert "native_entry_id" not in {
                row[1] for row in conn.execute("PRAGMA table_info(recall_contexts)")
            }
            assert not conn.execute(
                "SELECT 1 FROM sqlite_master WHERE name='consolidation_jobs'"
            ).fetchone()
    else:
        with MemoryService(config) as service:
            assert service.facts.list()[0].content == "existing synthetic memory"
            assert service.checkpoint("s").last_entry_id == "old-boundary"
            assert service.stats().consolidation_jobs == 0
