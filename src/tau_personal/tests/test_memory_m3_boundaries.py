"""M3 policy failures, SDK provenance, lifecycle and migration compatibility."""

import asyncio
import sqlite3
from dataclasses import replace

import pytest

from tau_ai import FakeProvider
from tau_personal.application.config import ConfigError, load_config
from tau_personal.channels.telegram.app import Application
from tau_personal.memory import MemoryService, Mutation
from tau_personal.runtime.diagnostics import SafeFailure
from tau_personal.runtime.host import CodingSessionHost
from tau_personal.runtime.memory_gate import GateClient
from tau_personal.runtime.memory_recall import trusted_turn, user_turn
from tau_personal.tests.test_config_cli import config_file
from tau_personal.tests.test_direct_commands import close, final, idle
from tau_personal.tests.test_frontend import Peer, update
from tau_personal.tests.test_host import done
from tau_personal.tests.test_memory_adapters import opened
from tau_personal.tests.test_memory_gate import BlockingProvider
from tau_personal.tests.test_memory_recall import allow, auto_settings


class FailingProvider(FakeProvider):
    def stream_response(self, **kwargs):
        raise RuntimeError("PRIVATE exception from synthetic gateway")


@pytest.mark.anyio
@pytest.mark.parametrize("mode", ["error", "timeout"])
async def test_gate_network_fail_open_keeps_main_user_and_only_approved_data(tmp_path, mode):
    cfg = auto_settings(tmp_path)
    with MemoryService(cfg.memory) as service:
        allow(service)
    provider = FailingProvider([]) if mode == "error" else BlockingProvider()
    main = FakeProvider([[done("answer")]])
    host = await CodingSessionHost.open(
        cfg, main, gate=GateClient(provider, cfg.model, timeout=0.01)
    )
    try:
        assert (await host.execute("prompt", "alpha question")).ok
        assert "<recalled_memory" in main.calls[0][2][0].text
        assert main.calls[0][2][0].text.endswith("alpha question")
        assert "PRIVATE" not in main.calls[0][2][0].text
        with sqlite3.connect(cfg.memory.db_path) as conn:
            assert conn.execute("SELECT status FROM gate_calls").fetchone()[0] == mode
        assert not host.session.resource_diagnostics
    finally:
        await host.aclose()


@pytest.mark.anyio
async def test_direct_sdk_prompt_without_turn_provenance_skips_auxiliary(tmp_path):
    cfg = auto_settings(tmp_path)
    with MemoryService(cfg.memory) as service:
        allow(service)
    provider = FakeProvider([])
    host = await CodingSessionHost.open(
        cfg, FakeProvider([[done()]]), gate=GateClient(provider, cfg.model)
    )
    try:
        async for _event in host.session.prompt("alpha", source="interactive"):
            pass
        assert not provider.calls
        with user_turn("alpha"):
            result = await host.session.extension_runtime.run_input_hooks("modified alpha")
            assert result.text == "modified alpha"
        assert not provider.calls
    finally:
        await host.aclose()


@pytest.mark.anyio
async def test_copied_context_expires_after_parent_and_cancellation():
    release = asyncio.Event()

    async def child():
        await release.wait()
        return trusted_turn("alpha")

    with user_turn("alpha"):
        copied = asyncio.create_task(child())
    release.set()
    assert not await copied


@pytest.mark.anyio
async def test_active_mode_generated_inputs_never_gate(tmp_path):
    cfg = auto_settings(tmp_path)
    cfg = replace(cfg, alwayson_enabled=True)
    with MemoryService(cfg.memory) as service:
        allow(service)
    gate_provider = FakeProvider([])
    peer, main = Peer(), FakeProvider([[done("answer")]])
    app = Application(
        cfg,
        main,
        peer.api,
        user_id=7,
        chat_id=7,
        clock=lambda: 1000,
        gate=GateClient(gate_provider, cfg.model),
        batch_wait=0,
    )
    await app.start()
    try:
        await app.handle(update(1, "alpha question"))
        async with asyncio.timeout(3):
            while (
                app.store.db.execute("SELECT count(*) FROM runs WHERE status='done'").fetchone()[0]
                == 0
            ):
                await asyncio.sleep(0)
        assert len(main.calls) == 1 and not gate_provider.calls
    finally:
        await close(app, peer)


