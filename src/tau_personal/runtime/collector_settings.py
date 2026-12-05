"""Explicit trusted external collector contract; never reads collector configuration."""

from __future__ import annotations

import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal


@dataclass(frozen=True, slots=True)
class CollectorSettings:
    entrypoint: Path = field(repr=False)
    config_file: Path = field(repr=False)
    data_root: Path = field(repr=False)

    def argv(self, operation: Literal["check", "run"]) -> tuple[str, ...]:
        if operation not in {"check", "run"}:
            raise ValueError("Unsupported collector operation")
        return (
            sys.executable,
            "-B",  # Do not create __pycache__ in the external collector project.
            str(self.entrypoint.resolve()),
            operation,
            "--config",
            str(self.config_file.resolve()),
        )
