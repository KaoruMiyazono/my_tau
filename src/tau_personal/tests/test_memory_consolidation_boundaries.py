"""M4 native compaction/branches, exact recall receipts and thin channel wiring."""

import asyncio
import json
import sqlite3
from dataclasses import replace

import httpx
import pytest

from tau_agent.messages import AssistantMessage, Usage
from tau_agent.provider_events import AssistantErrorEvent
from tau_agent.session import MessageEntry
from tau_ai import FakeProvider
from tau_ai.openai_compatible import OpenAICompatibleProvider
from tau_personal.application import cli
from tau_personal.application.config import load_config
from tau_personal.channels.telegram.app import Application
from tau_personal.memory import MemoryService
from tau_personal.runtime.diagnostics import SafeFailure
from tau_personal.runtime.host import CodingSessionHost
from tau_personal.runtime.memory_consolidation import ConsolidationClient, Pack
from tau_personal.runtime.memory_recall import render
from tau_personal.tests.test_config_cli import config_file
from tau_personal.tests.test_direct_commands import close, final, idle
from tau_personal.tests.test_frontend import Peer, update
from tau_personal.tests.test_host import done
from tau_personal.tests.test_memory_adapters import Notices
from tau_personal.tests.test_memory_consolidation import Picker, drain, enabled, open_host
from tau_personal.tests.test_memory_recall import allow


@pytest.mark.anyio
async def test_manual_compaction_uses_original_entry_ids_not_synthetic_summary(tmp_path):
    cfg = enabled(tmp_path)
    main = FakeProvider(
        [[done("x" * 100000)], [done()], [done("我喜欢 SYNTHETIC_SUMMARY_MARKER。")]]
    )
    host, aux = await open_host(cfg, main)
    try:
        await host.execute("prompt", "我偏好 Alpha。")
        await host.execute("prompt", "我偏好 Beta。")
        assert (await host.execute("compact")).ok
        await drain(host)
        wire = aux.calls[0][2][0].text
        assert "Alpha" in wire and "Beta" in wire
        assert "SYNTHETIC_SUMMARY_MARKER" not in wire
        assert "x" * 4001 not in wire
        assert len(main.calls) == 3 and len(aux.calls) == 1
        with MemoryService(cfg.memory) as service:
            assert service.stats().processed_entries == 4
    finally:
        await host.aclose()


@pytest.mark.anyio
async def test_branch_shared_prefix_not_reprocessed_and_offpath_not_collected(tmp_path):
    cfg = enabled(tmp_path)
    host, aux = await open_host(cfg, FakeProvider([[done()] for _ in range(3)]))
    try:
        await host.execute("prompt", "我偏好 Alpha。")
        root = next(
            entry.id
            for entry in reversed(host.session.state.entries)
            if isinstance(entry, MessageEntry)
        )
        await host.request_consolidation()
        await drain(host)
        await host.execute("prompt", "我偏好 OFFPATH_MARKER。")
        await host.session.branch_to_entry(root)
        await host.execute("prompt", "我偏好 Gamma。")
        await host.request_consolidation()
        await drain(host)
        assert len(aux.calls) == 2
        assert "Gamma" in aux.calls[1][2][0].text
        assert "Alpha" not in aux.calls[1][2][0].text
        assert "OFFPATH_MARKER" not in aux.calls[1][2][0].text
        with MemoryService(cfg.memory) as service:
            assert service.stats().processed_entries == 4
            assert service.stats().consolidation_turns_pending == 1
    finally:
        await host.aclose()


@pytest.mark.anyio
async def test_branch_moves_during_aux_call_refuse_commit(tmp_path):
    cfg = enabled(tmp_path)
    release = asyncio.Event()
    host, aux = await open_host(cfg, FakeProvider([[done()], [done()]]), Picker(release))
    try:
        await host.execute("prompt", "ordinary message")
        root = next(
            entry.id
            for entry in reversed(host.session.state.entries)
            if isinstance(entry, MessageEntry)
        )
        await host.execute("prompt", "我偏好 ABANDONED_MARKER。")
        await host.request_consolidation()
        await asyncio.wait_for(aux.entered.wait(), 3)
        await host.session.branch_to_entry(root)
        release.set()
        await drain(host)
        with MemoryService(cfg.memory) as service:
            assert not service.facts.list() and service.stats().batches == 0
            assert service.stats().consolidation_unresolved == 1
    finally:
        release.set()
        await host.aclose()


