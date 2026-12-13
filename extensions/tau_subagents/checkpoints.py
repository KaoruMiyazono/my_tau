"""Bounded local checkpoints, scoped to the originating Tau parent session and cwd."""

import os
import re
import tempfile
from contextlib import suppress
from hashlib import sha256
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

MAX_HISTORY_BYTES = 256 * 1024
MAX_CHECKPOINT_BYTES = 2 * 1024 * 1024
RUN_ID = re.compile(r"[a-f0-9]{32}")


class Checkpoint(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    version: Literal[1] = 1
    id: str = Field(pattern=r"^[a-f0-9]{32}$")
    agent: str = Field(pattern=r"^[a-z][a-z0-9_-]{0,63}$")
    task: str = Field(min_length=1, max_length=36_000)
    status: Literal["interrupted", "completed", "error", "timeout", "cancelled"]
    trusted: bool = False
    output: str = Field(default="", max_length=8_000)
    history: str = Field(default="", max_length=MAX_HISTORY_BYTES)
    resumed_from: str | None = Field(default=None, pattern=r"^[a-f0-9]{32}$")


class CheckpointStore:
    def __init__(self, home: Path, session_id: str, cwd: Path) -> None:
        identity = sha256(f"{session_id}\0{cwd.resolve()}".encode()).hexdigest()
        self.directory = home / "subagent-runs" / identity

    def load(self, limit: int) -> list[Checkpoint]:
        if limit <= 0:
            return []
        files = []
        for path in self.directory.glob("*.json"):
            if not RUN_ID.fullmatch(path.stem) or path.is_symlink() or not path.is_file():
                continue
            with suppress(OSError):
                files.append((path.stat().st_mtime_ns, path))
        records: list[Checkpoint] = []
        for _, path in sorted(files, reverse=True)[:limit]:
            try:
                with path.open("rb") as file:
                    raw = file.read(MAX_CHECKPOINT_BYTES + 1)
                if len(raw) > MAX_CHECKPOINT_BYTES:
                    continue
                record = Checkpoint.model_validate_json(raw)
                if record.id == path.stem and len(record.history.encode()) <= MAX_HISTORY_BYTES:
                    records.append(record)
            except (OSError, ValueError):
                continue
        return list(reversed(records))

    def save(self, record: Checkpoint) -> None:
        data = record.model_dump_json().encode()
        if len(data) > MAX_CHECKPOINT_BYTES:
            raise ValueError("Subagent checkpoint exceeds its size limit")
        self.directory.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.directory.mkdir(mode=0o700, exist_ok=True)
        fd, name = tempfile.mkstemp(prefix=".checkpoint-", dir=self.directory)
        try:
            with os.fdopen(fd, "wb") as file:
                file.write(data)
                file.flush()
                os.fsync(file.fileno())
            os.replace(name, self.directory / f"{record.id}.json")
        finally:
            with suppress(FileNotFoundError):
                os.unlink(name)

    def remove(self, run_id: str) -> None:
        if RUN_ID.fullmatch(run_id):
            (self.directory / f"{run_id}.json").unlink(missing_ok=True)
