"""Read explicit personal Markdown into the public custom_system_prompt string."""

from __future__ import annotations

from pathlib import Path

from tau_personal.runtime.diagnostics import Diagnostic, Reason, SafeFailure, Stage

MAX_PROMPT_BYTES = 65536


def _failure(reason: Reason) -> SafeFailure:
    return SafeFailure(Diagnostic(Stage.CONFIG, reason, field="runtime.system_prompt_file"))


def load_health_prompt(path: Path | None, *, watch_root: Path | None = None) -> str | None:
    if path is None:
        return None
    try:
        resolved = path.expanduser().resolve()
        if resolved.suffix.lower() != ".md" or (
            watch_root is not None and resolved.is_relative_to(watch_root.resolve())
        ):
            raise _failure(Reason.INVALID)
        if not resolved.is_file():
            raise _failure(Reason.READ)
        with resolved.open("rb") as stream:
            payload = stream.read(MAX_PROMPT_BYTES + 1)
    except SafeFailure:
        raise
    except PermissionError:
        raise _failure(Reason.PERMISSION) from None
    except (OSError, RuntimeError, ValueError):
        raise _failure(Reason.READ) from None
    if len(payload) > MAX_PROMPT_BYTES:
        raise _failure(Reason.INVALID)
    try:
        text = payload.decode("utf-8-sig")
    except UnicodeError:
        raise _failure(Reason.INVALID) from None
    if not text.strip():
        raise _failure(Reason.EMPTY)
    if "\x00" in text:
        raise _failure(Reason.INVALID)
    return text