def test_prefix_strip_only_matching_nonce_hash_session_and_single_entry(tmp_path):
    cfg = enabled(tmp_path)
    with MemoryService(cfg.memory) as service:
        allow(service, content="alpha ordinary background")
        hits = service.recall.search("alpha")
        original = "我偏好 Beta。"
        nonce, prefix, selected = render(hits, original)
        assert service.recall.prepare(nonce, "s", original, prefix, selected)
        wrapped = prefix + original
        store = service.consolidation
        assert store.strip_recall("other", "u", wrapped) == (wrapped, "")
        assert store.strip_recall("s", "u", wrapped + "modified") == (wrapped + "modified", "")
        assert store.strip_recall("s", "u", wrapped) == (original, prefix)
        assert store.strip_recall("s", "u", wrapped) == (original, prefix)
        assert store.strip_recall("s", "copy", wrapped) == (wrapped, "")


@pytest.mark.anyio
async def test_recall_prefix_never_sent_back_to_consolidator(tmp_path):
    cfg = enabled(tmp_path)
    cfg = replace(cfg, memory=replace(cfg.memory, auto_recall=True, gate_enabled=False))
    with MemoryService(cfg.memory) as service:
        allow(service, content="alpha OLD_RECALL_MARKER")
    host, aux = await open_host(cfg, FakeProvider([[done("完成")]]))
    try:
        await host.execute("prompt", "我偏好 alpha NEW_PREFERENCE_MARKER。")
        user = next(
            entry
            for entry in host.session.state.entries
            if isinstance(entry, MessageEntry) and entry.message.role == "user"
        )
        assert "OLD_RECALL_MARKER" in user.message.text
        await host.request_consolidation()
        await drain(host)
        wire = aux.calls[0][2][0].text
        assert "NEW_PREFERENCE_MARKER" in wire
        assert "OLD_RECALL_MARKER" not in wire and "recalled_memory" not in wire
        with sqlite3.connect(cfg.memory.db_path) as conn:
            assert (
                conn.execute("SELECT native_entry_id FROM recall_contexts").fetchone()[0] == user.id
            )
    finally:
        await host.aclose()


@pytest.mark.anyio
async def test_sensitive_new_text_omitted_before_auxiliary_network(tmp_path):
    cfg = enabled(tmp_path)
    host, aux = await open_host(cfg, FakeProvider([[done("心率 92")]]))
    try:
        await host.execute("prompt", "我偏好 Alpha。我的心率是 92。")
        await host.request_consolidation()
        await drain(host)
        wire = aux.calls[0][2][0].text
        texts = "\n".join(row["text"] for row in json.loads(wire))
        assert "Alpha" in texts and "心率" not in texts and "92" not in texts
    finally:
        await host.aclose()


@pytest.mark.anyio
async def test_timeout_is_unresolved_not_empty_success(tmp_path):
    cfg = enabled(tmp_path)
    release = asyncio.Event()
    aux = Picker(release)
    host = await CodingSessionHost.open(
        cfg,
        FakeProvider([[done()]]),
        consolidator=ConsolidationClient(aux, cfg.model, timeout=0.01),
        allow_consolidation=True,
    )
    await host.execute("prompt", "我偏好 Alpha。")
    await host.request_consolidation()
    await drain(host)
    assert aux.closed.is_set()
    await host.aclose()
    assert len(aux.calls) == 1
    with sqlite3.connect(cfg.memory.db_path) as conn:
        assert conn.execute("SELECT status FROM consolidation_jobs").fetchone()[0] == "timeout"
        assert conn.execute("SELECT count(*) FROM processed_entries").fetchone()[0] == 0


@pytest.mark.anyio
async def test_telegram_force_does_not_open_host_and_is_not_no_model_ack(tmp_path):
    cfg = enabled(tmp_path)
    peer, aux, main = Peer(), Picker(), FakeProvider([])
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
        await app.handle(update(1, "/memory consolidate"))
        await idle(app)
        assert "尚无当前原生会话" in final(app, 1)
        assert app.worker.host is None and not main.calls and not aux.calls
        ack = app.store.db.execute("SELECT text FROM outbox WHERE group_key='1:ack'").fetchone()[0]
        assert "可能" in ack and "不调用模型" not in ack
    finally:
        await close(app, peer)


