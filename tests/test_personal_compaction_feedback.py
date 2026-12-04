"""Expected compaction refusals are not unknown model/HTTP failures."""

import re
from pathlib import Path

import pytest

from pi_event_helpers import assistant_error, assistant_start, text_delta
from tau_agent.session import InMemorySessionStorage
from tau_ai import FakeProvider
from tau_personal import ConversationWorker, OutcomeStatus
from tau_personal.persistence.projection import CompactionBoundaryError
from tau_personal.runtime.compaction import CompactionRejected
from tau_personal.runtime.diagnostics import recovered_diagnostic
from test_personal_compact_command import _app, compact_request
from test_personal_compaction_boundaries import (
    complete,
    restored,
)
from test_personal_compaction_boundaries import (
    no_external_network as no_external_network,
)
from test_personal_exception_compaction import seeded
from test_personal_projection import _reply
from test_personal_summary import _summary
from test_personal_worker import _wait
from test_telegram_app import FakeTelegram, update, wait_text


@pytest.mark.anyio
@pytest.mark.parametrize("with_prompt", [False, True])
async def test_preflight_refusal_is_fixed_safe_and_not_a_failure_diagnostic(
    tmp_path: Path, with_prompt
):
    peer = FakeTelegram()
    provider = FakeProvider([_reply("normal synthetic answer")] if with_prompt else [])
    app = _app(tmp_path, peer, provider)
    await app.start()
    try:
        if with_prompt:
            await app.handle_update(update(1, "synthetic user request"))
            await wait_text(peer, "normal synthetic answer")
        await app.handle_update(update(2, "/compact"))
        feedback = await wait_text(peer, "预期拒绝")
        assert "no_old_prefix" in feedback and "摘要模型：未调用" in feedback
        assert re.search(r"请求编号：[0-9a-f]{64}", feedback)
        assert "原因未知" not in feedback and "HTTP：" not in feedback
        assert str(tmp_path) not in feedback and "synthetic user request" not in feedback
        assert app.agent.summary_attempt_count == 0 and len(provider.calls) == int(with_prompt)
        assert app._worker.last_request_error is None and app._worker.last_diagnostic is None
        await app.handle_update(update(3, "/status"))
        status = await wait_text(peer, "最近压缩未发布")
        assert "no_old_prefix" in status and "摘要模型：未调用" in status
        assert len(provider.calls) == int(with_prompt)
    finally:
        await app.aclose()


@pytest.mark.anyio
async def test_summary_only_refusal_is_distinct_and_does_not_generate_again(tmp_path: Path):
    agent, _, provider, _, _ = await seeded(tmp_path)
    worker = await ConversationWorker.load(
        agent, conversation_key="chat", receipt_storage=InMemorySessionStorage()
    )
    async with worker:
        assert (
            await _wait((await worker.submit(compact_request("first"))).ticket)
        ).status == OutcomeStatus.SUCCEEDED
        outcome = await _wait((await worker.submit(compact_request("second"))).ticket)
        assert outcome.status == OutcomeStatus.COMPACTION_REJECTED and outcome.diagnostic is None
        assert "summary_only" in outcome.reply and "未调用" in outcome.reply
        assert worker.last_compaction_notice == outcome.reply and worker.last_diagnostic is None
        assert len(provider.calls) == 1 and agent.summary_attempt_count == 1


@pytest.mark.anyio
@pytest.mark.parametrize("reason,text", [("output", ""), ("not_smaller", "x" * 20000)])
async def test_post_response_refusal_discloses_possible_usage_without_unknown_http(
    tmp_path: Path, reason, text
):
    provider = FakeProvider([_summary(text)])
    agent, _, _, _, _ = await seeded(tmp_path, provider=provider)
    worker = await ConversationWorker.load(
        agent, conversation_key="chat", receipt_storage=InMemorySessionStorage()
    )
    async with worker:
        outcome = await _wait((await worker.submit(compact_request("attempt"))).ticket)
        assert outcome.status == OutcomeStatus.COMPACTION_REJECTED and outcome.diagnostic is None
        assert f"原因代码：{reason}" in outcome.reply and "摘要响应：已收到" in outcome.reply
        assert "可能已有用量" in outcome.reply and "未调用" not in outcome.reply
        assert "HTTP：" not in outcome.reply and "原因未知" not in outcome.reply
        assert len(provider.calls) == 1 and agent.summary_attempt_count == 1
        assert agent.compaction_count == 0 and agent.cache_usage.cache_read == 20


class PartialSummary(FakeProvider):
    def __init__(self):
        super().__init__([])
        self.closed = False

    def stream_response(self, **kwargs):
        self.calls.append((kwargs["model"], kwargs["system"], kwargs["messages"], kwargs["tools"]))

        async def stream():
            try:
                yield assistant_start()
                yield text_delta("x" * 40000)
            finally:
                self.closed = True

        return stream()


