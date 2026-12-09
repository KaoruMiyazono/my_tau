"""M5 fresh-session evidence controls, not scripted-answer semantic evaluation."""

import ast
import json
from dataclasses import replace
from pathlib import Path

import pytest

from tau_agent.messages import ToolCall, Usage
from tau_ai import FakeProvider
from tau_personal.application import cli
from tau_personal.memory import MemoryScope, MemoryService, Mutation
from tau_personal.runtime.host import CodingSessionHost
from tau_personal.runtime.memory_consolidation import ConsolidationClient
from tau_personal.runtime.memory_gate import GateClient
from tau_personal.tests.test_config_cli import config_file
from tau_personal.tests.test_host import done
from tau_personal.tests.test_memory_consolidation import Picker, drain, enabled
from tau_personal.tests.test_memory_recall import allow, auto_settings

OLD = "PineProject adopted SOURCE_ORCHID."
NEW = "PineProject adopted SOURCE_CEDAR."
QUESTION = "PineProject current choice?"


def gate_event(query="PineProject", *, retrieve=True):
    event = done(json.dumps({"retrieve": retrieve, "query": query}))
    event.message.usage = Usage(input=3, output=2, total_tokens=5)
    return event


@pytest.mark.anyio
@pytest.mark.parametrize(
    "case",
    [
        "recall",
        "corrected_unreviewed",
        "corrected_allowed",
        "deleted",
        "invented",
        "arithmetic_skip",
        "arithmetic_invalid",
        "punctuation_invalid",
    ],
)
async def test_fresh_session_recall_stale_invented_and_nonmemory_controls(tmp_path, case):
    cfg = auto_settings(tmp_path)
    with MemoryService(cfg.memory) as service:
        fact = allow(service, content=OLD)
        allow(service, content="PineProject synthetic episode.", kind="episode")
    first_main = FakeProvider([[done("scripted placeholder, not an evaluation answer")]])
    first = await CodingSessionHost.open(
        cfg, first_main, gate=GateClient(FakeProvider([[gate_event()]]), cfg.model), fresh=True
    )
    try:
        await first.execute("prompt", QUESTION)
        old_sid = first.session.session_id
        old_projection = tuple(first.session.messages)
        assert OLD in first_main.calls[0][2][0].text
    finally:
        await first.aclose()
    with MemoryService(cfg.memory) as service:
        if case.startswith("corrected"):
            service.facts.update(fact.id, NEW, expected_version=1)
            if case == "corrected_allowed":
                service.mutate(
                    Mutation(
                        "set_recall", id=fact.id, version=2, category="project", recall_allowed=True
                    )
                )
        elif case == "deleted":
            service.facts.delete(fact.id, expected_version=1)
        # Keep the episode eligible: an empty fact result must not mean a gate
        # never ran. Tokenless fallbacks must not use recent episodes either.
        before = service.stats()
    query = (
        "3+5"
        if case.startswith("arithmetic")
        else "!!!"
        if case == "punctuation_invalid"
        else "NonexistentProject invented choice?"
        if case == "invented"
        else QUESTION
    )
    gate_reply = (
        done("invalid JSON")
        if case.endswith("invalid")
        else gate_event(
            "NonexistentProject" if case == "invented" else "PineProject",
            retrieve=case != "arithmetic_skip",
        )
    )
    gate, main = (
        FakeProvider([[gate_reply]]),
        FakeProvider([[done("another scripted placeholder")]]),
    )
    fresh = await CodingSessionHost.open(cfg, main, gate=GateClient(gate, cfg.model), fresh=True)
    try:
        assert fresh.session.session_id != old_sid and not fresh.session.messages
        static = fresh.session.system_prompt
        assert (await fresh.execute("prompt", query)).ok
        assert len(main.calls) == len(gate.calls) == 1
        assert len(main.calls[0][2]) == len(gate.calls[0][2]) == 1
        assert gate.calls[0][2][0].text == query and gate.calls[0][3] == []
        assert OLD not in gate.calls[0][1] and NEW not in gate.calls[0][1]
        assert gate.session_ids == [None]
        incoming = main.calls[0][2][0].text
        assert incoming.endswith(query) and fresh.session.system_prompt == static
        if case == "recall":
            assert OLD in incoming and NEW not in incoming
        elif case == "corrected_allowed":
            assert NEW in incoming and OLD not in incoming
        else:
            assert OLD not in incoming and NEW not in incoming
        expected_prefix = case in {"recall", "corrected_allowed", "corrected_unreviewed", "deleted"}
        # Unchanged authorized episode can still be recalled after fact deletion.
        assert ("<recalled_memory" in incoming) is expected_prefix
        if case.startswith("arithmetic") or case in {"invented", "punctuation_invalid"}:
            assert incoming == query and "synthetic episode" not in incoming
        assert any(OLD in message.text for message in old_projection)
        with MemoryService(cfg.memory) as service:
            after = service.stats()
            assert after.gate_requests == before.gate_requests + 1
            assert after.recalls_prepared == before.recalls_prepared + int(expected_prefix)
            assert after.consolidation_requests == 0
    finally:
        await fresh.aclose()


