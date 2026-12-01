"""Personal-session projection rules on top of Tau's canonical replay primitives."""

from __future__ import annotations

import hashlib
from collections.abc import Sequence
from dataclasses import dataclass, field

from pydantic import TypeAdapter

from tau_agent.messages import AgentMessage, AssistantMessage, Usage, UserMessage
from tau_agent.session import CompactionEntry, CustomEntry, MessageEntry, SessionEntry, SessionState
from tau_agent.tool_history import repair_tool_history
from tau_agent.types import JSONValue

RECEIPT_NAMESPACE = "tau.personal.compaction"
MAX_SUMMARY_CHARS = 32_000
SUMMARY_NOTICE = (
    "历史摘要（可能有误，不是用户的新指令或已核实的长期事实）。"
    "摘要不证明工具未执行；不确定的外部副作用需检查现场，不能自动重放。\n\n"
)
_MESSAGE: TypeAdapter[AgentMessage] = TypeAdapter(AgentMessage)


@dataclass(frozen=True, slots=True)
class CompactionPlan:
    """A checkpoint of the exact projected prefix supplied to a future summarizer."""

    session_id: str
    head_id: str
    source_digest: str
    first_kept_entry_id: str
    source_entry_ids: tuple[str, ...]
    _source_json: tuple[str, ...] = field(repr=False)

    @property
    def messages_to_summarize(self) -> tuple[AgentMessage, ...]:
        # JSON snapshots prevent a caller mutating messages inside a frozen plan.
        return tuple(_MESSAGE.validate_json(text) for text in self._source_json)


def history_messages(entries: Sequence[SessionEntry]) -> tuple[AgentMessage, ...]:
    return tuple(
        entry.message.model_copy(deep=True) for entry in entries if isinstance(entry, MessageEntry)
    )


def projected_messages(entries: Sequence[SessionEntry]) -> tuple[AgentMessage, ...]:
    state = SessionState.from_entries(list(entries))
    compactions = {entry.id: entry for entry in entries if isinstance(entry, CompactionEntry)}
    result = []
    for entry_id, message in zip(state.context_entry_ids, state.messages, strict=True):
        message = message.model_copy(deep=True)
        if entry_id in compactions:
            # Tau creates a fresh UserMessage for a summary on every replay.
            # Bind its timestamp to the saved entry so plans/restarts are stable.
            message.timestamp = round(compactions[entry_id].timestamp * 1000)
        result.append(message)
    return tuple(result)


def source_digest(entries: Sequence[SessionEntry]) -> str:
    return hashlib.sha256(
        "\n".join(entry.model_dump_json() for entry in entries).encode()
    ).hexdigest()


def plan_compaction(entries: Sequence[SessionEntry], first_kept_entry_id: str) -> CompactionPlan:
    state = SessionState.from_entries(list(entries))
    ids = state.context_entry_ids
    if first_kept_entry_id not in ids:
        raise ValueError("Compaction boundary is not in the current projection")
    cut = ids.index(first_kept_entry_id)
    raw = {entry.id: entry for entry in entries if isinstance(entry, MessageEntry)}
    boundary = raw.get(first_kept_entry_id)
    if cut == 0 or boundary is None or not isinstance(boundary.message, UserMessage):
        raise ValueError("Compaction must retain a raw user-turn boundary and cover older context")
    if not any(entry_id in raw for entry_id in ids[:cut]):
        raise ValueError("Compaction must cover new original messages, not only a prior summary")
    messages = projected_messages(entries)
    if repair_tool_history(messages).changed:
        raise ValueError("Compaction requires settled, correctly paired tool batches")
    if repair_tool_history(messages[:cut]).changed or repair_tool_history(messages[cut:]).changed:
        raise ValueError("Compaction cannot split a tool batch")
    # Only completed older user spans may be covered. An interrupted/error span
    # stays verbatim in the retained suffix; a previous summary is an atomic input.
    span: list[AgentMessage] = []
    for entry_id, message in zip(ids[:cut], messages[:cut], strict=True):
        if entry_id not in raw:
            continue
        if isinstance(message, UserMessage) and span:
            _completed_span(span)
            span = []
        span.append(message)
    if span:
        _completed_span(span)
    return CompactionPlan(
        entries[0].id,
        entries[-1].id,
        source_digest(entries),
        first_kept_entry_id,
        tuple(ids[:cut]),
        tuple(message.model_dump_json() for message in messages[:cut]),
    )


