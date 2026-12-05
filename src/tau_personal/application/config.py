"""Explicit TOML only: no ambient credential/settings merge or live discovery."""

from __future__ import annotations

import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

from tau_personal.runtime.host import HostSettings


class ConfigError(ValueError):
    pass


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
        data = tomllib.loads(path.read_text())
        expected = {
            "telegram": {"token", "user_id", "chat_id"},
            "model": {"api_key", "name", "base_url", "context_window_tokens", "max_output_tokens"},
            "runtime": {"cwd", "data_dir"},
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
            section = data.get(name, {})
            if not isinstance(section, dict) or set(section) - keys:
                raise ConfigError()
        tg, model, runtime, resources = (data.get(k, {}) for k in expected)

        def text(section: dict[str, object], key: str) -> str:
            value = section.get(key)
            if not isinstance(value, str) or not value.strip() or value != value.strip():
                raise ConfigError()
            return value

        def integer(
            section: dict[str, object],
            key: str,
            default: int | None = None,
            *,
            maximum: int = 1000000000,
        ) -> int:
            value = section.get(key, default)
            if type(value) is not int or not 0 < value <= maximum:
                raise ConfigError()
            return value

        def flag(key: str) -> bool:
            value = resources.get(key, False)
            if type(value) is not bool:
                raise ConfigError()
            return value

        def location(value: str) -> Path:
            resolved = Path(value).expanduser()
            return (
                resolved if resolved.is_absolute() else path.resolve().parent / resolved
            ).resolve()

        url = text(model, "base_url")
        parsed = urlsplit(url)
        if (
            not parsed.hostname
            or parsed.username
            or parsed.password
            or parsed.query
            or parsed.fragment
            or any(c.isspace() or ord(c) < 32 for c in url)
            or not (
                parsed.scheme == "https"
                or parsed.scheme == "http"
                and parsed.hostname in {"localhost", "127.0.0.1", "::1"}
            )
        ):
            raise ConfigError()
        _ = parsed.port
        extensions = resources.get("extension_paths", [])
        if not isinstance(extensions, list) or any(
            not isinstance(v, str) or not v.strip() for v in extensions
        ):
            raise ConfigError()
        settings = HostSettings(
            cwd=location(text(runtime, "cwd")),
            data_dir=location(text(runtime, "data_dir")),
            model=text(model, "name"),
            context_window_tokens=integer(model, "context_window_tokens"),
            max_output_tokens=integer(model, "max_output_tokens", 16384),
            trust_project=flag("trust_project"),
            skills_enabled=flag("skills_enabled"),
            extensions_enabled=flag("extensions_enabled"),
            extension_paths=tuple(location(v) for v in extensions),
            project_extensions_enabled=flag("project_extensions_enabled"),
            auto_compact_enabled=flag("auto_compact_enabled"),
        )
        if settings.data_dir == settings.cwd or settings.data_dir.is_relative_to(settings.cwd):
            raise ConfigError()
        token = text(tg, "token")
        if not re.fullmatch(r"[0-9]+:[A-Za-z0-9_-]{10,}", token):
            raise ConfigError()
        return Config(
            token,
            text(model, "api_key"),
            integer(tg, "user_id", maximum=2**52 - 1),
            integer(tg, "chat_id", maximum=2**52 - 1),
            url,
            settings,
        )
    except (OSError, ValueError, KeyError, TypeError, RuntimeError):
        raise ConfigError("配置无效/不可读；请对照新方案示例，详细内容未输出。") from None
