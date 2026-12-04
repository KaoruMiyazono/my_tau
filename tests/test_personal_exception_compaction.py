"""Versioned exception-aware compaction; all histories/providers are disposable fakes."""

import asyncio
import json
from pathlib import Path

import pytest

from tau_agent.messages import AssistantMessage, Usage, UserMessage
from tau_agent.session import CompactionEntry, CustomEntry, MessageEntry, SessionInfoEntry
from tau_ai import FakeProvider
from tau_personal import PersonalAgent, SessionPersistenceError
from tau_personal.persistence.evidence import digest_text
from tau_personal.persistence.projection import (
    SUMMARY_NOTICE,
    CompactionBoundaryError,
    plan_compaction,
    summary_prefix,
)
from tau_personal.persistence.summary import (
    ReportedUsage,
    SummaryFinish,
    SummaryStart,
    SummaryStartV2,
)
from tau_personal.runtime.compaction import CompactionRejected, summary_material, summary_system
from tau_personal.runtime.context import ContextBudget
from test_personal_compact_command import GateSummary
from test_personal_compaction_boundaries import (
    complete,
    restored,
    tool_span,
    unfinished,
)
from test_personal_compaction_boundaries import (
    no_external_network as no_external_network,
)
from test_personal_projection import _reply
from test_personal_summary import _summary


async def seeded(tmp_path, reason="error", *, provider=None):
    messages = unfinished(reason) + complete()
    messages[0].content = UserMessage(content="synthetic old request " * 600).content
    if isinstance(messages[1], AssistantMessage):
        messages[1].error_message = "SECRET_ERROR_BODY https://private.invalid/key"
    return await restored(tmp_path, messages, provider=provider)


async def publish_fixture(agent, storage, *, policy=2, text="brief synthetic old work"):
    journal = agent._journal
    assert journal is not None
    plan = journal.plan_compaction(agent.context_entry_ids[-2], policy_version=policy)
    material, omitted = summary_material(plan)
    system = summary_system(plan)
    estimate = ContextBudget().estimate(
        system=system, messages=[UserMessage(content=material)], tools=[]
    )
    fields = dict(
        first_kept_entry_id=plan.first_kept_entry_id,
        source_head_id=plan.head_id,
        source_digest=plan.source_digest,
        source_entry_ids=list(plan.source_entry_ids),
        payload_digest=digest_text(system + "\n" + material),
        omitted_thinking_ids=list(omitted),
        model="fake",
        input_tokens_estimate=estimate.total_tokens,
        input_chars=len(material),
        output_reserve=4096,
    )
    start = (
        SummaryStartV2(**fields, evidence_digest=digest_text(plan.evidence_json))
        if policy == 2
        else SummaryStart(**fields)
    )
    attempt = await journal.start_summary(start)
    usage = Usage(input=100, output=5, cache_read=20)
    await journal.finish_summary(
        SummaryFinish(
            attempt_id=attempt,
            status="response",
            output_digest=digest_text(text),
            usage=usage,
            reported=ReportedUsage(input_tokens=120, output_tokens=5, cache_read=20),
        )
    )
    fresh = journal.plan_compaction(plan.first_kept_entry_id, policy_version=policy)
    entry = await journal.publish_compaction(
        fresh,
        text,
        tokens_before=agent.context_usage.total_tokens,
        validate_projection=agent._validate_compacted_context,
        attempt_id=attempt,
        usage=usage,
    )
    return entry, fresh, await storage.read_all()


@pytest.mark.anyio
@pytest.mark.parametrize(
    "reason", ["error", "aborted", "length", "empty_stop", "unanswered", "tool_without_final"]
)
async def test_new_policy_selects_stable_failures_while_legacy_policy_stays_strict(
    tmp_path: Path, reason
):
    agent, storage, provider, _, _ = await seeded(tmp_path, reason)
    rows = await storage.read_all()
    boundary = agent.context_entry_ids[-2]
    with pytest.raises(ValueError):
        plan_compaction(rows, boundary)
    plan = plan_compaction(rows, boundary, policy_version=2)
    material, _ = summary_material(plan)
    payload = json.loads(material)
    assert payload["serialization_version"] == 2 and payload["archive_evidence"]
    assert "SECRET_ERROR_BODY" not in material and "private.invalid" not in material
    assert "latest request" not in material
    assert "异常证据" in summary_prefix(plan)
    assert "SECRET_ERROR_BODY" not in summary_prefix(plan)
    assert not provider.calls


