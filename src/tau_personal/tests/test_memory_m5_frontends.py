"""M5 Mock Telegram + public native SDK end-to-end acceptance. No real services."""

import asyncio
import json
from dataclasses import replace

import httpx
import pytest

from tau_ai import FakeProvider
from tau_personal.channels.telegram.app import Application
from tau_personal.memory import MemoryService, Mutation
from tau_personal.runtime.host import CodingSessionHost
from tau_personal.runtime.memory_consolidation import ConsolidationClient
from tau_personal.runtime.memory_gate import GateClient
from tau_personal.tests.test_direct_commands import close, final
from tau_personal.tests.test_frontend import Peer, update
from tau_personal.tests.test_host import done, settings
from tau_personal.tests.test_memory_adapters import memory_settings
from tau_personal.tests.test_memory_consolidation import Picker, drain, enabled
from tau_personal.tests.test_memory_m5_acceptance import OLD, QUESTION, gate_event
from tau_personal.tests.test_memory_recall import allow, auto_settings


async def step(app, mid, text, *, owner=7):
    await app.handle(
        update(
            mid,
            text,
            **{"from": {"id": owner, "is_bot": False}, "chat": {"id": owner, "type": "private"}},
        )
    )
    await asyncio.wait_for(app.worker.queue.join(), 3)
    await asyncio.wait_for(app.query_worker.queue.join(), 3)


class OtherBot(Peer):
    def handle(self, request):
        if request.url.path.endswith("/getMe"):
            return httpx.Response(
                200,
                json={"ok": True, "result": {"id": 456, "username": "other_bot", "is_bot": True}},
            )
        return super().handle(request)


@pytest.mark.anyio
async def test_two_explicit_bot_mappings_and_canonical_sdk_workspace_share_memory(tmp_path):
    cfg = auto_settings(tmp_path)
    peer_a, peer_b = Peer(), OtherBot()
    main_a, main_b = FakeProvider([]), FakeProvider([[done()]])
    gate_a, gate_b = FakeProvider([]), FakeProvider([[gate_event()]])
    app_a = Application(
        cfg,
        main_a,
        peer_a.api,
        user_id=7,
        chat_id=7,
        clock=lambda: 1000,
        gate=GateClient(gate_a, cfg.model),
    )
    app_b = Application(
        replace(cfg, data_dir=tmp_path / "bot-b-state"),
        main_b,
        peer_b.api,
        user_id=8,
        chat_id=8,
        clock=lambda: 1000,
        gate=GateClient(gate_b, cfg.model),
    )
    await app_a.start()
    try:
        await app_b.start()
        try:
            await step(app_a, 1, "/memory@test_bot save project | " + OLD)
            await step(app_b, 1, "/memory@other_bot search PineProject", owner=8)
            assert OLD in final(app_b, 1)
            assert not main_a.calls and not main_b.calls and not gate_a.calls and not gate_b.calls
            assert app_a.worker.host is app_b.worker.host is None
            assert app_a.memory.config.db_path == app_b.memory.config.db_path
            await step(app_b, 2, "/memory recall allow f1 v1 project", owner=8)
            await step(app_b, 3, QUESTION, owner=8)
            assert len(main_b.calls) == len(gate_b.calls) == 1
            assert OLD in main_b.calls[0][2][0].text
            assert (
                not cfg.tau_paths.sessions_dir.exists()
            )  # Bot A's local commands did not open a Host.
            alias = tmp_path / "workspace-alias"
            alias.symlink_to(cfg.cwd, target_is_directory=True)
            sdk_cfg = replace(cfg, cwd=alias, data_dir=tmp_path / "sdk-state")
            sdk_main, sdk_gate = FakeProvider([[done()]]), FakeProvider([[gate_event()]])
            sdk = await CodingSessionHost.open(
                sdk_cfg, sdk_main, gate=GateClient(sdk_gate, cfg.model), fresh=True
            )
            try:
                assert not sdk.session.messages
                await sdk.execute("prompt", QUESTION)
                assert OLD in sdk_main.calls[0][2][0].text
                assert len(sdk_main.calls[0][2]) == 1
                assert sdk.session.session_id != app_b.worker.host.session.session_id
                assert await sdk.memory.call(lambda service: service.stats().facts) == 1
            finally:
                await sdk.aclose()
            assert not main_a.calls and not gate_a.calls
        finally:
            await close(app_b, peer_b)
    finally:
        await close(app_a, peer_a)


