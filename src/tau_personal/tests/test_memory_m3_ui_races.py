"""Actual hook sidebar and revocation while the auxiliary model is waiting."""

import asyncio

import pytest

from tau_ai import FakeProvider
from tau_coding.extensions.api import NullUiBridge
from tau_personal.memory import MemoryService, Mutation
from tau_personal.runtime.host import CodingSessionHost
from tau_personal.runtime.memory_gate import GateClient
from tau_personal.runtime.memory_recall import trusted_turn, user_turn
from tau_personal.tests.test_host import done
from tau_personal.tests.test_memory_recall import allow, auto_settings


class Sidebar(NullUiBridge):
    def __init__(self, broken=False):
        self.sections = []
        self.broken = broken

    @property
    def supports_sidebar(self):
        return True

    def set_sidebar_section(self, extension_name, key, *, title, content):
        if self.broken:
            raise RuntimeError("PRIVATE sidebar failure")
        self.sections.append((key, title, content))


@pytest.mark.anyio
@pytest.mark.parametrize("broken", [False, True])
async def test_real_hook_sidebar_is_metadata_only(tmp_path, broken):
    cfg = auto_settings(tmp_path)
    with MemoryService(cfg.memory) as service:
        allow(service, content="alpha private project decision")
    gate = FakeProvider([[done('{"retrieve":true,"query":"alpha","reason":"PRIVATE REASON"}')]])
    host = await CodingSessionHost.open(
        cfg, FakeProvider([[done()]]), gate=GateClient(gate, cfg.model)
    )
    try:
        ui = Sidebar(broken)
        host.session.extension_runtime.set_ui_bridge(ui)
        await host.execute("prompt", "alpha question")
        if not broken:
            assert ui.sections and ui.sections[-1][0] == "memory"
            assert "事实 1" in ui.sections[-1][2]
            assert "private project" not in ui.sections[-1][2]
            assert "PRIVATE REASON" not in ui.sections[-1][2]
        assert "<recalled_memory" in host.provider.calls[0][2][0].text
        assert not host.session.resource_diagnostics
    finally:
        await host.aclose()


class Paused:
    def __init__(self):
        self.started = asyncio.Event()
        self.release = asyncio.Event()

    async def stream_response(self, **kwargs):
        self.started.set()
        await self.release.wait()
        yield done('{"retrieve":true,"query":"alpha"}')


@pytest.mark.anyio
async def test_revoke_during_gate_not_blocked_by_network_lock_and_not_injected(tmp_path):
    cfg = auto_settings(tmp_path)
    with MemoryService(cfg.memory) as service:
        item = allow(service)
    gate = Paused()
    main = FakeProvider([[done()]])
    host = await CodingSessionHost.open(cfg, main, gate=GateClient(gate, cfg.model))
    operation = asyncio.create_task(host.execute("prompt", "alpha question"))
    try:
        await asyncio.wait_for(gate.started.wait(), 3)
        await asyncio.wait_for(
            host.memory.call(
                lambda service: service.mutate(
                    Mutation("set_recall", id=item.id, version=1, category="unreviewed")
                )
            ),
            1,
        )
        gate.release.set()
        assert (await operation).ok
        assert main.calls[0][2][0].text == "alpha question"
        assert await host.memory.call(lambda service: service.stats().recalls_prepared) == 0
    finally:
        gate.release.set()
        await asyncio.gather(operation, return_exceptions=True)
        await host.aclose()


@pytest.mark.anyio
async def test_turn_bound_to_session_scope_and_current_task():
    with user_turn("alpha", session_id="one", scope_key="scope-a"):
        assert trusted_turn("alpha", session_id="one", scope_key="scope-a")
        assert not trusted_turn("alpha", session_id="two", scope_key="scope-a")
        assert not trusted_turn("alpha", session_id="one", scope_key="scope-b")

        async def child():
            return trusted_turn("alpha")

        assert not await asyncio.create_task(child())
