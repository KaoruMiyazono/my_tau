"""Explicit installation of bundled Markdown into Tau's native skill directory."""

from __future__ import annotations

import os
import tempfile
from pathlib import Path

from tau_personal.runtime.diagnostics import Diagnostic, Reason, SafeFailure, Stage
from tau_personal.runtime.host import HostSettings

SKILL_NAME = "development-workflow"


def install_development_skill(settings: HostSettings) -> bool:
    source = Path(__file__).parents[1] / "resources" / "skills" / SKILL_NAME / "SKILL.md"
    content = source.read_bytes()
    directory = settings.data_dir
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    for part in ("tau", "skills", SKILL_NAME):
        directory = directory / part
        if directory.is_symlink():
            raise SafeFailure(Diagnostic(Stage.CONFIG, Reason.RESOURCE_PATH))
        directory.mkdir(exist_ok=True, mode=0o700)
    target = directory / "SKILL.md"
    if target.is_symlink():
        raise SafeFailure(Diagnostic(Stage.CONFIG, Reason.RESOURCE_PATH))
    if target.exists():
        if target.is_file() and target.read_bytes() == content:
            return False
        raise SafeFailure(Diagnostic(Stage.CONFIG, Reason.RESOURCE_EXISTS))
    descriptor, temp = tempfile.mkstemp(prefix=".development-workflow-", dir=directory)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        try:
            # Atomic publication without overwriting a concurrent existing destination.
            os.link(temp, target)
        except FileExistsError:
            raise SafeFailure(Diagnostic(Stage.CONFIG, Reason.RESOURCE_EXISTS)) from None
    finally:
        Path(temp).unlink(missing_ok=True)
    return True
