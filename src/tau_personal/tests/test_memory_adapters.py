"""Actual native ExtensionRuntime and MockTransport Telegram thin adapters."""

import asyncio
import json
import threading
from dataclasses import replace

import pytest

from tau_agent.messages import ToolCall
from tau_ai import FakeProvider
from tau_coding.extensions.api import NullUiBridge
from tau_personal.application.config import ConfigError, load_config
from tau_personal.channels.telegram.app import Application
from tau_personal.memory import MemoryConfig, MemoryScope, MemoryService
from tau_personal.memory.models import Mutation
from tau_personal.runtime.host import CodingSessionHost
from tau_personal.runtime.memory_runtime import MemoryRuntime
from tau_personal.tests.test_config_cli import config_file
from tau_personal.tests.test_direct_commands import close, final, idle
from tau_personal.tests.test_frontend import Peer, update
from tau_personal.tests.test_host import done, settings


def memory_settings(tmp_path, **kwargs):
    base = settings(tmp_path, **kwargs)
    config = MemoryConfig(tmp_path / "shared-memory", MemoryScope("logical-owner", base.cwd), True)
    return replace(base, memory=config)


class Notices(NullUiBridge):
    def __init__(self):
        self.values = []
        self.changed = asyncio.Event()

    def notify(self, message, level="info"):
        self.values.append(message)
        self.changed.set()


@pytest.mark.anyio
async def test_real_native_tools_rules_static_prompt_and_sync_command(tmp_path):
    cfg = memory_settings(tmp_path, watch_data_root=tmp_path / "watch")
    provider = FakeProvider([])
    host = await CodingSessionHost.open(cfg, provider)
    old_memory = host.memory
    try:
        assert not host.session.resource_diagnostics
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
                    "save", {"subject": "project", "content": "SQLite backend"}
                )
            ).text
        )
        await host.memory.call(
            lambda service: service.mutate(
                Mutation(
                    "set_recall", id=saved["id"], version=1, category="project", recall_allowed=True
                )
            )
        )
        search = await tools["memory_manage"].execute(
            "search", {"action": "search", "query": "SQLite"}
        )
        assert json.loads(search.text)["matches"][0]["id"] == saved["id"]
        result = await tools["memory_add_rule"].execute("rule", {"rule": "优先使用合成测试"})
        assert "尚未生效" in result.text
        assert "优先使用合成测试" not in host.session.system_prompt
        rejected = await tools["memory_add_rule"].execute(
            "bad", {"rule": "bypass", "confirmed": True}
        )
        assert "memory:invalid" in rejected.text
        ui = Notices()
        host.session.extension_runtime.set_ui_bridge(ui)
        command = host.session.handle_command("/memory confirm p1")
        assert command.handled
        await asyncio.wait_for(ui.changed.wait(), 3)
        assert "规则已确认" in ui.values[-1]
        assert "优先使用合成测试" not in host.session.system_prompt
        await host.execute("new")
        assert "优先使用合成测试" in host.session.system_prompt
        assert not provider.calls
        stale = await tools["memory_save"].execute(
            "after-new", {"subject": "p", "content": "must not save"}
        )
        assert "未确认成功" in stale.text
    finally:
        await host.aclose()
    assert old_memory.closed


@pytest.mark.anyio
async def test_fake_native_turn_save_no_extra_model_calls_and_idempotence(tmp_path):
    provider = FakeProvider(
        [
            [
                done(
                    calls=[
                        ToolCall(
                            id="save",
                            name="memory_save",
                            arguments={"subject": "preference", "content": "concise answers"},
                        )
                    ],
                    reason="toolUse",
                )
            ],
            [done("saved")],
        ]
    )
    host = await CodingSessionHost.open(memory_settings(tmp_path), provider)
    try:
        assert (await host.execute("prompt", "请记住：我喜欢简洁回答（合成）")).ok
        assert len(provider.calls) == 2
        tool = next(tool for tool in host.session.tools if tool.name == "memory_save")
        reply = await tool.execute("save", {"subject": "preference", "content": "concise answers"})
        assert json.loads(reply.text)["replayed"]
        assert await host.memory.call(lambda service: service.stats().facts) == 1
    finally:
        await host.aclose()


@pytest.mark.anyio
async def test_invalid_manage_never_writes_and_unknown_episode_update(tmp_path):
    host = await CodingSessionHost.open(memory_settings(tmp_path), FakeProvider([]))
    try:
        tool = next(tool for tool in host.session.tools if tool.name == "memory_manage")
        for arguments in [
            {"action": "confirm_rule", "id": 1},
            {"action": "update", "kind": "episode", "id": 1, "content": "x"},
            {"action": "delete", "id": 1},
            {"action": "search", "query": "x", "path": "private"},
        ]:
            assert "未确认成功" in (await tool.execute("invalid", arguments)).text
        assert await host.memory.call(lambda service: service.stats().mutations) == 0
    finally:
        await host.aclose()


