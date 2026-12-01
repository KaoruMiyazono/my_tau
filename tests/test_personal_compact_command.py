"""C2.2b: compact is durable FIFO work; cancel is out-of-band, delivery never reruns it."""

import asyncio
from pathlib import Path

import pytest

from tau_agent.session import InMemorySessionStorage
from tau_ai import FakeProvider
from tau_personal import AgentRequest, ConversationWorker, OutcomeStatus
from tau_personal.channels.telegram.app import TelegramApplication, TelegramSettings
from tau_personal.channels.telegram.client import TelegramError
from test_personal_projection import _ready, _reply
from test_personal_summary import _summary
from test_personal_worker import _request, _wait
from test_telegram_app import FakeTelegram, no_sleep, update, wait_text


def compact_request(mid):
    return AgentRequest(_request(mid).identity, "", kind="compact")


def _app(tmp_path, peer, provider):
    return TelegramApplication(
        TelegramSettings(
            user_id=7, chat_id=7, model="fake", cwd=tmp_path, data_dir=tmp_path / "data"
        ),
        client=peer,
        provider=provider,
        clock=lambda: 1000,
        sleep=no_sleep,
    )


async def until(predicate):
    async def wait():
        while not predicate():
            await asyncio.sleep(0)

    await asyncio.wait_for(wait(), 5)


class GateSummary(FakeProvider):
    def __init__(self):
        super().__init__(
            [_reply("old reply " * 800), _reply("recent reply"), _reply("after cancel")]
        )
        self.entered = asyncio.Event()
        self.release = asyncio.Event()
        self.closed = False
        self.signal = None

    def stream_response(self, **kwargs):
        if kwargs["tools"]:
            return super().stream_response(**kwargs)
        self.calls.append((kwargs["model"], kwargs["system"], kwargs["messages"], kwargs["tools"]))
        self.signal = kwargs["signal"]

        async def stream():
            try:
                self.entered.set()
                await self.release.wait()
                for event in _summary():
                    yield event
            finally:
                self.closed = True

        return stream()


@pytest.mark.anyio
async def test_fifo_and_restart_duplicate_do_not_regenerate_summary(tmp_path: Path):
    provider = FakeProvider(
        [
            _reply("old " * 1700),
            _reply("recent"),
            _reply("ahead " * 500),
            _summary("PRIVATE_SUMMARY_BODY"),
            _reply("after"),
        ]
    )
    agent, storage, _, _ = await _ready(tmp_path, provider=provider)
    receipts = InMemorySessionStorage()
    worker = await ConversationWorker.load(agent, conversation_key="chat", receipt_storage=receipts)
    started = []
    worker.subscribe(
        lambda e: started.append(e.identity.message_id) if e.phase == "started" else None
    )
    async with worker:
        first = await worker.submit(_request("1", "queued ahead"))
        compact = await worker.submit(compact_request("2"))
        last = await worker.submit(_request("3", "queued after"))
        assert (await _wait(first.ticket)).status == OutcomeStatus.SUCCEEDED
        result = await _wait(compact.ticket)
        assert result.status == OutcomeStatus.SUCCEEDED and "手动压缩完成" in result.reply
        assert "PRIVATE_SUMMARY_BODY" not in result.reply
        assert (await _wait(last.ticket)).reply == "after"
        assert started == ["1", "2", "3"]
        assert len(provider.calls) == 5 and provider.calls[3][3] == []
        assert (
            "queued ahead" not in provider.calls[3][2][0].text
        )  # selected at execution, retain latest
        assert "recent prompt" in provider.calls[3][2][0].text
        assert not any(m.text == "/compact" for m in agent.history_messages)
        assert (await worker.submit(compact_request("2"))).status == "duplicate"
        assert len(provider.calls) == 5
    restarted = await ConversationWorker.load(
        agent, conversation_key="chat", receipt_storage=receipts
    )
    async with restarted:
        duplicate = await _wait((await restarted.submit(compact_request("2"))).ticket)
        assert duplicate.status == OutcomeStatus.SUCCEEDED and duplicate.reply is None
        assert len(provider.calls) == 5 and agent.summary_attempt_count == 1