@pytest.mark.anyio
async def test_native_rule_candidate_owner_telegram_confirmation_and_static_reload(tmp_path):
    cfg = auto_settings(tmp_path)
    with MemoryService(cfg.memory) as service:
        allow(service, content=OLD)
    main, gate = FakeProvider([[done()]]), FakeProvider([[gate_event(retrieve=False)]])
    host = await CodingSessionHost.open(cfg, main, gate=GateClient(gate, cfg.model), fresh=True)
    peer = Peer()
    local_cfg = replace(
        cfg, data_dir=tmp_path / "rule-management", memory=replace(cfg.memory, auto_recall=False)
    )
    management = Application(
        local_cfg, FakeProvider([]), peer.api, user_id=7, chat_id=7, clock=lambda: 1000
    )
    rule = "合成规则：回答先给短结论"
    try:
        await management.start()
        try:
            tool = next(tool for tool in host.session.tools if tool.name == "memory_add_rule")
            assert "尚未生效" in (await tool.execute("proposal", {"rule": rule})).text
            original = host.session.system_prompt
            await step(management, 1, "/memory confirm p1")
            assert "规则已确认" in final(management, 1)
            assert host.session.system_prompt == original and rule not in original
            assert management.worker.host is None and not main.calls and not gate.calls
            await host.execute("new")
            assert rule in host.session.system_prompt
            await host.execute("prompt", QUESTION)
            assert rule in main.calls[0][1]
            assert rule not in gate.calls[0][1] and gate.calls[0][2][0].text == QUESTION
            assert "recalled_memory" not in main.calls[0][2][0].text
            with MemoryService(cfg.memory) as service:
                assert len(service.rules()) == 1 and not service.proposals()
        finally:
            await close(management, peer)
    finally:
        await host.aclose()


@pytest.mark.anyio
async def test_explicit_synthetic_health_storage_is_not_automatic_model_recall(
    tmp_path,
):
    base = memory_settings(tmp_path, watch_data_root=tmp_path / "watch")
    cfg = replace(base, memory=replace(base.memory, auto_recall=True))
    main, gate = FakeProvider([[done()]]), FakeProvider([])
    host = await CodingSessionHost.open(cfg, main, gate=GateClient(gate, cfg.model), fresh=True)
    peer = Peer()
    management = Application(
        replace(cfg, data_dir=tmp_path / "health-management"),
        FakeProvider([]),
        peer.api,
        user_id=7,
        chat_id=7,
        clock=lambda: 1000,
        gate=GateClient(FakeProvider([]), cfg.model),
    )
    baseline = "合成健康基线：静息心率65"
    try:
        tools = {tool.name: tool for tool in host.session.tools}
        assert set(tools) == {
            "watch_status",
            "health_summary",
            "memory_save",
            "memory_manage",
            "memory_add_rule",
        }
        saved = json.loads(
            (
                await tools["memory_save"].execute(
                    "explicit-baseline", {"subject": "合成基线", "content": baseline}
                )
            ).text
        )
        await management.start()
        try:
            await step(management, 1, "/memory search 静息心率")
            assert baseline in final(management, 1)  # Owner output is retained by the mock channel.
            await step(management, 2, f"/memory recall allow f{saved['id']} v1 background")
            assert "memory:invalid" in final(management, 2)
            await host.execute("prompt", "之前的合成健康基线是什么？")
            assert not gate.calls and len(main.calls) == 1
            assert (
                baseline not in main.calls[0][2][0].text
                and "recalled_memory" not in main.calls[0][2][0].text
            )
            assert not await host.memory.call(lambda service: service.recall.has_eligible())
            assert management.worker.host is None
        finally:
            await close(management, peer)
    finally:
        await host.aclose()


