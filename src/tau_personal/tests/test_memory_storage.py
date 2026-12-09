"""M1 contracts: local-only synthetic records, actual SQLite FTS5 and transactions."""

import inspect
import json
import os
import sqlite3
from dataclasses import asdict, replace

import pytest

from tau_personal.memory import (
    EpisodeInput,
    FactInput,
    FactStore,
    MemoryCode,
    MemoryConfig,
    MemoryFailure,
    MemoryScope,
    MemoryService,
)
from tau_personal.memory.config import env_or
from tau_personal.memory.search import _fts_query


@pytest.fixture
def config(tmp_path):
    return MemoryConfig(
        tmp_path / "shared", MemoryScope("owner-a", tmp_path / "workspace"), enabled=True
    )


@pytest.fixture
def memory(config):
    with MemoryService(config) as service:
        yield service


def test_disabled_has_no_files(config):
    with pytest.raises(MemoryFailure) as failure:
        MemoryService(replace(config, enabled=False))
    assert failure.value.code == MemoryCode.DISABLED
    assert not config.root.exists()


def test_fact_contract_all_methods_and_fts_triggers(memory):
    store = memory.facts
    assert isinstance(store, FactStore)
    item = store.add(" Project ", "Prefers amber notebooks")
    assert item.subject == "project"
    assert item.source == "user" and item.version == 1
    assert store.search("amber") == (item,)
    assert store.search_with_ids("notebooks")[0].id == item.id
    assert store.list() == (item,)
    assert store.contains(" PROJECT ", " PREFERS AMBER NOTEBOOKS ")
    assert store.update(item.id, "Prefers blue notebooks", expected_version=1)
    assert not store.search("amber")
    updated = store.search("blue")[0]
    assert updated.id == item.id and updated.version == 2
    assert store.delete(item.id, expected_version=2)
    assert not store.search_with_ids("blue")
    assert not store.update(99999, "unknown")
    assert not store.delete(99999)
    assert not store.contains("project", "Prefers blue notebooks")
    assert not store.list()
    source = inspect.getsource(inspect.getmodule(test_fact_contract_all_methods_and_fts_triggers))
    methods = [
        name
        for name, value in vars(FactStore).items()
        if not name.startswith("_") and callable(value)
    ]
    assert all(f".{method}(" in source for method in methods)


@pytest.mark.parametrize(
    "query",
    [
        "黑咖啡",
        "阿历克斯",
        "Alex 咖啡",
        "Alex咖啡",
        "Alex AND Bob",
        "OR NOT NEAR",
        "咖啡 OR 黑咖啡",
        "x' OR 1=1 --",
    ],
)
def test_cjk_queries_are_safe(memory, query):
    fact = memory.facts.add("饮品", "阿历克斯喜欢早上喝黑咖啡")
    result = memory.facts.search(query)
    if "咖啡" in query or query == "阿历克斯":
        assert result == (fact,)
    else:
        assert not result


def test_unicode_tokens_english_exact_and_cjk_ranking(memory):
    assert _fts_query("HELLO_world AND 薬剤師") == "hello OR world OR and OR 薬剤師*"
    assert _fts_query("Äpfel ПРИВЕТ") == "äpfel OR привет"
    assert _fts_query("Alex中") == "alex中*"
    item = memory.facts.add("mixed", "Äpfel Привет")
    assert memory.facts.search("Äpfel") == (item,)
    assert memory.facts.search("ПРИВЕТ") == (item,)
    memory.facts.add("other", "builder")
    assert not memory.facts.search("build")
    exact = memory.facts.add("drink", "咖啡")
    substring = memory.facts.add("drink", "早上喝黑咖啡")
    hits = memory.facts.search("咖啡")
    assert hits[0].id == exact.id
    assert substring.id in [fact.id for fact in hits]
    assert not memory.facts.search("!!! 2+2 _")


def test_contains_full_table_and_unicode_dedup(memory):
    oldest = memory.facts.add(" ÜBER ", " ÄÖÜ ")
    for i in range(205):
        memory.facts.add("project", f"synthetic project fact {i}")
    assert memory.facts.contains("über", " äöü ")
    assert memory.facts.add("über", "äöü").id == oldest.id
    assert memory.stats().facts == 206
    assert len(memory.facts.list()) == 200