@pytest.mark.anyio
async def test_compact_capacity_cancel_and_next_prompt_remain_independent(tmp_path: Path):
    provider = GateSummary()
    agent, _, _, _ = await _ready(tmp_path, provider=provider)
    worker = await ConversationWorker.load(
        agent, conversation_key="chat", receipt_storage=InMemorySessionStorage(), max_pending=1
    )
    async with worker:
        compact = await worker.submit(compact_request("1"))
        await asyncio.wait_for(provider.entered.wait(), 5)
        assert worker.active_kind == "compact"
        following = await worker.submit(_request("2", "after"))
        assert (await worker.submit(compact_request("3"))).status == "full"
        cancelled = await worker.submit(_request("4", kind="cancel"))
        assert (await _wait(cancelled.ticket)).status == OutcomeStatus.CANCEL_REQUESTED
        assert (await _wait(compact.ticket)).status == OutcomeStatus.CANCELLED
        assert (await _wait(following.ticket)).reply == "after cancel"
        assert provider.closed and provider.signal.is_cancelled()
        assert worker.is_running and agent.compaction_count == 0
        assert agent.summary_attempt_count == 1 and len(provider.calls) == 4


@pytest.mark.anyio
async def test_shutdown_does_not_run_pending_compactions(tmp_path: Path):
    provider = GateSummary()
    agent, _, _, _ = await _ready(tmp_path, provider=provider)
    worker = await ConversationWorker.load(
        agent, conversation_key="chat", receipt_storage=InMemorySessionStorage()
    )
    worker.start()
    first = await worker.submit(compact_request("1"))
    await asyncio.wait_for(provider.entered.wait(), 5)
    second = await worker.submit(compact_request("2"))
    await worker.aclose()
    assert (await _wait(first.ticket)).status == OutcomeStatus.CANCELLED
    assert (await _wait(second.ticket)).status == OutcomeStatus.NOT_RUN
    assert len(provider.calls) == 3 and agent.summary_attempt_count == 1


@pytest.mark.anyio
async def test_command_results_status_and_duplicate_never_echo_summary(tmp_path: Path):
    peer = FakeTelegram()
    provider = FakeProvider(
        [_reply("OLD_PRIVATE_REPLY " * 600), _reply("recent"), _summary("PRIVATE_SUMMARY_BODY")]
    )
    app = _app(tmp_path, peer, provider)
    await app.start()
    try:
        await app.handle_update(update(1, "OLD_PRIVATE_PROMPT"))
        await wait_text(peer, "OLD_PRIVATE_REPLY")
        await app.handle_update(update(2, "recent prompt"))
        await wait_text(peer, "recent")
        old = app.agent.history_messages
        await app.handle_update(update(3, "/compact@tau_test_bot"))
        ack = await wait_text(peer, "已接纳手动压缩")
        result = await wait_text(peer, "手动压缩完成")
        assert "可能计费" in ack and "PRIVATE_SUMMARY_BODY" not in result
        assert app.agent.history_messages == old and app.agent.compaction_count == 1
        assert len(provider.calls) == 3
        await app.handle_update(update(4, "/status"))
        status = await wait_text(peer, "摘要已登记 1 次")
        assert "PRIVATE_SUMMARY_BODY" not in status and "OLD_PRIVATE_PROMPT" not in status
        await app.handle_update(update(3, "/compact@tau_test_bot"))
        assert len(provider.calls) == 3 and app.agent.summary_attempt_count == 1
    finally:
        await app.aclose()


@pytest.mark.anyio
@pytest.mark.parametrize("case", ["other_bot", "args", "user", "group", "stale", "edited"])
async def test_unauthorized_or_unsupported_commands_do_not_load_agent(tmp_path: Path, case):
    peer, provider = FakeTelegram(), FakeProvider([])
    app = _app(tmp_path, peer, provider)
    await app.start()
    try:
        incoming = update(1, "/compact")
        if case == "other_bot":
            incoming = update(1, "/compact@someone_else")
        elif case == "args":
            incoming = update(1, "/compact instructions")
        elif case == "user":
            incoming = update(1, "/compact", sender=8)
        elif case == "group":
            incoming = update(1, "/compact", private=False)
        elif case == "stale":
            incoming = update(1, "/compact", date=999)
        else:
            incoming = {"update_id": 1, "edited_message": incoming["message"]}
        await app.handle_update(incoming)
        assert app.agent is None and not provider.calls
        assert not (tmp_path / "data" / "sessions").exists()
    finally:
        await app.aclose()


