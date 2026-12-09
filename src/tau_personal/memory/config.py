"""Explicit shared root and channel-independent owner/workspace identity."""

import hashlib
import json
import os
from dataclasses import dataclass, field
from pathlib import Path

from .models import MemoryCode, MemoryFailure, text


def env_or(name: str, default: str) -> str:
    return os.getenv(name, "").strip() or default


@dataclass(frozen=True)
class MemoryScope:
    owner: str = field(repr=False)
    workspace: Path = field(repr=False)

    def __post_init__(self) -> None:
        owner = text(self.owner, 128)
        if owner != self.owner or any(ord(char) < 32 for char in owner):
            raise MemoryFailure(MemoryCode.INVALID)
        if not isinstance(self.workspace, Path):
            raise MemoryFailure(MemoryCode.INVALID)
        try:
            workspace = self.workspace.expanduser().resolve()
        except (OSError, RuntimeError, ValueError):
            raise MemoryFailure(MemoryCode.INVALID) from None
        object.__setattr__(self, "workspace", workspace)

    @property
    def binding(self) -> str:
        return json.dumps(
            [self.owner, str(self.workspace)], ensure_ascii=True, separators=(",", ":")
        )

    @property
    def key(self) -> str:
        return hashlib.sha256(self.binding.encode()).hexdigest()


@dataclass(frozen=True)
class MemoryConfig:
    root: Path = field(repr=False)
    scope: MemoryScope
    enabled: bool = False
    auto_recall: bool = False
    gate_enabled: bool = True
    consolidation_enabled: bool = False

    def __post_init__(self) -> None:
        if (
            type(self.enabled) is not bool
            or type(self.auto_recall) is not bool
            or type(self.gate_enabled) is not bool
            or type(self.consolidation_enabled) is not bool
            or self.consolidation_enabled
            and not self.enabled
            or self.auto_recall
            and not self.enabled
            or not isinstance(self.root, Path)
            or not isinstance(self.scope, MemoryScope)
        ):
            raise MemoryFailure(MemoryCode.INVALID)
        try:
            root = self.root.expanduser().absolute()
            if root.is_symlink():
                raise MemoryFailure(MemoryCode.UNSAFE_PATH)
            root = root.resolve()
        except (OSError, RuntimeError, ValueError):
            raise MemoryFailure(MemoryCode.INVALID) from None
        object.__setattr__(self, "root", root)

    @property
    def directory(self) -> Path:
        return self.root / self.scope.key

    @property
    def db_path(self) -> Path:
        return self.directory / "memory.db"

    @property
    def mirror_path(self) -> Path:
        return self.directory / "MEMORY.md"