@pytest.mark.anyio
@pytest.mark.parametrize("policy", [1, 2])
async def test_old_v2_and_new_v3_checkpoint_roundtrip_without_usage_double_count(
    tmp_path: Path, policy
):
    if policy == 1:
        agent, storage, _, config, path = await restored(
            tmp_path, complete("old", long=True) + complete()
        )
    else:
        agent, storage, _, config, path = await seeded(tmp_path)
    original, before = agent.history_messages, path.read_bytes()
    entry, plan, rows = await publish_fixture(agent, storage, policy=policy)
    assert rows[-1].data["version"] == (3 if policy == 2 else 2)
    assert entry.summary == summary_prefix(plan) + "brief synthetic old work"
    saved = path.read_bytes()
    fresh = FakeProvider([])
    reopened = await PersonalAgent.load(config, provider=fresh, storage=storage)
    assert reopened.history_messages == original and path.read_bytes() == saved
    assert (
        saved.startswith(before)
        and reopened.compaction_count == reopened.summary_attempt_count == 1
    )
    assert reopened.cache_usage.cache_read == 20 and not fresh.calls
    if policy == 2:
        assert "生成失败" in reopened.messages[0].text
        with pytest.raises(ValueError):
            reopened.plan_compaction(reopened.context_entry_ids[-2])


@pytest.mark.anyio
@pytest.mark.parametrize(
    "kind",
    [
        "artifact",
        "evidence",
        "renderer",
        "renderer_bool",
        "receipt_renderer_bool",
        "policy",
        "unknown_version",
        "output",
        "payload",
        "material_size",
        "source",
        "body",
        "extra",
    ],
)
async def test_new_records_reject_tampering_without_writing_history(tmp_path: Path, kind):
    agent, storage, _, config, path = await seeded(tmp_path)
    _, _, rows = await publish_fixture(agent, storage)
    receipt = rows[-1]
    assert isinstance(receipt, CustomEntry)
    start = next(e for e in rows if isinstance(e, CustomEntry) and e.data.get("phase") == "started")
    finish = next(
        e for e in rows if isinstance(e, CustomEntry) and e.data.get("phase") == "finished"
    )
    if kind == "artifact":
        receipt.data["artifact_digest"] = "0" * 64
    elif kind == "evidence":
        receipt.data["evidence_digest"] = "0" * 64
    elif kind == "renderer":
        receipt.data["renderer_version"] = 2
    elif kind == "renderer_bool":
        start.data["renderer_version"] = True
    elif kind == "receipt_renderer_bool":
        receipt.data["renderer_version"] = True
    elif kind == "policy":
        start.data["policy_version"] = 1
    elif kind == "unknown_version":
        start.data["version"] = 99
    elif kind == "output":
        finish.data["output_digest"] = "0" * 64
    elif kind == "payload":
        start.data["payload_digest"] = "0" * 64
    elif kind == "material_size":
        start.data["input_chars"] = 1
    elif kind == "source":
        start.data["source_entry_ids"] = ["wrong"]
    elif kind == "body":
        checkpoint = next(e for e in rows if isinstance(e, CompactionEntry))
        checkpoint.summary += "tampered"
    else:
        receipt.data["unrecognized"] = True
    path.write_text("".join(e.model_dump_json() + "\n" for e in rows))
    bad = path.read_bytes()
    with pytest.raises(SessionPersistenceError):
        await PersonalAgent.load(config, provider=FakeProvider([]), storage=storage)
    assert path.read_bytes() == bad


@pytest.mark.anyio
async def test_bad_new_start_is_rejected_before_journal_append(tmp_path: Path):
    agent, storage, _, _, path = await seeded(tmp_path)
    journal = agent._journal
    assert journal is not None
    plan = journal.plan_compaction(agent.context_entry_ids[-2], policy_version=2)
    before = path.read_bytes()
    bad = SummaryStartV2(
        first_kept_entry_id=plan.first_kept_entry_id,
        source_head_id=plan.head_id,
        source_digest=plan.source_digest,
        source_entry_ids=list(plan.source_entry_ids),
        payload_digest="0" * 64,
        omitted_thinking_ids=[],
        model="fake",
        input_tokens_estimate=1,
        input_chars=1,
        output_reserve=4096,
        evidence_digest=digest_text(plan.evidence_json),
    )
    with pytest.raises(ValueError, match="material or evidence"):
        await journal.start_summary(bad)
    assert path.read_bytes() == before and len(await storage.read_all()) > 3


@pytest.mark.anyio
async def test_repeated_v3_compaction_keeps_evidence_without_hidden_body_replay(tmp_path: Path):
    provider = FakeProvider(
        [
            _summary("first synthetic summary"),
            _reply("new answer"),
            _summary("second synthetic summary"),
        ]
    )
    agent, storage, _, config, path = await seeded(tmp_path, provider=provider)
    await agent.compact()
    await agent.run("new user request")
    original = agent.history_messages
    with pytest.raises(ValueError, match="Legacy publication"):
        plan_compaction(await storage.read_all(), agent.context_entry_ids[-2], policy_version=1)
    await agent.compact()
    material = provider.calls[-1][2][0].text
    assert "synthetic old request" not in material and "SECRET_ERROR_BODY" not in material
    assert len(json.loads(material)["archive_evidence"]) == 1
    assert "生成失败" in agent.messages[0].text and agent.history_messages == original
    assert agent.compaction_count == agent.summary_attempt_count == 2
    assert agent.cache_usage.cache_read == 40
    saved = path.read_bytes()
    fresh = FakeProvider([])
    reopened = await PersonalAgent.load(config, provider=fresh, storage=storage)
    assert reopened.messages == agent.messages and reopened.cache_usage == agent.cache_usage
    assert path.read_bytes() == saved and not fresh.calls