@pytest.mark.anyio
async def test_consolidation_to_unreviewed_to_explicit_authorization_to_fresh_recall(tmp_path):
    cfg = enabled(tmp_path)
    events = [done("producer placeholder") for _ in range(4)]
    for event in events:
        event.message.usage = Usage(input=11, output=7, total_tokens=18)
    main, aux = FakeProvider([[event] for event in events]), Picker()
    producer = await CodingSessionHost.open(
        cfg,
        main,
        consolidator=ConsolidationClient(aux, cfg.model),
        allow_consolidation=True,
        fresh=True,
    )
    try:
        for number in range(4):
            await producer.execute("prompt", f"我偏好 Alpha {number}。")
        await drain(producer)
        assert len(main.calls) == 4 and len(aux.calls) == 1
        assert producer.session.session_stats.input_tokens == 44
        assert producer.session.session_stats.output_tokens == 28
        with MemoryService(cfg.memory) as service:
            facts = service.facts.list()
            reviewed = facts[0]
            assert service.stats().consolidation_requests == 1
            assert service.stats().consolidation_with_usage == 0
            assert service.stats().gate_requests == 0
            assert not service.recall.has_eligible()
            assert all(fact.source == "consolidation" for fact in facts)
    finally:
        await producer.aclose()
    consumer_cfg = replace(
        cfg,
        data_dir=tmp_path / "other-frontend",
        memory=replace(cfg.memory, auto_recall=True, consolidation_enabled=False),
    )
    gate = FakeProvider([[gate_event("Alpha")]])
    consumer_main = FakeProvider(
        [
            [done("unreviewed must not be supplied")],
            [
                done(
                    calls=[
                        ToolCall(
                            id="model-search",
                            name="memory_manage",
                            arguments={"action": "search", "query": "Alpha"},
                        )
                    ],
                    reason="toolUse",
                )
            ],
            [done("authorized-only tool result placeholder")],
        ]
    )
    consumer = await CodingSessionHost.open(
        consumer_cfg, consumer_main, gate=GateClient(gate, cfg.model), fresh=True
    )
    try:
        await consumer.execute("prompt", "Alpha preference?")
        assert not gate.calls and consumer_main.calls[0][2][0].text == "Alpha preference?"
        await consumer.memory.call(
            lambda service: service.mutate(
                Mutation(
                    "set_recall",
                    id=reviewed.id,
                    version=reviewed.version,
                    category="preference",
                    recall_allowed=True,
                )
            )
        )
        await consumer.execute("new")
        await consumer.execute("prompt", "Alpha preference?")
        assert len(gate.calls) == 1
        assert len(consumer_main.calls[1][2]) == 1  # New native session, no producer/previous turn.
        assert reviewed.content in consumer_main.calls[1][2][0].text
        tool_result = next(
            message for message in consumer_main.calls[2][2] if message.role == "toolResult"
        )
        payload = json.loads(tool_result.text)
        assert payload["scope"] == "model_authorized_only"
        assert [row["id"] for row in payload["matches"]] == [reviewed.id]
        for fact in facts:
            if fact.id != reviewed.id:
                assert fact.content not in "\n".join(
                    message.text for message in consumer_main.calls[2][2]
                )
        assert not consumer.session.resource_diagnostics
        with MemoryService(cfg.memory) as service:
            assert (
                service.stats().consolidation_requests == 1 and service.stats().gate_requests == 1
            )
            assert service.stats().gate_input_tokens == 3
            assert service.stats().gate_output_tokens == 2
            assert not service.rules() and not service.proposals()
    finally:
        await consumer.aclose()
    assert len(aux.calls) == 1


