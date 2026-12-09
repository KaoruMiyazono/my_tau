"""M2 core mutations/rule confirmation are durable and frontend independent."""

import sqlite3

import pytest

from tau_personal.memory import MemoryConfig, MemoryScope, MemoryService
from tau_personal.memory import db as db_module
from tau_personal.memory.models import MemoryCode, MemoryFailure, Mutation
from tau_personal.runtime.memory_commands import cap_result, parse_command


@pytest.fixture
def config(tmp_path):
    return MemoryConfig(tmp_path / "shared", MemoryScope("logical-owner", tmp_path / "work"), True)


def test_mutation_ledger_replay_cannot_resurrect_deleted_save(config):
    request = Mutation("save", subject="project", content="SQLite choice")
    with MemoryService(config) as service:
        saved = service.mutate(request, key="client:1")
        service.mutate(Mutation("delete", id=saved.id, version=1), key="client:2")
    with MemoryService(config) as service:
        result = service.mutate(request, key="client:1")
        assert result.replayed and not service.facts.list()
        with pytest.raises(MemoryFailure) as error:
            service.mutate(Mutation("save", subject="p", content="different"), key="client:1")
        assert error.value.code == MemoryCode.CONFLICT
        assert service.stats().mutations == 2
        with sqlite3.connect(config.db_path) as conn:
            row = conn.execute("SELECT result FROM mutations WHERE key='client:1'").fetchone()[0]
            assert "SQLite choice" not in row


def test_mutation_cas_update_delete_replay(config):
    with MemoryService(config) as service:
        first = service.mutate(Mutation("save", subject="p", content="amber"), key="save")
        update = Mutation("update", id=first.id, version=1, content="blue")
        assert service.mutate(update, key="update").version == 2
        assert service.mutate(update, key="update").replayed
        with pytest.raises(MemoryFailure):
            service.mutate(update, key="new-stale-update")
        assert service.facts.search("blue")[0].version == 2
        assert not service.facts.search("amber")
        assert service.mutate(Mutation("delete", id=first.id, version=2), key="delete").changed
        assert service.mutate(Mutation("delete", id=first.id, version=2), key="delete").replayed


def test_propose_confirm_cancel_rules_persistent_and_only_confirmed_mirror(config):
    with MemoryService(config) as service:
        proposal = service.mutate(
            Mutation("propose_rule", kind="rule", content="回答优先简洁"), key="rule"
        )
        assert proposal.kind == "proposal"
        assert "回答优先简洁" not in service.rules_text()
        assert "回答优先简洁" not in (config.directory / "learned_rules.md").read_text()
    with MemoryService(config) as other_frontend:
        assert other_frontend.proposals()[0].rule == "回答优先简洁"
        confirmed = other_frontend.mutate(
            Mutation("confirm_rule", kind="rule", id=proposal.id), key="confirm"
        )
        assert confirmed.kind == "rule"
        assert other_frontend.rules()[0].id == confirmed.id
        assert other_frontend.rules()[0].rule == "回答优先简洁"
        assert "回答优先简洁" not in repr(other_frontend.rules()[0])
        assert other_frontend.stats().rules == 1 and other_frontend.stats().pending_rules == 0
        assert "回答优先简洁" in (config.directory / "learned_rules.md").read_text()
        assert not other_frontend.mutate(
            Mutation("confirm_rule", kind="rule", id=proposal.id), key="confirm-again"
        ).changed
        cancelled = other_frontend.mutate(
            Mutation("propose_rule", kind="rule", content="未确认候选"), key="rule2"
        )
        other_frontend.mutate(Mutation("cancel_rule", kind="rule", id=cancelled.id), key="cancel")
        with pytest.raises(MemoryFailure):
            other_frontend.mutate(
                Mutation("confirm_rule", kind="rule", id=cancelled.id), key="late-confirm"
            )
        assert "未确认候选" not in other_frontend.rules_text()


def test_rule_character_cap_transactional_and_multiline_rejected(config):
    with MemoryService(config) as service:
        for number in range(3):
            rule = str(number) + "合" * 1999
            proposal = service.mutate(Mutation("propose_rule", kind="rule", content=rule))
            service.mutate(Mutation("confirm_rule", kind="rule", id=proposal.id))
        proposal = service.mutate(Mutation("propose_rule", kind="rule", content="满" * 2000))
        with pytest.raises(MemoryFailure):
            service.mutate(Mutation("confirm_rule", kind="rule", id=proposal.id))
        assert len(service.rules_text()) <= 8000 and service.stats().rules == 3
        assert service.stats().pending_rules == 1
        for value in ["new\n## heading", "a\rb", "a\tb", ""]:
            with pytest.raises(MemoryFailure):
                service.mutate(Mutation("propose_rule", kind="rule", content=value))


def test_v1_migration_preserves_data_checkpoint_and_ftss(config):
    with MemoryService(config) as service:
        service.facts.add("p", "old fact")
        service.initialize_session("s", "boundary")
    with sqlite3.connect(config.db_path) as conn:
        for table in (
            "consolidation_claims",
            "consolidation_jobs",
            "consolidation_turns",
            "recall_contexts",
            "gate_calls",
            "auto_policy",
            "mutations",
            "rule_proposals",
            "rules",
        ):
            conn.execute(f"DROP TABLE {table}")
        conn.execute("UPDATE meta SET value='1' WHERE key='schema'")
    with MemoryService(config) as service:
        assert service.facts.search("old")[0].content == "old fact"
        assert service.checkpoint("s").last_entry_id == "boundary"
        assert service.stats().rules == 0
    with sqlite3.connect(config.db_path) as conn:
        assert conn.execute("SELECT value FROM meta WHERE key='schema'").fetchone()[0] == "4"


def test_v1_migration_failure_rolls_back(config, monkeypatch):
    with MemoryService(config):
        pass
    with sqlite3.connect(config.db_path) as conn:
        for table in (
            "consolidation_claims",
            "consolidation_jobs",
            "consolidation_turns",
            "recall_contexts",
            "gate_calls",
            "auto_policy",
            "mutations",
            "rule_proposals",
            "rules",
        ):
            conn.execute(f"DROP TABLE {table}")
        conn.execute("UPDATE meta SET value='1' WHERE key='schema'")
    monkeypatch.setattr(db_module, "_M2_SCHEMA", (*db_module._M2_SCHEMA, "BAD SQL"))
    with pytest.raises(MemoryFailure):
        MemoryService(config)
    with sqlite3.connect(config.db_path) as conn:
        assert conn.execute("SELECT value FROM meta WHERE key='schema'").fetchone()[0] == "1"
        assert not conn.execute("SELECT name FROM sqlite_master WHERE name='rules'").fetchone()


@pytest.mark.parametrize(
    "value",
    [
        "delete f1",
        "delete e1 v2",
        "confirm p0",
        "confirm true",
        "list extra",
        "path",
        "save missing separator",
        "rule",
        "unknown",
    ],
)
def test_command_validation(value):
    with pytest.raises(MemoryFailure):
        parse_command(value)


def test_cap_line_boundary_and_single_line():
    lines = "123456789\n" * 3000
    result = cap_result(lines)
    assert len(result) <= 24000 and "裁剪" in result
    assert result.split("\n[结果")[0].endswith("123456789")
    single = cap_result("x" * 30000)
    assert 22000 < len(single) <= 24000 and single.startswith("x")