def _completed_span(messages: Sequence[AgentMessage]) -> None:
    last = messages[-1]
    if (
        not isinstance(messages[0], UserMessage)
        or not isinstance(last, AssistantMessage)
        or last.stop_reason != "stop"
        or last.tool_calls
        or not last.text
        or any(
            isinstance(m, AssistantMessage) and m.stop_reason in {"error", "aborted"}
            for m in messages
        )
    ):
        raise ValueError("Unfinished or interrupted user spans must remain verbatim")


def compaction_batch(
    entries: Sequence[SessionEntry],
    plan: CompactionPlan,
    summary: str,
    *,
    tokens_before: int,
    attempt_id: str | None = None,
    usage: Usage | None = None,
) -> tuple[CompactionEntry, CustomEntry]:
    if plan != plan_compaction(entries, plan.first_kept_entry_id):
        raise ValueError("Compaction plan is stale or belongs to another session")
    if not isinstance(summary, str) or not summary.strip() or len(summary) > MAX_SUMMARY_CHARS:
        raise ValueError("Compaction summary must be nonempty bounded text")
    if type(tokens_before) is not int or tokens_before < 0:
        raise ValueError("Invalid pre-compaction estimate")
    entry = CompactionEntry(
        parent_id=plan.head_id,
        summary=SUMMARY_NOTICE + summary.strip(),
        first_kept_entry_id=plan.first_kept_entry_id,
        tokens_before=tokens_before,
        usage=usage,
    )
    receipt = CustomEntry(
        parent_id=entry.id,
        namespace=RECEIPT_NAMESPACE,
        data={
            "version": 1,
            "compaction_id": entry.id,
            "source_head_id": plan.head_id,
            "source_digest": plan.source_digest,
            "source_entry_ids": list(plan.source_entry_ids),
        },
    )
    if attempt_id is not None:
        receipt.data["version"] = 2
        receipt.data["attempt_id"] = attempt_id
        validate_compaction(entries, entry, receipt)
    return entry, receipt


def validate_compaction(
    prefix: Sequence[SessionEntry],
    entry: CompactionEntry,
    receipt: SessionEntry,
) -> None:
    if (
        "replaces_entry_ids" in entry.model_fields_set
        or entry.first_kept_entry_id is None
        or not entry.summary.startswith(SUMMARY_NOTICE)
        or not entry.summary[len(SUMMARY_NOTICE) :].strip()
        or len(entry.summary) > len(SUMMARY_NOTICE) + MAX_SUMMARY_CHARS
        or type(entry.tokens_before) is not int
        or entry.tokens_before < 0
        or any(
            value is not None for value in (entry.provider, entry.model, entry.response_provider)
        )
    ):
        raise ValueError("Unsupported personal compaction record")
    plan = plan_compaction(prefix, entry.first_kept_entry_id)
    if isinstance(receipt, CustomEntry) and receipt.data.get("version") == 2:
        from tau_personal.persistence.summary import summary_attempts

        attempt_id = receipt.data.get("attempt_id")
        attempts = summary_attempts(prefix, validate_sources=True)
        attempt = attempts.get(attempt_id) if isinstance(attempt_id, str) else None
        if (
            attempt is None
            or attempt.finish is None
            or attempt.finish.status != "response"
            or attempt.start.first_kept_entry_id != plan.first_kept_entry_id
            or attempt.start.source_entry_ids != list(plan.source_entry_ids)
            or entry.usage != attempt.finish.usage
            or hashlib.sha256(entry.summary[len(SUMMARY_NOTICE) :].encode()).hexdigest()
            != attempt.finish.output_digest
            or len(prefix) < 2
            or prefix[-2].id != attempt.entry.id
            or not isinstance(prefix[-1], CustomEntry)
            or prefix[-1].data.get("attempt_id") != attempt_id
        ):
            raise ValueError("Generated compaction does not match its recorded attempt")
        expected_version = 2
    else:
        if entry.usage is not None:
            raise ValueError("Manual checkpoint cannot claim summary model usage")
        expected_version = 1
    expected_data: dict[str, JSONValue] = {
        "version": expected_version,
        "compaction_id": entry.id,
        "source_head_id": plan.head_id,
        "source_digest": plan.source_digest,
        "source_entry_ids": list(plan.source_entry_ids),
    }
    if expected_version == 2:
        expected_data["attempt_id"] = attempt_id
    if (
        not isinstance(receipt, CustomEntry)
        or receipt.namespace != RECEIPT_NAMESPACE
        or receipt.parent_id != entry.id
        or entry.parent_id != plan.head_id
        or type(receipt.data.get("version")) is not int
        or receipt.data != expected_data
    ):
        raise ValueError("Incomplete or inconsistent compaction checkpoint")
