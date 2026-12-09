"""Channel-neutral records and content-free failures; no Agent/UI dependencies."""

from dataclasses import dataclass, field
from enum import StrEnum


class MemoryCode(StrEnum):
    DISABLED = "disabled"
    INVALID = "invalid"
    UNSAFE_PATH = "unsafe_path"
    SCOPE_MISMATCH = "scope_mismatch"
    SCHEMA = "unsupported_schema"
    FTS = "fts5_unavailable"
    STORAGE = "storage"
    BUSY = "busy"
    CONFLICT = "conflict"
    CLOSED = "closed"


class MemoryFailure(Exception):
    def __init__(self, code: MemoryCode) -> None:
        self.code = code
        super().__init__(f"memory:{code.value}")


def text(value: str, maximum: int = 16000) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > maximum or "\x00" in value:
        raise MemoryFailure(MemoryCode.INVALID)
    try:
        value.encode("utf-8")
    except UnicodeError:
        raise MemoryFailure(MemoryCode.INVALID) from None
    return value.strip()


def positive(value: int, maximum: int = 2**63 - 1) -> int:
    if type(value) is not int or not 1 <= value <= maximum:
        raise MemoryFailure(MemoryCode.INVALID)
    return value


def nonnegative(value: int) -> int:
    if type(value) is not int or not 0 <= value < 2**63 - 1:
        raise MemoryFailure(MemoryCode.INVALID)
    return value


@dataclass(frozen=True)
class Fact:
    id: int
    subject: str = field(repr=False)
    content: str = field(repr=False)
    source: str
    version: int
    created_at: str
    updated_at: str


@dataclass(frozen=True)
class Episode:
    id: int
    happened_at: str
    summary: str = field(repr=False)
    source: str
    created_at: str


@dataclass(frozen=True)
class FactInput:
    subject: str = field(repr=False)
    content: str = field(repr=False)


@dataclass(frozen=True)
class EpisodeInput:
    happened_at: str
    summary: str = field(repr=False)


@dataclass(frozen=True)
class Checkpoint:
    session_id: str = field(repr=False)
    boundary_entry_id: str | None = field(repr=False)
    last_entry_id: str | None = field(repr=False)
    version: int


@dataclass(frozen=True)
class BatchResult:
    batch_id: str
    facts_added: int
    episodes_added: int
    checkpoint_version: int
    revision: int
    replayed: bool = False


@dataclass(frozen=True)
class MemoryStats:
    facts: int
    episodes: int
    sessions: int
    batches: int
    processed_entries: int
    suppressions: int
    revision: int
    exported_revision: int
    mirror_pending: bool
    rules: int = 0
    pending_rules: int = 0
    mutations: int = 0
    gate_requests: int = 0
    gate_unfinished: int = 0
    gate_with_usage: int = 0
    gate_input_tokens: int = 0
    gate_output_tokens: int = 0
    recalls_prepared: int = 0
    consolidation_turns_pending: int = 0
    consolidation_jobs: int = 0
    consolidation_unresolved: int = 0
    consolidation_requests: int = 0
    consolidation_with_usage: int = 0
    consolidation_input_tokens: int = 0
    consolidation_output_tokens: int = 0


@dataclass(frozen=True)
class Mutation:
    action: str
    kind: str = "fact"
    id: int = 0
    version: int | None = None
    subject: str = field(default="", repr=False)
    content: str = field(default="", repr=False)
    category: str = ""
    recall_allowed: bool = False


@dataclass(frozen=True)
class MutationResult:
    action: str
    kind: str
    id: int
    version: int
    changed: bool
    replayed: bool = False


@dataclass(frozen=True)
class TurnRecord:
    key: str
    session_id: str = field(repr=False)
    entry_ids: tuple[str, ...] = field(repr=False)
    digest: str = field(repr=False)
    happened_at: str


@dataclass(frozen=True)
class ConsolidationPlan:
    session_id: str = field(repr=False)
    turns: tuple[TurnRecord, ...] = field(repr=False)
    revision: int
    checkpoint_version: int
    scope_key: str = field(repr=False)

    @property
    def entry_ids(self) -> tuple[str, ...]:
        return tuple(entry for turn in self.turns for entry in turn.entry_ids)


@dataclass(frozen=True)
class RecallHits:
    revision: int
    facts: tuple[Fact, ...] = field(repr=False)
    episodes: tuple[Episode, ...] = field(repr=False)


@dataclass(frozen=True)
class RecallPolicy:
    kind: str
    id: int
    version: int
    category: str
    allowed: bool


@dataclass(frozen=True)
class Rule:
    id: int
    rule: str = field(repr=False)
    created_at: str


@dataclass(frozen=True)
class RuleProposal:
    id: int
    rule: str = field(repr=False)
    status: str
    rule_id: int | None
