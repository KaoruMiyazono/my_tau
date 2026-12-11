"""Same live MemoryRuntime across isolated Native sessions, no implicit egress authority."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from tau_agent.messages import ToolResultMessage
from tau_personal.memory import MemoryScope, MemoryService, Mutation
from tau_personal.tests.approval_p5_fixture import ACTION, done
from tau_personal.tests.multichannel_p7_fixture import TG, WEB, make, tool
from tau_personal.tests.service_p3_fixture import texts

pytestmark = pytest.mark.anyio

FACT = "合成 CedarProject 使用蓝色配色。"


async def test_shared_explicit_memory_without_history_sharing_or_automatic_recall_permission(
    tmp_path: Path,
) -> None:
    rig = make(
        tmp_path,
        [
            tool("memory_save", "web-save", {"subject": "project", "content": FACT}),
            [done()],
            tool("memory_manage", "tg-unreviewed", {"action": "search", "query": "CedarProject"}),
            [done()],
            tool("memory_manage", "tg-authorized", {"action": "search", "query": "CedarProject"}),
            [done()],
            [done(text="WEB_FOURTH_REQUEST")],
        ],
    )
    await rig.start()
    try:
        memory = rig.service.memory
        assert memory is not None
        await rig.send(WEB, "1", "请显式记住：" + FACT)
        await rig.idle(2)
        facts = await memory.call(lambda service: service.facts.list())
        assert len(facts) == 1 and facts[0].content == FACT
        assert not await memory.call(lambda service: service.recall.has_eligible())
        await rig.send(TG, "1", "仅检索 CedarProject")
        await rig.idle(4)
        assert FACT not in texts(rig.provider.calls[2][2])
        results = [m for m in rig.provider.calls[3][2] if isinstance(m, ToolResultMessage)]
        assert json.loads(results[-1].text)["matches"] == []
        # Separate explicit owner permission, NOT inherited from tool approval/channel identity.
        await memory.call(
            lambda service: service.mutate(
                Mutation(
                    "set_recall", id=facts[0].id, version=1, category="project", recall_allowed=True
                ),
                key="synthetic-owner-recall-permission",
            )
        )
        await rig.send(TG, "2", "再次显式检索 CedarProject")
        await rig.idle(6)
        authorized = [m for m in rig.provider.calls[5][2] if isinstance(m, ToolResultMessage)][-1]
        assert json.loads(authorized.text)["matches"][0]["content"] == FACT
        await rig.send(WEB, "2", "第四个请求，不自动蒸馏或补权限")
        await rig.idle(7)
        assert all(host.memory is memory for _, _, host in rig.hosts)
        scope = rig.store._requested_scope
        assert scope is not None and memory.config.scope.owner == scope.owner
        alias = tmp_path / "canonical-work-alias"
        alias.symlink_to(rig.settings.cwd, target_is_directory=True)
        assert MemoryScope("synthetic-owner", alias).key == memory.config.scope.key
        stats = await memory.call(lambda service: service.stats())
        assert stats.facts == 1 and stats.consolidation_jobs == 0
        assert not rig.gate.calls and not rig.auxiliary.calls
        assert not any("recalled_memory" in texts(call[2]) for call in rig.provider.calls)

        def journal(service: MemoryService) -> str:
            with service._db.transaction(write=False) as connection:
                return str(connection.execute("PRAGMA journal_mode").fetchone()[0])

        assert await memory.call(journal) == "wal"
        assert (
            Path(rig.store.db.execute("PRAGMA database_list").fetchone()[2])
            != memory.config.db_path
        )
    finally:
        await rig.close()


async def test_approval_outcome_is_not_a_fact_rule_proposal_or_batch_egress_permission(
    tmp_path: Path,
) -> None:
    rig = make(
        tmp_path,
        [[done()] for _ in range(4)] + [tool(ACTION, "approved-action", {"value": "synthetic"})],
    )
    await rig.start()
    try:
        for n in range(4):
            await rig.send(WEB, str(n + 1), f"合成常规请求 {n}")
            await rig.idle(n + 1)
        assert len(set(rig.provider.native_ids[:4])) == 1
        await rig.send(WEB, "5", "显式请求合成托管动作")
        run = await rig.parked()
        await rig.send(WEB, "6", rig.code(run), "approve")
        await rig.recorded(run)
        memory = rig.service.memory
        assert memory is not None
        stats = await memory.call(lambda service: service.stats())
        assert stats.facts == stats.rules == stats.pending_rules == stats.consolidation_jobs == 0
        assert not await memory.call(lambda service: service.recall.has_eligible())
        assert len(rig.effects) == 1 and len(rig.provider.calls) == 5
        assert not rig.gate.calls and not rig.auxiliary.calls
        assert all(not host.consolidations for _, _, host in rig.hosts)
    finally:
        await rig.close()


async def test_memory_disabled_multichannel_approvals_still_work_without_creating_memory_db(
    tmp_path: Path,
) -> None:
    rig = make(tmp_path, [tool(ACTION, "without-memory", {"value": "synthetic"})], memory=False)
    await rig.start()
    try:
        await rig.send(WEB, "1", "memory disabled ask")
        run = await rig.parked()
        await rig.send(WEB, "2", rig.code(run), "approve")
        await rig.recorded(run)
        assert rig.service.memory is None and all(host.memory is None for _, _, host in rig.hosts)
        assert not list(tmp_path.rglob("memory.db")) and len(rig.effects) == 1
        assert not {"memory_save", "memory_manage", "memory_add_rule"} & {
            t.name for t in rig.provider.calls[0][3]
        }
    finally:
        await rig.close()
