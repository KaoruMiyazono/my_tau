"""Opt-in local memory API, independent of channels and CodingSession runtime."""

from .config import MemoryConfig, MemoryScope
from .models import (
    BatchResult,
    Checkpoint,
    Episode,
    EpisodeInput,
    Fact,
    FactInput,
    MemoryCode,
    MemoryFailure,
    MemoryStats,
    Mutation,
    MutationResult,
    RecallHits,
    RecallPolicy,
    Rule,
    RuleProposal,
)
from .service import FactStore, MemoryService, SqliteEpisodeStore, SqliteFactStore

__all__ = [
    "BatchResult",
    "Checkpoint",
    "Episode",
    "EpisodeInput",
    "Fact",
    "FactInput",
    "FactStore",
    "MemoryCode",
    "MemoryConfig",
    "MemoryFailure",
    "MemoryScope",
    "MemoryService",
    "MemoryStats",
    "Mutation",
    "MutationResult",
    "RecallHits",
    "RecallPolicy",
    "Rule",
    "RuleProposal",
    "SqliteEpisodeStore",
    "SqliteFactStore",
]