def test_episode_contract_dates_relevance_delete_no_update(memory):
    episode = memory.episodes.add("2026-01-03", "项目中确定使用黑咖啡标签")
    assert memory.episodes.search("黑咖啡") == (episode,)
    assert memory.episodes.search_with_ids("咖啡")[0].id == episode.id
    newer = memory.episodes.add("2026-01-04", "another project choice")
    assert memory.episodes.search("") == (newer, episode)
    assert not memory.episodes.search("!!! 1+1")
    assert memory.episodes.add("2026-01-03", "项目中确定使用黑咖啡标签").id == episode.id
    assert not hasattr(memory.episodes, "update")
    assert memory.episodes.delete(episode.id)
    assert not memory.episodes.search_with_ids("咖啡")
    assert not memory.episodes.delete(episode.id)
    with pytest.raises(MemoryFailure):
        memory.episodes.add("20260103", "invalid day")
    with pytest.raises(MemoryFailure):
        memory.episodes.add("2026-02-30", "invalid day")


def test_cas_manual_correction_and_id_not_reused(memory):
    first = memory.facts.add("color", "amber")
    memory.facts.update(first.id, "blue", subject="palette", expected_version=1)
    with pytest.raises(MemoryFailure) as failure:
        memory.facts.update(first.id, "stale", expected_version=1)
    assert failure.value.code == MemoryCode.CONFLICT
    with pytest.raises(MemoryFailure):
        memory.facts.delete(first.id, expected_version=1)
    other = memory.facts.add("palette", "green")
    with pytest.raises(MemoryFailure):
        memory.facts.update(first.id, "green")
    assert memory.facts.search("blue")[0].subject == "palette"
    memory.facts.delete(other.id)
    assert memory.facts.add("palette", "red").id > other.id


def test_scope_same_owner_canonical_workspace_independent_of_frontend(config):
    alias = replace(
        config, scope=MemoryScope("owner-a", config.scope.workspace / ".." / "workspace")
    )
    assert config.db_path == alias.db_path
    with MemoryService(config) as left, MemoryService(alias) as right:
        item = left.facts.add("project", "shared across frontends")
        assert right.facts.search("frontends") == (item,)
    for scope in (
        MemoryScope("owner-b", config.scope.workspace),
        MemoryScope("owner-a", config.scope.workspace / "other"),
    ):
        isolated = replace(config, scope=scope)
        assert isolated.db_path != config.db_path
        with MemoryService(isolated) as service:
            assert not service.facts.list()


def test_wal_permissions_external_content_and_mirror(memory, config):
    assert config.directory.stat().st_mode & 0o077 == 0
    assert config.db_path.stat().st_mode & 0o077 == 0
    fact = memory.facts.add("project", "local mirror fact")
    episode = memory.episodes.add("2026-01-01", "local episode")
    data = config.mirror_path.read_text()
    assert f"f{fact.id}" in data and f"e{episode.id}" in data
    assert "local mirror fact" in data and "local episode" in data
    assert config.mirror_path.stat().st_mode & 0o077 == 0
    before = config.mirror_path.stat().st_mtime_ns
    assert not memory.refresh_mirror()
    assert config.mirror_path.stat().st_mtime_ns == before
    with sqlite3.connect(config.db_path) as conn:
        assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        sql = conn.execute("SELECT sql FROM sqlite_master WHERE name='facts_fts'").fetchone()[0]
        assert "content=facts" in sql
        assert (
            len(conn.execute("SELECT name FROM sqlite_master WHERE type='trigger'").fetchall()) == 5
        )
    metadata = memory.stats_data()
    assert metadata == asdict(memory.stats())
    assert "local mirror fact" not in json.dumps(metadata)
    assert not metadata["mirror_pending"]