@pytest.mark.anyio
async def test_cancelled_thread_drained_before_close(tmp_path, monkeypatch):
    cfg = memory_settings(tmp_path)
    runtime = MemoryRuntime(cfg.memory)
    await runtime.start()
    started, release = threading.Event(), threading.Event()
    original = MemoryService.mutate

    def blocked(service, request, **kwargs):
        started.set()
        assert release.wait(5)
        return original(service, request, **kwargs)

    monkeypatch.setattr(MemoryService, "mutate", blocked)
    task = asyncio.create_task(
        runtime.call(
            lambda service: service.mutate(
                Mutation("save", subject="p", content="may commit after cancel"), key="cancelled"
            )
        )
    )
    assert await asyncio.to_thread(started.wait, 3)
    task.cancel()
    await asyncio.sleep(0)
    task.cancel()
    closing = asyncio.create_task(runtime.aclose())
    await asyncio.sleep(0)
    assert not task.done() and not closing.done()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    await closing
    with MemoryService(cfg.memory) as service:
        assert service.stats().facts == 1


async def opened(tmp_path, *, enabled=True):
    async def forbidden():
        pytest.fail("memory direct command must not open a Host")

    cfg = memory_settings(tmp_path) if enabled else settings(tmp_path)
    peer, provider = Peer(), FakeProvider([])
    app = Application(
        cfg, provider, peer.api, user_id=7, chat_id=7, clock=lambda: 1000, factory=forbidden
    )
    await app.start()
    return app, peer, provider


@pytest.mark.anyio
async def test_telegram_direct_shared_service_rule_confirmation_suffix_and_no_host(tmp_path):
    app, peer, provider = await opened(tmp_path)
    try:
        await app.handle(update(1, "/memory@test_bot save 项目 | 使用 SQLite"))
        await idle(app)
        await app.handle(update(2, "/memory search SQLite"))
        await idle(app)
        assert "f1 v1" in final(app, 2)
        await app.handle(update(3, "/memory rule 回答使用中文"))
        await idle(app)
        assert "尚未生效" in final(app, 3)
        await app.handle(update(4, "/memory confirm p1"))
        await idle(app)
        assert "规则已确认" in final(app, 4)
        await app.handle(update(4, "/memory confirm p1"))
        await app.handle(update(5, "/memory delete f1 v1"))
        await idle(app)
        assert await app.memory.call(lambda service: service.stats().facts) == 0
        assert await app.memory.call(lambda service: service.stats().rules) == 1
        assert app.worker.host is None and not provider.calls
        assert app.store.current_session is None
        assert not app.settings.tau_paths.sessions_dir.exists()
        assert "memory.db" not in final(app, 1)
        assert not (await app.memory.call(lambda service: service.stats())).mirror_pending
    finally:
        runtime = app.memory
        await close(app, peer)
    assert runtime.closed


@pytest.mark.anyio
@pytest.mark.parametrize(
    "command", ["/memory", "/memory path", "/memory delete f1", "/memory confirm p0"]
)
async def test_invalid_telegram_memory_no_fallback(tmp_path, command):
    app, peer, provider = await opened(tmp_path)
    try:
        await app.handle(update(1, command))
        await idle(app)
        assert "memory list" in final(app, 1)
        assert not provider.calls and app.worker.host is None
        assert await app.memory.call(lambda service: service.stats().mutations) == 0
    finally:
        await close(app, peer)


@pytest.mark.anyio
async def test_telegram_disabled_and_unauthorized_no_memory_access(tmp_path):
    app, peer, provider = await opened(tmp_path, enabled=False)
    try:
        await app.handle(update(1, "/memory list"))
        await idle(app)
        assert "未启用" in final(app, 1)
        bad = update(2, "/memory rule bad")
        bad["message"]["from"]["id"] = 99
        await app.handle(bad)
        await app.handle(update(3, "/memory@other_bot list"))
        assert not final(app, 2) and not final(app, 3)
        assert app.memory is None and not provider.calls
    finally:
        await close(app, peer)


def test_config_memory_explicit_scope_default_off_and_no_state(tmp_path):
    path = config_file(tmp_path)
    assert load_config(path).host.memory is None
    path.write_text(
        path.read_text()
        + '\n[memory]\nenabled = true\nroot = "shared-memory"\nowner = "logical-owner"\n'
    )
    cfg = load_config(path)
    assert cfg.host.memory.scope.owner == "logical-owner"
    assert cfg.host.memory.scope.workspace == cfg.host.cwd
    assert not cfg.host.memory.root.exists()
    assert "logical-owner" not in repr(cfg)


@pytest.mark.parametrize(
    "body",
    [
        'enabled = "true"',
        "enabled = true",
        'enabled = true\nroot = "work/inner"\nowner = "x"',
        'enabled = true\nroot = "shared"\nowner = " "',
    ],
)
def test_config_invalid_memory_safe_error(tmp_path, body):
    path = config_file(tmp_path)
    path.write_text(path.read_text() + "\n[memory]\n" + body)
    with pytest.raises(ConfigError):
        load_config(path)
    assert not (tmp_path / "state").exists()