@pytest.mark.anyio
async def test_fresh_command_is_safe_refusal_not_empty_business_prompt(tmp_path: Path):
    peer, provider = FakeTelegram(), FakeProvider([])
    app = _app(tmp_path, peer, provider)
    await app.start()
    try:
        await app.handle_update(update(1, "/compact"))
        text = await wait_text(peer, "未压缩")
        assert "没有可摘要" in text and not provider.calls
        assert not app.agent.history_messages
        assert app.agent.summary_attempt_count == 0
    finally:
        await app.aclose()


@pytest.mark.anyio
async def test_cancel_command_status_and_new_session_wait_for_summary_cleanup(tmp_path: Path):
    provider, peer = GateSummary(), FakeTelegram()
    app = _app(tmp_path, peer, provider)
    await app.start()
    try:
        await app.handle_update(update(1, "old"))
        await wait_text(peer, "old reply")
        await app.handle_update(update(2, "recent prompt"))
        await wait_text(peer, "recent reply")
        old_id = app.session_id
        await app.handle_update(update(3, "/compact"))
        await asyncio.wait_for(provider.entered.wait(), 5)
        await app.handle_update(update(4, "/status"))
        await wait_text(peer, "Agent 压缩中")
        await app.handle_update(update(5, "/new"))
        await wait_text(peer, "已新建会话")
        assert provider.closed and provider.signal.is_cancelled()
        assert app.session_id != old_id and not app.agent.history_messages
        assert (tmp_path / "data" / "sessions" / f"{old_id}.jsonl").exists()
        assert len(provider.calls) == 3
    finally:
        await app.aclose()


class LostSummaryAck(FakeTelegram):
    def __init__(self):
        super().__init__()
        self.losses = 0

    async def send_message(self, chat_id, text):
        if text.startswith("手动压缩完成"):
            self.losses += 1
            raise TelegramError("sendMessage", kind="network", uncertain=True)
        return await super().send_message(chat_id, text)


@pytest.mark.anyio
async def test_lost_delivery_ack_and_restart_do_not_regenerate_or_resend_compaction(tmp_path: Path):
    peer = LostSummaryAck()
    provider = FakeProvider([_reply("large " * 2000), _reply("recent"), _summary()])
    app = _app(tmp_path, peer, provider)
    await app.start()
    try:
        await app.handle_update(update(1, "old"))
        await wait_text(peer, "large")
        await app.handle_update(update(2, "recent prompt"))
        await wait_text(peer, "recent")
        await app.handle_update(update(3, "/compact"))
        await until(lambda: app.state.failed_count == 1)
        assert peer.losses == 1 and len(provider.calls) == 3
        assert app.agent.compaction_count == 1
    finally:
        await app.aclose()
    fresh_peer = FakeTelegram()
    replay = _app(tmp_path, fresh_peer, FakeProvider([]))
    await replay.start()
    try:
        await replay.handle_update(update(3, "/compact"))
        assert replay.agent is None and not fresh_peer.sent
        assert replay.state.failed_count == 1
    finally:
        await replay.aclose()


@pytest.mark.anyio
async def test_real_http_adapters_receive_tools_empty_and_reply_only_counts(tmp_path: Path):
    from test_personal_delivery import _Peers, _running
    from test_personal_delivery import _reply as wire_reply

    peers = _Peers(
        [wire_reply("long reply " * 800), wire_reply("recent"), wire_reply("PRIVATE_MODEL_SUMMARY")]
    )
    async with _running(tmp_path, peers) as app:
        peers.push(1, "old")
        await peers.wait_text("long reply")
        peers.push(2, "recent prompt")
        await peers.wait_text("recent")
        peers.push(3, "/compact")
        text = await peers.wait_text("手动压缩完成")
        assert "PRIVATE_MODEL_SUMMARY" not in text
        assert len(peers.model_requests) == 3
        assert peers.model_requests[-1].get("tools", []) == []
        assert app.agent.compaction_count == 1 and app.agent.summary_attempt_count == 1


@pytest.mark.anyio
async def test_cancel_command_keeps_following_prompt_and_reports_cleanup(tmp_path: Path):
    provider, peer = GateSummary(), FakeTelegram()
    app = _app(tmp_path, peer, provider)
    await app.start()
    try:
        await app.handle_update(update(1, "old"))
        await wait_text(peer, "old reply")
        await app.handle_update(update(2, "recent prompt"))
        await wait_text(peer, "recent reply")
        await app.handle_update(update(3, "/compact"))
        await asyncio.wait_for(provider.entered.wait(), 5)
        await app.handle_update(update(4, "queued after compact"))
        await app.handle_update(update(5, "/cancel"))
        text = await wait_text(peer, "任务已取消")
        assert "压缩若已提交" in text
        await wait_text(peer, "after cancel")
        assert len(provider.calls) == 4 and provider.closed
        assert app.agent.compaction_count == 0 and app.agent.summary_attempt_count == 1
        assert app._worker.is_running
    finally:
        await app.aclose()