@pytest.mark.anyio
@pytest.mark.parametrize("dimension", ["owner", "workspace"])
async def test_native_scope_isolation_precedes_auxiliary_gate(tmp_path, dimension):
    cfg = auto_settings(tmp_path)
    with MemoryService(cfg.memory) as service:
        allow(service, content=OLD)
    workspace = tmp_path / "other-workspace" if dimension == "workspace" else cfg.cwd
    workspace.mkdir(exist_ok=True)
    other = replace(
        cfg,
        cwd=workspace,
        data_dir=tmp_path / "other-state",
        memory=replace(
            cfg.memory,
            scope=MemoryScope(
                "different-owner" if dimension == "owner" else cfg.memory.scope.owner, workspace
            ),
        ),
    )
    main, gate = FakeProvider([[done()]]), FakeProvider([])
    host = await CodingSessionHost.open(other, main, gate=GateClient(gate, other.model), fresh=True)
    try:
        await host.execute("prompt", QUESTION)
        assert not gate.calls and main.calls[0][2][0].text == QUESTION
        assert other.memory.db_path != cfg.memory.db_path
        assert await host.memory.call(lambda service: service.stats().facts) == 0
    finally:
        await host.aclose()


@pytest.mark.anyio
async def test_consolidation_mirror_failure_repairs_without_paid_regeneration(
    tmp_path, monkeypatch
):
    cfg = enabled(tmp_path)
    aux = Picker()
    host = await CodingSessionHost.open(
        cfg,
        FakeProvider([[done()] for _ in range(4)]),
        consolidator=ConsolidationClient(aux, cfg.model),
        allow_consolidation=True,
    )
    try:

        def broken(_service):
            raise OSError("synthetic mirror failure")

        with monkeypatch.context() as patch:
            patch.setattr(MemoryService, "refresh_mirror", broken)
            for index in range(4):
                await host.execute("prompt", f"我偏好 Alpha {index}。")
            await drain(host)
            stats = await host.memory.call(lambda service: service.stats())
            assert stats.facts == 4 and stats.batches == 1 and stats.processed_entries == 8
            assert stats.mirror_pending and stats.consolidation_unresolved == 0
    finally:
        await host.aclose()
    with MemoryService(cfg.memory) as service:
        assert not service.stats().mirror_pending
        assert len(service.facts.search("Alpha")) == 4
        assert service.checkpoint(host.session.session_id).version == 1
        assert "我偏好 Alpha" in cfg.memory.mirror_path.read_text(encoding="utf-8")
        assert service.stats().consolidation_jobs == 1
    assert len(aux.calls) == 1


@pytest.mark.anyio
async def test_tampered_markdown_is_not_imported_as_authoritative_fact_or_rule(tmp_path):
    cfg = auto_settings(tmp_path)
    with MemoryService(cfg.memory) as service:
        allow(service, content=OLD)
        proposal = service.mutate(
            Mutation("propose_rule", kind="rule", content="合成规则：回答先给短结论")
        )
        service.mutate(Mutation("confirm_rule", kind="rule", id=proposal.id))
    cfg.memory.mirror_path.write_text("MIRROR_FACT_MARKER", encoding="utf-8")
    (cfg.memory.directory / "learned_rules.md").write_text("MIRROR_RULE_MARKER", encoding="utf-8")
    main, gate = FakeProvider([]), FakeProvider([])
    host = await CodingSessionHost.open(cfg, main, gate=GateClient(gate, cfg.model), fresh=True)
    try:
        assert "合成规则：回答先给短结论" in host.session.system_prompt
        assert "MIRROR_RULE_MARKER" not in host.session.system_prompt
        assert "MIRROR_FACT_MARKER" not in host.session.system_prompt
        with MemoryService(cfg.memory) as service:
            assert [fact.content for fact in service.facts.list()] == [OLD]
            assert len(service.rules()) == 1 and not service.proposals()
        assert "MIRROR" not in cfg.memory.mirror_path.read_text(encoding="utf-8")
        assert "MIRROR" not in (cfg.memory.directory / "learned_rules.md").read_text(
            encoding="utf-8"
        )
        assert not main.calls and not gate.calls
    finally:
        await host.aclose()