@pytest.mark.anyio
async def test_unknown_channel_delivery_restart_does_not_repeat_native_or_consolidation(tmp_path):
    cfg = enabled(tmp_path)
    peer, main, aux = Peer(), FakeProvider([[done()] for _ in range(4)]), Picker()
    app = Application(
        cfg,
        main,
        peer.api,
        user_id=7,
        chat_id=7,
        clock=lambda: 1000,
        consolidator=ConsolidationClient(aux, cfg.model),
        allow_consolidation=True,
    )
    await app.start()
    try:
        app.sender.cancel()
        await asyncio.gather(app.sender, return_exceptions=True)
        for index in range(4):
            await step(app, index + 1, f"我偏好 Alpha {index}。")
        await drain(app.worker.host)
        assert len(main.calls) == 4 and len(aux.calls) == 1
        peer.fail_send = True
        assert await app.send_one()
        assert (
            app.store.db.execute("SELECT count(*) FROM outbox WHERE status='uncertain'").fetchone()[
                0
            ]
            == 1
        )
        assert "SECRET_NETWORK_DETAILS" not in app.status_text()
    finally:
        await close(app, peer)
    next_peer, next_main, next_aux = Peer(), FakeProvider([]), Picker()
    restarted = Application(
        cfg,
        next_main,
        next_peer.api,
        user_id=7,
        chat_id=7,
        clock=lambda: 1000,
        consolidator=ConsolidationClient(next_aux, cfg.model),
        allow_consolidation=True,
    )
    await restarted.start()
    try:
        await step(restarted, 4, "我偏好 Alpha 3。")  # Durable duplicate, not a new model request.
        await step(restarted, 20, "/memory stats")
        assert restarted.worker.host is None
        assert not next_main.calls and not next_aux.calls
        stats = await restarted.memory.call(lambda service: service.stats())
        assert stats.facts == 4 and stats.consolidation_jobs == stats.batches == 1
        assert stats.consolidation_unresolved == 0
        assert (
            restarted.store.db.execute(
                "SELECT count(*) FROM outbox WHERE status='uncertain'"
            ).fetchone()[0]
            == 1
        )
    finally:
        await close(restarted, next_peer)


@pytest.mark.anyio
async def test_default_off_native_and_telegram_do_not_create_memory_or_call_auxiliaries(tmp_path):
    cfg = settings(tmp_path)
    main, gate, aux = FakeProvider([]), FakeProvider([]), Picker()
    host = await CodingSessionHost.open(
        cfg,
        main,
        gate=GateClient(gate, cfg.model),
        consolidator=ConsolidationClient(aux, cfg.model),
        fresh=True,
    )
    try:
        assert host.memory is None and not host.consolidations
        assert not {"memory_save", "memory_manage", "memory_add_rule"} & {
            tool.name for tool in host.session.tools
        }
        assert not main.calls and not gate.calls and not aux.calls
        assert not cfg.alwayson_enabled
    finally:
        await host.aclose()
    peer = Peer()
    app = Application(cfg, main, peer.api, user_id=7, chat_id=7, clock=lambda: 1000)
    await app.start()
    try:
        await step(app, 1, "/memory stats")
        assert "未启用" in final(app, 1)
        assert app.memory is app.worker.host is None and app.timer_loop is None
        assert not main.calls and not gate.calls and not aux.calls
        assert not list(tmp_path.rglob("memory.db"))
    finally:
        await close(app, peer)


@pytest.mark.anyio
async def test_distillation_cannot_promote_or_replace_confirmed_rules(tmp_path):
    cfg = enabled(tmp_path)
    rule = "合成已确认规则：先核对数据来源"
    with MemoryService(cfg.memory) as service:
        proposal = service.mutate(Mutation("propose_rule", kind="rule", content=rule))
        service.mutate(Mutation("confirm_rule", kind="rule", id=proposal.id))
    aux = FakeProvider(
        [[done(json.dumps({"facts": [], "episode": None, "rules": ["INVENTED_RULE_MARKER"]}))]]
    )
    host = await CodingSessionHost.open(
        cfg,
        FakeProvider([[done()] for _ in range(4)]),
        consolidator=ConsolidationClient(aux, cfg.model),
        allow_consolidation=True,
    )
    try:
        for index in range(4):
            await host.execute("prompt", f"我偏好 Alpha {index}。")
        await drain(host)
        with MemoryService(cfg.memory) as service:
            assert [item.rule for item in service.rules()] == [rule]
            assert not service.proposals() and not service.facts.list()
            assert service.stats().batches == 0 and service.stats().consolidation_unresolved == 1
        assert len(aux.calls) == 1
        assert rule not in aux.calls[0][1] and rule not in aux.calls[0][2][0].text
        assert "INVENTED_RULE_MARKER" not in host.session.system_prompt
    finally:
        await host.aclose()