@pytest.mark.anyio
@pytest.mark.parametrize("started", [False, True])
async def test_restarted_accepted_compact_is_not_an_execution_queue(tmp_path: Path, started):
    from tau_personal.runtime.requests import RequestLedger

    agent, _, provider, _ = await _ready(tmp_path)
    receipts = InMemorySessionStorage()
    ledger = await RequestLedger.load(receipts, "chat")
    request = compact_request("old")
    await ledger.accept(request, agent.session_id)
    if started:
        await ledger.start(request.identity)
    restarted = await ConversationWorker.load(
        agent, conversation_key="chat", receipt_storage=receipts
    )
    async with restarted:
        outcome = await _wait((await restarted.submit(request)).ticket)
        assert outcome.status == (OutcomeStatus.INTERRUPTED if started else OutcomeStatus.NOT_RUN)
        assert len(provider.calls) == 2 and agent.summary_attempt_count == 0


@pytest.mark.anyio
async def test_http_403_in_summary_is_safe_compaction_diagnostic_not_business_output(
    tmp_path: Path,
):
    import json

    import httpx

    from test_personal_delivery import _Peers, _running
    from test_personal_delivery import _reply as wire_reply

    class Denied(_Peers):
        def model_http(self, request):
            if len(self.model_requests) == 2:
                self.model_requests.append(json.loads(request.content))
                return httpx.Response(403, json={"error": {"message": "PRIVATE_KEY_BODY_URL"}})
            return super().model_http(request)

    peers = Denied([wire_reply("long " * 2000), wire_reply("recent")])
    async with _running(tmp_path, peers) as app:
        peers.push(1, "old")
        await peers.wait_text("long")
        peers.push(2, "recent prompt")
        await peers.wait_text("recent")
        peers.push(3, "/compact")
        text = await peers.wait_text("HTTP：403")
        assert "上下文摘要/发布" in text and "PRIVATE_KEY_BODY_URL" not in text
        assert len(peers.model_requests) == 3
        assert app.agent.summary_attempt_count == 1 and app.agent.compaction_count == 0
        history = tmp_path / "data" / "sessions" / f"{app.session_id}.jsonl"
        assert "PRIVATE_KEY_BODY_URL" not in history.read_text()


@pytest.mark.anyio
@pytest.mark.parametrize("after_commit", [False, True])
async def test_summary_usage_commit_fault_blocks_publication_and_never_regenerates(
    tmp_path: Path, after_commit
):
    from tau_agent.session import CustomEntry
    from tau_personal.persistence.summary import SUMMARY_NAMESPACE

    class Fault(InMemorySessionStorage):
        fail = True

        async def append_batch(self, entries):
            if self.fail and any(
                isinstance(e, CustomEntry)
                and e.namespace == SUMMARY_NAMESPACE
                and e.data.get("phase") == "finished"
                for e in entries
            ):
                if after_commit:
                    await super().append_batch(entries)
                raise OSError("accounting acknowledgement unavailable")
            return await super().append_batch(entries)

    storage = Fault()
    provider = FakeProvider([_reply("long " * 2000), _reply("recent"), _summary(), _reply("after")])
    agent, _, _, _ = await _ready(tmp_path, storage, provider)
    worker = await ConversationWorker.load(
        agent, conversation_key="chat", receipt_storage=InMemorySessionStorage()
    )
    async with worker:
        request = compact_request("1")
        outcome = await _wait((await worker.submit(request)).ticket)
        assert outcome.status == OutcomeStatus.STORAGE_ERROR and agent.compaction_count == 0
        assert len(provider.calls) == 3
        storage.fail = False
        assert (await worker.submit(request)).status == "duplicate"
        following = await _wait((await worker.submit(_request("2", "after"))).ticket)
        assert following.status == OutcomeStatus.SUCCEEDED and len(provider.calls) == 4
        assert agent.compaction_count == 0 and agent.summary_attempt_count == 1
        assert agent.cache_usage.cache_read == 20