@pytest.mark.anyio
async def test_gate_recall_and_consolidation_share_native_turn_without_reingesting_prefix(tmp_path):
    cfg = enabled(tmp_path)
    cfg = replace(cfg, memory=replace(cfg.memory, auto_recall=True))
    remembered = "Alpha ordinary ORIGINAL_MEMORY_MARKER"
    with MemoryService(cfg.memory) as service:
        old = allow(service, content=remembered)
    originals = [f"我偏好 Alpha {name}。" for name in ("Larch", "Cedar", "Orchid", "Maple")]
    main, gate, aux = (
        FakeProvider([[done("placeholder")] for _ in originals]),
        FakeProvider([[gate_event("Alpha")] for _ in originals]),
        Picker(),
    )
    host = await CodingSessionHost.open(
        cfg,
        main,
        gate=GateClient(gate, cfg.model),
        consolidator=ConsolidationClient(aux, cfg.model),
        allow_consolidation=True,
        fresh=True,
    )
    try:
        system = host.session.system_prompt
        for original in originals:
            await host.execute("prompt", original)
        await drain(host)
        assert len(main.calls) == len(gate.calls) == 4 and len(aux.calls) == 1
        assert all(len(call[2]) == 1 for call in gate.calls)
        assert [call[2][0].text for call in gate.calls] == originals
        assert all(remembered in call[2][-1].text for call in main.calls)
        wire = aux.calls[0][2][0].text
        assert [row["text"] for row in json.loads(wire) if row["role"] == "user"] == originals
        assert "ORIGINAL_MEMORY_MARKER" not in wire and "recalled_memory" not in wire
        assert host.session.system_prompt == system
        with MemoryService(cfg.memory) as service:
            stats = service.stats()
            assert stats.gate_requests == stats.recalls_prepared == 4
            assert stats.gate_input_tokens == 12 and stats.consolidation_requests == 1
            assert stats.facts == 5 and stats.episodes == stats.batches == 1
            assert [fact.id for fact in service.recall.search("Alpha").facts] == [old.id]
    finally:
        await host.aclose()


def test_cli_check_with_all_memory_flags_is_still_offline_without_state(
    tmp_path, monkeypatch, capsys
):
    path = config_file(tmp_path)
    path.write_text(
        path.read_text(encoding="utf-8")
        + (
            '\n[memory]\nenabled=true\nroot="shared-memory"\nowner="logical-owner"\n'
            "auto_recall=true\nconsolidation_enabled=true\n"
        ),
        encoding="utf-8",
    )

    def forbidden(*args, **kwargs):
        pytest.fail("offline config check must not construct a network provider")

    monkeypatch.setattr(cli, "OpenAICompatibleProvider", forbidden)
    assert cli.main(["--config", str(path), "--check-config"]) == 0
    assert "离线" in capsys.readouterr().out
    assert not (tmp_path / "shared-memory").exists()
    assert not list(tmp_path.rglob("*.db")) and not list(tmp_path.rglob("*.sqlite3"))


def test_core_memory_modules_remain_provider_and_channel_independent():
    forbidden = (
        "tau_ai",
        "tau_agent",
        "tau_coding",
        "tau_personal.channels",
        "tau_personal.runtime",
    )
    for source in (Path(__file__).parents[1] / "memory").glob("*.py"):
        tree = ast.parse(source.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            names = (
                [node.module or ""]
                if isinstance(node, ast.ImportFrom)
                else [name.name for name in node.names]
                if isinstance(node, ast.Import)
                else []
            )
            assert not any(name.startswith(forbidden) for name in names), source.name