@pytest.mark.anyio
async def test_stream_rejection_does_not_claim_no_request_or_zero_usage(tmp_path: Path):
    provider = PartialSummary()
    agent, _, _, _, _ = await seeded(tmp_path, provider=provider)
    worker = await ConversationWorker.load(
        agent, conversation_key="chat", receipt_storage=InMemorySessionStorage()
    )
    async with worker:
        outcome = await _wait((await worker.submit(compact_request("partial"))).ticket)
        assert outcome.status == OutcomeStatus.COMPACTION_REJECTED
        assert "尝试已登记并进入调用流程" in outcome.reply
        assert "未调用" not in outcome.reply and "响应：已收到" not in outcome.reply
        assert provider.closed and len(provider.calls) == 1
        assert agent.summary_attempt_count == 1 and agent.cache_usage.cache_read is None
        assert agent.compaction_count == 0


@pytest.mark.anyio
async def test_restart_recovers_status_without_inventing_refusal_reason_or_usage_phase(
    tmp_path: Path,
):
    agent, _, provider, _, _ = await restored(tmp_path, complete())
    ledger = InMemorySessionStorage()
    worker = await ConversationWorker.load(agent, conversation_key="chat", receipt_storage=ledger)
    async with worker:
        outcome = await _wait((await worker.submit(compact_request("once"))).ticket)
        assert "no_old_prefix" in outcome.reply
    before = await ledger.read_all()
    reopened = await ConversationWorker.load(agent, conversation_key="chat", receipt_storage=ledger)
    async with reopened:
        duplicate = await reopened.submit(compact_request("once"))
        assert duplicate.status == "duplicate"
        recovered = await _wait(duplicate.ticket)
        assert (
            recovered.status == OutcomeStatus.COMPACTION_REJECTED and recovered.diagnostic is None
        )
        assert "未从状态账本恢复" in recovered.reply and "未重新执行摘要" in recovered.reply
        assert "no_old_prefix" not in recovered.reply and "未调用" not in recovered.reply
        assert reopened.last_compaction_notice is None and not provider.calls
    assert await ledger.read_all() == before
    assert recovered_diagnostic("0" * 64, "compaction_rejected") is None


@pytest.mark.anyio
async def test_actual_summary_model_failure_still_has_failure_diagnostic(tmp_path: Path):
    provider = FakeProvider([[assistant_start(), assistant_error("SECRET_RAW_PROVIDER_BODY")]])
    agent, _, _, _, _ = await seeded(tmp_path, provider=provider)
    worker = await ConversationWorker.load(
        agent, conversation_key="chat", receipt_storage=InMemorySessionStorage()
    )
    async with worker:
        outcome = await _wait((await worker.submit(compact_request("model-error"))).ticket)
        assert outcome.status == OutcomeStatus.MODEL_ERROR and outcome.diagnostic is not None
        assert worker.last_compaction_notice is None
        assert "SECRET_RAW_PROVIDER_BODY" not in outcome.diagnostic.status_text()
        assert agent.summary_attempt_count == 1 and agent.compaction_count == 0


@pytest.mark.anyio
@pytest.mark.parametrize("broken", ["tool_structure", "other_validation"])
async def test_boundary_refusals_keep_structured_cause_without_error_body(
    tmp_path: Path, monkeypatch, broken
):
    agent, _, provider, _, path = await seeded(tmp_path)
    journal = agent._journal
    original = journal.plan_compaction
    latest = agent.context_entry_ids[-2]

    def reject(entry_id, **kwargs):
        if entry_id == latest:
            if broken == "tool_structure":
                raise CompactionBoundaryError("unsettled_tool_batch")
            raise ValueError("SECRET_PRIVATE_CAUSE /private/path")
        return original(entry_id, **kwargs)

    monkeypatch.setattr(journal, "plan_compaction", reject)
    before = path.read_bytes()
    with pytest.raises(CompactionRejected) as caught:
        await agent.compact()
    expected = "unsettled_tool_batch" if broken == "tool_structure" else "invalid_history"
    assert caught.value.reason == expected and caught.value.phase == "before_attempt"
    assert "SECRET_PRIVATE" not in caught.value.status_text("0" * 64)
    assert path.read_bytes() == before and not provider.calls


def test_refusal_rendering_uses_whitelisted_fields_not_exception_args():
    error = CompactionRejected("no_old_prefix")
    error.args = ("SECRET_PRIVATE_PROMPT /private/path",)
    rendered = error.status_text("0" * 64)
    assert "SECRET" not in rendered and "/private" not in rendered
    with pytest.raises(ValueError):
        error.status_text("not-a-request-token")