@pytest.mark.anyio
async def test_cli_consolidation_budget_permissions_and_mock_http(tmp_path, monkeypatch):
    base = load_config(config_file(tmp_path))
    cfg = replace(base, host=replace(base.host, memory=enabled(tmp_path).memory))
    assert cli.create_consolidation_provider(base) is None
    for config, flag in ((cfg, False), (base, True)):
        with pytest.raises(SafeFailure):
            cli.create_consolidation_provider(config, allowed=flag)
    configurations = []
    observed = []

    def handle(request):
        body = json.loads(request.content)
        observed.append(body)
        assert body.get("max_completion_tokens", body.get("max_tokens")) == 4096
        assert not body.get("tools")
        value = json.dumps({"facts": [], "episode": None})
        packets = [
            {
                "id": "synthetic",
                "choices": [
                    {
                        "index": 0,
                        "delta": {"role": "assistant", "content": value},
                        "finish_reason": None,
                    }
                ],
            },
            {
                "id": "synthetic",
                "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 24, "completion_tokens": 4},
            },
        ]
        return httpx.Response(
            200,
            text="".join("data: " + json.dumps(packet) + "\n\n" for packet in packets)
            + "data: [DONE]\n\n",
            headers={"content-type": "text/event-stream"},
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http:

        def factory(configuration):
            configurations.append(configuration)
            return OpenAICompatibleProvider(configuration, client=http)

        monkeypatch.setattr(cli, "OpenAICompatibleProvider", factory)
        provider = cli.create_consolidation_provider(cfg, allowed=True)
        result = await ConsolidationClient(provider, cfg.host.model).distill(Pack("[]", {}, "", {}))
        assert (result.input_tokens, result.output_tokens) == (24, 4)
        assert len(observed) == 1 and observed[0]["model"] == cfg.host.model
        assert configurations[0].base_url == cfg.base_url
        assert configurations[0].max_retries == 0 and configurations[0].timeout_seconds == 30
        assert not cfg.host.memory.db_path.exists()
        await provider.aclose()


@pytest.mark.anyio
async def test_native_sync_command_queues_force_without_main_model_turn(tmp_path):
    cfg = enabled(tmp_path)
    main = FakeProvider([[done()]])
    host, aux = await open_host(cfg, main)
    try:
        await host.execute("prompt", "我偏好 Alpha。")
        ui = Notices()
        host.session.extension_runtime.set_ui_bridge(ui)
        assert host.session.handle_command("/memory consolidate").handled
        await asyncio.wait_for(ui.changed.wait(), 3)
        assert "scheduled" in ui.values[-1]
        await drain(host)
        assert len(main.calls) == 1 and len(aux.calls) == 1
    finally:
        await host.aclose()


@pytest.mark.anyio
async def test_error_event_is_terminal_even_if_provider_later_yields_done(tmp_path):
    cfg = enabled(tmp_path)
    event = AssistantErrorEvent(
        reason="error",
        error=AssistantMessage(
            content="", stop_reason="error", usage=Usage(input=9, output=3, total_tokens=12)
        ),
    )
    aux = FakeProvider([[event, done(json.dumps({"facts": [], "episode": None}))]])
    host, _ = await open_host(cfg, FakeProvider([[done()]]), aux)
    await host.execute("prompt", "我偏好 Alpha。")
    await host.request_consolidation()
    await drain(host)
    await host.aclose()
    with MemoryService(cfg.memory) as service:
        assert service.stats().batches == 0
        assert service.stats().consolidation_input_tokens == 9
        assert service.stats().consolidation_unresolved == 1


@pytest.mark.anyio
@pytest.mark.parametrize("valid", [False, True])
async def test_auxiliary_usage_survives_invalid_json_and_success(tmp_path, valid):
    cfg = enabled(tmp_path)
    event = done(json.dumps({"facts": [], "episode": None}) if valid else "not JSON")
    event.message.usage = Usage(input=20, output=8, total_tokens=28)
    aux = FakeProvider([[event]])
    host, _ = await open_host(cfg, FakeProvider([[done()]]), aux)
    await host.execute("prompt", "我偏好 Alpha。")
    await host.request_consolidation()
    await drain(host)
    await host.aclose()
    with MemoryService(cfg.memory) as service:
        stats = service.stats()
        assert stats.consolidation_input_tokens == 20 and stats.consolidation_output_tokens == 8
        assert stats.consolidation_with_usage == 1
        assert stats.batches == int(valid)