@pytest.mark.anyio
@pytest.mark.parametrize("legacy", [1, 2])
async def test_legacy_checkpoint_upgrades_with_archived_tool_error_metadata_only(
    tmp_path: Path, legacy
):
    agent, storage, _, config, _ = await restored(
        tmp_path, tool_span(recovered=True) + complete(long=True)
    )
    if legacy == 1:
        await agent.publish_compaction(
            agent.plan_compaction(agent.context_entry_ids[-2]), summary="legacy synthetic summary"
        )
    else:
        await publish_fixture(agent, storage, policy=1, text="legacy synthetic summary")
    provider = FakeProvider([_reply("new answer"), _summary("new synthetic summary")])
    agent = await PersonalAgent.load(config, provider=provider, storage=storage)
    await agent.run("new user request")
    await agent.compact()
    material = provider.calls[-1][2][0].text
    assert "synthetic failed tool result" not in material
    assert json.loads(material)["archive_evidence"][0]["tool_error_or_unconfirmed"] is True
    assert "工具报告错误或原结果未确认" in agent.messages[0].text
    assert agent.summary_attempt_count == (1 if legacy == 1 else 2)
    assert agent.cache_usage.cache_read == (20 if legacy == 1 else 40)
    assert not (tmp_path / "replayed.txt").exists()


@pytest.mark.anyio
async def test_oversized_evidence_refuses_before_summary_start(tmp_path: Path, monkeypatch):
    agent, _, provider, _, path = await seeded(tmp_path)
    monkeypatch.setattr("tau_personal.runtime.agent.MAX_SUMMARY_CHARS", 1)
    before = path.read_bytes()
    with pytest.raises(CompactionRejected) as caught:
        await agent.compact()
    assert caught.value.reason == "evidence_budget"
    assert not provider.calls and agent.summary_attempt_count == 0
    assert path.read_bytes() == before


@pytest.mark.anyio
async def test_final_budget_includes_evidence_and_failed_publication_keeps_usage(
    tmp_path: Path, monkeypatch
):
    agent, storage, _, _, path = await seeded(tmp_path)
    plan = plan_compaction(await storage.read_all(), agent.context_entry_ids[-2], policy_version=2)
    overhead = len(summary_prefix(plan)) - len(SUMMARY_NOTICE)
    cap = overhead + 50
    provider = FakeProvider([_summary("x" * (cap - 1))])
    agent = await PersonalAgent.load(agent._config, provider=provider, storage=storage)
    monkeypatch.setattr("tau_personal.runtime.agent.MAX_SUMMARY_CHARS", cap)
    monkeypatch.setattr("tau_personal.persistence.projection.MAX_SUMMARY_CHARS", cap)
    original = agent.history_messages
    with pytest.raises(CompactionRejected) as caught:
        await agent.compact()
    assert caught.value.reason == "not_smaller"
    assert len(provider.calls) == 1 and agent.summary_attempt_count == 1
    assert agent.compaction_count == 0 and agent.cache_usage.cache_read == 20
    assert agent.history_messages == original and path.exists()


@pytest.mark.anyio
async def test_exception_summary_cancel_awaits_cleanup_and_never_replays(tmp_path: Path):
    provider = GateSummary()
    agent, storage, _, config, _ = await seeded(tmp_path, provider=provider)
    original = agent.history_messages
    task = asyncio.create_task(agent.compact())
    await asyncio.wait_for(provider.entered.wait(), 5)
    with pytest.raises(RuntimeError):
        await agent.run("must not overlap")
    agent.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert provider.closed and agent.history_messages == original
    assert agent.summary_attempt_count == 1 and agent.compaction_count == 0
    fresh = FakeProvider([])
    reopened = await PersonalAgent.load(config, provider=fresh, storage=storage)
    assert reopened.history_messages == original and not fresh.calls
    assert reopened.summary_attempt_count == 1 and reopened.compaction_count == 0


def test_new_policy_still_rejects_unpaired_tool_history():
    messages = tool_span()[:2] + complete()
    entries = [SessionInfoEntry(cwd="synthetic-workspace")]
    for message in messages:
        entries.append(MessageEntry(parent_id=entries[-1].id, message=message))
    with pytest.raises(CompactionBoundaryError) as caught:
        plan_compaction(entries, entries[3].id, policy_version=2)
    assert caught.value.reason == "unsettled_tool_batch"