def test_batch_atomic_replay_checkpoint_and_processed_entries(memory, config):
    checkpoint = memory.initialize_session("session-1", "opt-in-boundary")
    assert checkpoint.last_entry_id == "opt-in-boundary"
    assert memory.initialize_session("session-1", "do-not-reset") == checkpoint
    entries = ("user-entry-1", "assistant-entry-1")
    arguments = dict(
        facts=(FactInput("project", "chooses SQLite"),),
        episodes=(EpisodeInput("2026-01-01", "chose a local backend"),),
        expected_revision=0,
        expected_checkpoint_version=0,
    )
    result = memory.commit_batch("session-1", entries, **arguments)
    assert (result.facts_added, result.episodes_added, result.checkpoint_version) == (1, 1, 1)
    assert not memory.unprocessed("session-1", entries)
    assert memory.unprocessed("session-1", (*entries, "new-entry")) == ("new-entry",)
    assert memory.checkpoint("session-1").last_entry_id == entries[-1]
    with MemoryService(config) as reopened:
        assert reopened.commit_batch("session-1", entries, **arguments).replayed
        assert reopened.stats().facts == 1 and reopened.stats().episodes == 1
        assert reopened.checkpoint("session-1").version == 1
        with pytest.raises(MemoryFailure):
            reopened.commit_batch(
                "session-1",
                entries,
                **{**arguments, "facts": (FactInput("project", "different result"),)},
            )
        with pytest.raises(MemoryFailure):
            reopened.commit_batch(
                "session-1",
                ("assistant-entry-1", "different-entry"),
                expected_revision=1,
                expected_checkpoint_version=1,
            )


def test_mid_batch_failure_rolls_back_data_fts_and_checkpoint(memory, config):
    memory.initialize_session("s", None)
    with sqlite3.connect(config.db_path) as conn:
        conn.execute(
            "CREATE TRIGGER reject_episode BEFORE INSERT ON episodes "
            "BEGIN SELECT RAISE(ABORT, 'PRIVATE synthetic failure'); END"
        )
    with pytest.raises(MemoryFailure) as failure:
        memory.commit_batch(
            "s",
            ("u", "a"),
            facts=(FactInput("p", "atomic orange"),),
            episodes=(EpisodeInput("2026-01-01", "abort"),),
            expected_revision=0,
            expected_checkpoint_version=0,
        )
    assert "PRIVATE" not in str(failure.value)
    assert not memory.facts.search("orange")
    assert not memory.facts.list() and not memory.episodes.recent()
    assert memory.stats().batches == memory.stats().processed_entries == 0
    assert memory.stats().revision == 0
    assert memory.checkpoint("s").version == 0
    assert memory.unprocessed("s", ("u", "a")) == ("u", "a")


def test_stale_batch_and_deleted_fingerprint_do_not_resurrect(memory):
    memory.initialize_session("s", None)
    fact = memory.facts.add("project", "old choice")
    revision = memory.stats().revision
    memory.facts.delete(fact.id)
    inputs = (FactInput("project", "old choice"),)
    with pytest.raises(MemoryFailure):
        memory.commit_batch(
            "s", ("u", "a"), facts=inputs, expected_revision=revision, expected_checkpoint_version=0
        )
    result = memory.commit_batch(
        "s",
        ("u", "a"),
        facts=inputs,
        expected_revision=memory.stats().revision,
        expected_checkpoint_version=0,
    )
    assert result.facts_added == 0
    assert not memory.facts.list()
    # Explicit user intent, unlike automatic consolidation, can revive the value.
    revived = memory.facts.add("project", "old choice")
    assert revived.id > fact.id


def test_correction_suppresses_old_value_and_episode_deletion(memory):
    memory.initialize_session("s", None)
    fact = memory.facts.add("palette", "amber")
    memory.facts.update(fact.id, "blue")
    episode = memory.episodes.add("2026-01-01", "old decision")
    memory.episodes.delete(episode.id)
    result = memory.commit_batch(
        "s",
        ("u", "a"),
        facts=(FactInput("palette", "amber"),),
        episodes=(EpisodeInput("2026-01-01", "old decision"),),
        expected_revision=memory.stats().revision,
        expected_checkpoint_version=0,
    )
    assert result.facts_added == result.episodes_added == 0
    assert not memory.facts.search("amber")
    assert memory.facts.search("blue")[0].id == fact.id
    assert not memory.episodes.recent()


def test_replay_after_deletion_is_metadata_only(memory):
    memory.initialize_session("s", None)
    args = dict(
        facts=(FactInput("p", "do not resurrect"),),
        expected_revision=0,
        expected_checkpoint_version=0,
    )
    memory.commit_batch("s", ("u", "a"), **args)
    memory.facts.delete(memory.facts.list()[0].id)
    assert memory.commit_batch("s", ("u", "a"), **args).replayed
    assert not memory.facts.list()


