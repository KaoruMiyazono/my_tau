"""Explicit TOML with field-level safe errors; no ambient credential merge."""

from __future__ import annotations

import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import cast
from urllib.parse import urlsplit

from tau_personal.memory import MemoryConfig, MemoryScope
from tau_personal.memory.models import MemoryFailure
from tau_personal.runtime.diagnostics import Diagnostic, Reason, Stage
from tau_personal.runtime.host import (
    HostSettings,
    PersonalResourceError,
    Profile,
    personal_extension_paths,
)
from tau_personal.runtime.timezones import parse_zone


class ConfigError(ValueError):
    def __init__(self, field: str | None = None, reason: Reason = Reason.CONFIG) -> None:
        self.diagnostic = Diagnostic(Stage.CONFIG, reason, field=field)
        super().__init__(self.diagnostic.status_text())


@dataclass(frozen=True, slots=True)
class Config:
    token: str = field(repr=False)
    api_key: str = field(repr=False)
    user_id: int
    chat_id: int
    base_url: str = field(repr=False)
    host: HostSettings


def load_config(path: Path) -> Config:
    try:
        raw = path.read_text()
    except OSError:
        raise ConfigError(reason=Reason.READ) from None
    except UnicodeError:
        raise ConfigError(reason=Reason.TOML) from None
    try:
        data = tomllib.loads(raw)
    except ValueError:
        raise ConfigError(reason=Reason.TOML) from None
    expected = {
        "telegram": {"token", "user_id", "chat_id"},
        "model": {"api_key", "name", "base_url", "context_window_tokens", "max_output_tokens"},
        "runtime": {
            "cwd",
            "data_dir",
            "profile",
            "alwayson_enabled",
            "alwayson_timezone",
            "approvals_enabled",
            "turn_timeout_seconds",
        },
        "memory": {
            "enabled",
            "root",
            "owner",
            "auto_recall",
            "gate_enabled",
            "consolidation_enabled",
        },
        "resources": {
            "trust_project",
            "skills_enabled",
            "extensions_enabled",
            "extension_paths",
            "project_extensions_enabled",
            "auto_compact_enabled",
        },
    }
    if set(data) - set(expected):
        raise ConfigError()
    for name, keys in expected.items():
        table = data.get(name, {})
        if not isinstance(table, dict) or set(table) - keys:
            raise ConfigError(name)

    runtime = data.get("runtime", {})
    if "profile" not in runtime:
        raise ConfigError("runtime.profile", Reason.EMPTY)
    profile = runtime["profile"]
    if type(profile) is not str or profile not in ("personal", "coding"):
        raise ConfigError("runtime.profile", Reason.INVALID)
    approvals = runtime.get("approvals_enabled", False)
    if type(approvals) is not bool:
        raise ConfigError("runtime.approvals_enabled", Reason.INVALID)
    if approvals:
        raise ConfigError("runtime.approvals_enabled", Reason.APPROVAL_NOT_READY)

    def text(table: str, key: str) -> str:
        value = data.get(table, {}).get(key)
        if value is None or isinstance(value, str) and not value.strip():
            raise ConfigError(f"{table}.{key}", Reason.EMPTY)
        if not isinstance(value, str) or value != value.strip():
            raise ConfigError(f"{table}.{key}", Reason.INVALID)
        return value

    def integer(
        table: str, key: str, default: int | None = None, *, maximum: int = 1000000000
    ) -> int:
        value = data.get(table, {}).get(key, default)
        if type(value) is not int or not 0 < value <= maximum:
            raise ConfigError(f"{table}.{key}", Reason.INVALID)
        return value

    def flag(key: str) -> bool:
        value = data.get("resources", {}).get(key, False)
        if type(value) is not bool:
            raise ConfigError(f"resources.{key}", Reason.INVALID)
        return value

    def location(value: str, field: str) -> Path:
        try:
            p = Path(value).expanduser()
            return (p if p.is_absolute() else path.resolve().parent / p).resolve()
        except (OSError, RuntimeError, ValueError):
            raise ConfigError(field, Reason.INVALID) from None

    url = text("model", "base_url")
    try:
        parsed = urlsplit(url)
        _ = parsed.port
        valid = (
            bool(parsed.hostname)
            and not (parsed.username or parsed.password or parsed.query or parsed.fragment)
            and not any(c.isspace() or ord(c) < 32 for c in url)
            and (
                parsed.scheme == "https"
                or parsed.scheme == "http"
                and parsed.hostname in {"localhost", "127.0.0.1", "::1"}
            )
        )
    except ValueError:
        valid = False
    if not valid:
        raise ConfigError("model.base_url", Reason.INVALID)
    window = integer("model", "context_window_tokens")
    output = integer("model", "max_output_tokens", 16384)
    if output >= window:
        raise ConfigError("model.max_output_tokens", Reason.BUDGET)
    cwd = location(text("runtime", "cwd"), "runtime.cwd")
    home = location(text("runtime", "data_dir"), "runtime.data_dir")
    if not cwd.is_dir():
        raise ConfigError("runtime.cwd", Reason.INVALID)
    if home == cwd or home.is_relative_to(cwd):
        raise ConfigError("runtime.data_dir", Reason.INVALID)
    alwayson = runtime.get("alwayson_enabled", False)
    if type(alwayson) is not bool:
        raise ConfigError("runtime.alwayson_enabled", Reason.INVALID)
    timezone = text("runtime", "alwayson_timezone") if "alwayson_timezone" in runtime else None
    if timezone is not None:
        try:
            parse_zone(timezone)
        except ValueError:
            raise ConfigError("runtime.alwayson_timezone", Reason.INVALID) from None
    resources = data.get("resources", {})
    extension_paths = resources.get("extension_paths", [])
    if not isinstance(extension_paths, list) or any(
        not isinstance(v, str) or not v.strip() for v in extension_paths
    ):
        raise ConfigError("resources.extension_paths", Reason.INVALID)
    trust, skills, extensions, project, auto = (
        flag(k)
        for k in (
            "trust_project",
            "skills_enabled",
            "extensions_enabled",
            "project_extensions_enabled",
            "auto_compact_enabled",
        )
    )
    if extension_paths and not extensions:
        raise ConfigError("resources.extension_paths", Reason.RESOURCE)
    if project and not (extensions and trust):
        raise ConfigError("resources.project_extensions_enabled", Reason.RESOURCE)
    resolved_paths = tuple(location(v, "resources.extension_paths") for v in extension_paths)
    if profile == "personal":
        try:
            resolved_paths = personal_extension_paths(
                trust_project=trust,
                project_extensions_enabled=project,
                skills_enabled=skills,
                extensions_enabled=extensions,
                extension_paths=resolved_paths,
            )
        except PersonalResourceError as error:
            raise ConfigError(error.field, Reason.RESOURCE) from None
    memory_table = data.get("memory", {})
    memory_enabled = memory_table.get("enabled", False)
    if type(memory_enabled) is not bool:
        raise ConfigError("memory.enabled", Reason.INVALID)
    memory_root = (
        location(text("memory", "root"), "memory.root") if "root" in memory_table else None
    )
    memory_owner = text("memory", "owner") if "owner" in memory_table else None
    auto_recall = memory_table.get("auto_recall", False)
    gate_enabled = memory_table.get("gate_enabled", True)
    if type(auto_recall) is not bool or auto_recall and not memory_enabled:
        raise ConfigError("memory.auto_recall", Reason.INVALID)
    if type(gate_enabled) is not bool:
        raise ConfigError("memory.gate_enabled", Reason.INVALID)
    consolidation_enabled = memory_table.get("consolidation_enabled", False)
    if type(consolidation_enabled) is not bool or consolidation_enabled and not memory_enabled:
        raise ConfigError("memory.consolidation_enabled", Reason.INVALID)
    memory = None
    if memory_enabled:
        if memory_root is None or memory_owner is None:
            raise ConfigError("memory", Reason.EMPTY)
        if memory_root.is_relative_to(cwd) or cwd.is_relative_to(memory_root):
            raise ConfigError("memory.root", Reason.INVALID)
        try:
            memory = MemoryConfig(
                memory_root,
                MemoryScope(memory_owner, cwd),
                enabled=True,
                auto_recall=auto_recall,
                gate_enabled=gate_enabled,
                consolidation_enabled=consolidation_enabled,
            )
        except MemoryFailure:
            raise ConfigError("memory", Reason.INVALID) from None
    settings = HostSettings(
        cwd=cwd,
        data_dir=home,
        model=text("model", "name"),
        context_window_tokens=window,
        max_output_tokens=output,
        trust_project=trust,
        skills_enabled=skills,
        extensions_enabled=extensions,
        extension_paths=resolved_paths,
        project_extensions_enabled=project,
        auto_compact_enabled=auto,
        alwayson_enabled=alwayson,
        alwayson_timezone=timezone,
        memory=memory,
        profile=cast(Profile, profile),
        turn_timeout_seconds=integer("runtime", "turn_timeout_seconds", 180, maximum=3600),
    )
    token = text("telegram", "token")
    if not re.fullmatch(r"[0-9]+:[A-Za-z0-9_-]{10,}", token):
        raise ConfigError("telegram.token", Reason.INVALID)
    return Config(
        token,
        text("model", "api_key"),
        integer("telegram", "user_id", maximum=2**52 - 1),
        integer("telegram", "chat_id", maximum=2**52 - 1),
        url,
        settings,
    )
