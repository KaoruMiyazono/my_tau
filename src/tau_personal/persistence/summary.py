"""Content-free summary attempt records, independent of model projection."""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from tau_agent.messages import AssistantMessage, AssistantMessageDiagnostic, Usage, UserMessage
from tau_agent.session import CustomEntry, SessionEntry
from tau_coding.context_window import estimate_message_tokens, estimate_text_tokens
from tau_personal.persistence.evidence import digest_text
from tau_personal.persistence.material import serialize_material, summary_system
from tau_personal.persistence.projection import plan_compaction

SUMMARY_NAMESPACE = "tau.personal.summary"


class _SummaryStartFields(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    phase: Literal["started"] = "started"
    first_kept_entry_id: str
    source_head_id: str
    source_digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    source_entry_ids: list[str] = Field(min_length=1)
    payload_digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    omitted_thinking_ids: list[str]
    model: str = Field(min_length=1, max_length=512)
    input_tokens_estimate: int = Field(ge=0)
    input_chars: int = Field(ge=0)
    output_reserve: int = Field(gt=0)


class SummaryStart(_SummaryStartFields):
    version: Literal[1] = 1


class SummaryStartV2(_SummaryStartFields):
    version: Literal[2] = 2
    policy_version: Literal[2] = 2
    serialization_version: Literal[2] = 2
    evidence_version: Literal[1] = 1
    renderer_version: Literal[1] = 1
    evidence_digest: str = Field(pattern=r"^[0-9a-f]{64}$")

    @field_validator(
        "version",
        "policy_version",
        "serialization_version",
        "evidence_version",
        "renderer_version",
        mode="before",
    )
    @classmethod
    def strict_version(cls, value: object) -> object:
        if type(value) is not int:
            raise ValueError("Versions must be integers")
        return value


type SummaryStartRecord = SummaryStart | SummaryStartV2


class ReportedUsage(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    input_tokens: int | None = Field(default=None, ge=0)
    output_tokens: int | None = Field(default=None, ge=0)
    cache_read: int | None = Field(default=None, ge=0)
    cache_write: int | None = Field(default=None, ge=0)


class SummaryFinish(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    version: Literal[1] = 1
    phase: Literal["finished"] = "finished"
    attempt_id: str
    status: Literal["response", "model_error", "cancelled", "timeout", "failed", "interrupted"]
    output_digest: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    usage: Usage | None = None
    reported: ReportedUsage = Field(default_factory=ReportedUsage)

    def accounting_message(self) -> AssistantMessage:
        """Derived accounting view only; never appended as a conversation message."""
        return AssistantMessage(
            usage=self.usage
            or Usage(
                input=max(
                    0,
                    (self.reported.input_tokens or 0)
                    - (self.reported.cache_read or 0)
                    - (self.reported.cache_write or 0),
                ),
                output=self.reported.output_tokens or 0,
                cache_read=self.reported.cache_read or 0,
                cache_write=self.reported.cache_write or 0,
            ),
            diagnostics=[
                AssistantMessageDiagnostic(
                    type="usage_reporting",
                    details={
                        "version": 1,
                        "input_tokens": self.reported.input_tokens,
                        "output_reported": self.reported.output_tokens is not None,
                        "cache_read_reported": self.reported.cache_read is not None,
                        "cache_write_reported": self.reported.cache_write is not None,
                    },
                )
            ],
        )


def usable_usage(usage: Usage | None) -> Usage | None:
    if usage is None:
        return None

    def valid(value: object) -> bool:
        if value is None:
            return True
        if isinstance(value, dict):
            return all(valid(v) for v in value.values())
        return (
            isinstance(value, int | float)
            and not isinstance(value, bool)
            and math.isfinite(value)
            and value >= 0
        )

    return usage.model_copy(deep=True) if valid(usage.model_dump()) else None


@dataclass(frozen=True)
class SummaryAttempt:
    entry: CustomEntry
    start: SummaryStartRecord
    finish: SummaryFinish | None


def summary_attempts(
    entries: Sequence[SessionEntry], *, validate_sources: bool = False
) -> dict[str, SummaryAttempt]:
    attempts: dict[str, SummaryAttempt] = {}
    for index, entry in enumerate(entries):
        if not isinstance(entry, CustomEntry) or entry.namespace != SUMMARY_NAMESPACE:
            continue
        if type(entry.data.get("version")) is not int:
            raise ValueError("Invalid summary record version")
        if entry.data.get("phase") == "started":
            start = (
                SummaryStartV2.model_validate(entry.data)
                if entry.data.get("version") == 2
                else SummaryStart.model_validate(entry.data)
            )
            if (
                entry.id in attempts
                or start.source_head_id != entry.parent_id
                or len(set(start.omitted_thinking_ids)) != len(start.omitted_thinking_ids)
                or not set(start.omitted_thinking_ids) <= set(start.source_entry_ids)
            ):
                raise ValueError("Invalid summary source record")
            if validate_sources:
                plan = plan_compaction(
                    entries[:index],
                    start.first_kept_entry_id,
                    policy_version=2 if isinstance(start, SummaryStartV2) else 1,
                )
                if (
                    plan.head_id != start.source_head_id
                    or plan.source_digest != start.source_digest
                    or list(plan.source_entry_ids) != start.source_entry_ids
                ):
                    raise ValueError("Summary source checkpoint mismatch")
                if isinstance(start, SummaryStartV2):
                    material, omitted = serialize_material(plan)
                    system = summary_system(plan)
                    estimate = estimate_text_tokens(system) + estimate_message_tokens(
                        UserMessage(content=material)
                    )
                    if (
                        start.evidence_digest != digest_text(plan.evidence_json)
                        or start.payload_digest != digest_text(system + "\n" + material)
                        or start.omitted_thinking_ids != list(omitted)
                        or start.input_chars != len(material)
                        or start.input_tokens_estimate != estimate
                    ):
                        raise ValueError("Summary material or evidence mismatch")
            attempts[entry.id] = SummaryAttempt(entry, start, None)
        else:
            finish = SummaryFinish.model_validate(entry.data)
            attempt = attempts.get(finish.attempt_id)
            if attempt is None or attempt.finish is not None:
                raise ValueError("Summary completion has no unique start")
            if finish.usage is not None and usable_usage(finish.usage) is None:
                raise ValueError("Invalid summary usage")
            if finish.status == "response" and finish.output_digest is None:
                raise ValueError("Completed summary has no output digest")
            attempts[finish.attempt_id] = SummaryAttempt(attempt.entry, attempt.start, finish)
    return attempts