@pytest.mark.anyio
async def test_gate_cancellation_no_main_request_and_durable_cancelled(tmp_path):
    cfg = auto_settings(tmp_path)
    with MemoryService(cfg.memory) as service:
        allow(service)
    blocking = BlockingProvider()
    main = FakeProvider([])
    host = await CodingSessionHost.open(cfg, main, gate=GateClient(blocking, cfg.model))
    operation = asyncio.create_task(host.execute("prompt", "alpha"))
    try:
        async with asyncio.timeout(3):
            while await host.memory.call(lambda service: service.stats().gate_requests) == 0:
                await asyncio.sleep(0)
        await asyncio.sleep(0)
        operation.cancel()
        with pytest.raises(asyncio.CancelledError):
            await operation
        assert not main.calls
        assert await host.memory.call(lambda service: service.stats().gate_unfinished) == 0
    finally:
        if not operation.done():
            operation.cancel()
            await asyncio.gather(operation, return_exceptions=True)
        await host.aclose()


@pytest.mark.anyio
async def test_sdk_requires_budgeted_same_model_gate_before_creating_state(tmp_path):
    cfg = auto_settings(tmp_path)
    for gate in (None, GateClient(FakeProvider([]), "wrong-model")):
        with pytest.raises(SafeFailure):
            await CodingSessionHost.open(cfg, FakeProvider([]), gate=gate)
    assert not cfg.memory.root.exists()


@pytest.mark.anyio
async def test_owner_local_recall_policy_and_model_cannot_grant(tmp_path):
    app, peer, provider = await opened(tmp_path)
    try:
        await app.handle(update(1, "/memory save p | alpha project"))
        await idle(app)
        await app.handle(update(2, "/memory recall allow f1 v1 project"))
        await idle(app)
        assert "召回授权" in final(app, 2)
        assert await app.memory.call(lambda service: service.recall.has_eligible())
        await app.handle(update(3, "/memory recall deny f1 v1"))
        await idle(app)
        assert not await app.memory.call(lambda service: service.recall.has_eligible())
        assert not provider.calls and app.worker.host is None
    finally:
        await close(app, peer)
    host = await CodingSessionHost.open(
        replace(app.settings, data_dir=tmp_path / "other-state"), FakeProvider([])
    )
    try:
        tool = next(tool for tool in host.session.tools if tool.name == "memory_manage")
        result = await tool.execute("no-grant", {"action": "set_recall", "id": 1, "version": 1})
        assert "未确认成功" in result.text
    finally:
        await host.aclose()


def test_schema2_migration_keeps_legacy_mutation_receipt_and_old_memory_unreviewed(tmp_path):
    cfg = auto_settings(tmp_path)
    request = Mutation("save", subject="p", content="alpha old")
    with MemoryService(cfg.memory) as service:
        saved = service.mutate(request, key="old-key")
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
    with MemoryService(cfg.memory) as service:
        result = service.mutate(request, key="old-key")
        assert result.replayed and result.id == saved.id
        assert not service.recall.has_eligible()
        assert service.stats().gate_requests == 0


@pytest.mark.parametrize(
    "body",
    [
        "auto_recall = true",
        'enabled = true\nroot="mem"\nowner="owner"\nauto_recall="yes"',
        'enabled = true\nroot="mem"\nowner="owner"\ngate_enabled=1',
    ],
)
def test_config_auto_flags_explicit_and_offline(tmp_path, body):
    path = config_file(tmp_path)
    path.write_text(path.read_text() + "\n[memory]\n" + body)
    with pytest.raises(ConfigError):
        load_config(path)
    assert not (tmp_path / "mem").exists()