def test_export_failure_is_durable_dirty_and_repair_not_replay(memory, config, monkeypatch):
    original = os.replace

    def denied(*args):
        raise PermissionError("PRIVATE path")

    monkeypatch.setattr(os, "replace", denied)
    memory.initialize_session("s", None)
    result = memory.commit_batch(
        "s",
        ("u", "a"),
        facts=(FactInput("p", "already committed"),),
        expected_revision=0,
        expected_checkpoint_version=0,
    )
    assert result.facts_added == 1
    assert memory.stats().mirror_pending
    assert not tuple(config.directory.glob(".memory-*"))
    monkeypatch.setattr(os, "replace", original)
    with MemoryService(config) as reopened:
        assert not reopened.stats().mirror_pending
        assert reopened.stats().batches == 1
        assert reopened.checkpoint("s").version == 1
        assert "already committed" in config.mirror_path.read_text()
        config.mirror_path.write_text("stale file")
        assert reopened.refresh_mirror()
        assert "already committed" in config.mirror_path.read_text()


def test_schema_and_scope_fail_closed_after_copy(memory, config):
    with sqlite3.connect(config.db_path) as conn:
        conn.execute("UPDATE meta SET value='wrong-owner' WHERE key='scope'")
    with pytest.raises(MemoryFailure) as failure:
        MemoryService(config)
    assert failure.value.code == MemoryCode.SCOPE_MISMATCH
    with sqlite3.connect(config.db_path) as conn:
        conn.execute("UPDATE meta SET value=? WHERE key='scope'", (config.scope.binding,))
        conn.execute("UPDATE meta SET value='999' WHERE key='schema'")
    with pytest.raises(MemoryFailure) as failure:
        MemoryService(config)
    assert failure.value.code == MemoryCode.SCHEMA


@pytest.mark.parametrize("leaf", ["memory.db", "memory.db-wal", "memory.db-shm", "MEMORY.md"])
def test_reject_symlink_files(config, tmp_path, leaf):
    config.directory.mkdir(parents=True, mode=0o700)
    target = tmp_path / "unrelated"
    target.write_text("do not modify")
    (config.directory / leaf).symlink_to(target)
    with pytest.raises(MemoryFailure) as failure:
        MemoryService(config)
    assert failure.value.code == MemoryCode.UNSAFE_PATH
    assert target.read_text() == "do not modify"


def test_mirror_symlink_does_not_invalidate_committed_data(memory, config, tmp_path):
    target = tmp_path / "unrelated"
    target.write_text("unchanged")
    config.mirror_path.unlink()
    config.mirror_path.symlink_to(target)
    memory.facts.add("p", "safe commit")
    assert target.read_text() == "unchanged"
    assert memory.stats().mirror_pending


@pytest.mark.parametrize("id", [0, -1, True, 2**63, "1"])
def test_invalid_ids_safe_failures(memory, id):
    with pytest.raises(MemoryFailure) as failure:
        memory.facts.delete(id)
    assert str(failure.value) == "memory:invalid"


def test_invalid_arguments_and_hidden_repr(memory, config):
    for operation in (
        lambda: memory.facts.add("", "x"),
        lambda: memory.facts.search("x" * 4001),
        lambda: memory.facts.search(" ".join(f"word{index}" for index in range(33))),
        lambda: memory.facts.search("aa".join(chr(0x4E00 + i) * 2 for i in range(33))),
        lambda: memory.facts.list(201),
        lambda: memory.facts.add("p", "a\x00b"),
        lambda: memory.facts.add("p", "bad\ud800"),
        lambda: memory.commit_batch(
            "s", ("u", "u"), expected_revision=0, expected_checkpoint_version=0
        ),
    ):
        with pytest.raises(MemoryFailure):
            operation()
    assert "owner-a" not in repr(config)
    assert str(config.root) not in repr(config)
    assert "PRIVATE" not in repr(memory.facts.add("PRIVATE", "PRIVATE fact"))
    memory.close()
    memory.close()
    with pytest.raises(MemoryFailure) as failure:
        memory.stats()
    assert failure.value.code == MemoryCode.CLOSED


@pytest.mark.parametrize("value", ["", "  ", "\t\n"])
def test_env_or_empty_fallback(monkeypatch, value):
    monkeypatch.setenv("TAU_MEMORY_TEST", value)
    assert env_or("TAU_MEMORY_TEST", "default") == "default"
    monkeypatch.setenv("TAU_MEMORY_TEST", " selected ")
    assert env_or("TAU_MEMORY_TEST", "default") == "selected"
