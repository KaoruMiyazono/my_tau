"""Explicit personal-application configuration; no credential discovery or writes."""

from __future__ import annotations

import tomllib
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

from tau_personal.channels.telegram.client import validate_token
from tau_personal.runtime.context import DEFAULT_MAX_OUTPUT_TOKENS, ContextBudget
from tau_personal.runtime.models import catalog_model_info


@dataclass(frozen=True, slots=True)
class RuntimeConfig:
    telegram_token: str = field(repr=False)
    api_key: str = field(repr=False)
    model: str
    user_id: int
    chat_id: int
    base_url: str = field(repr=False)
    context_window_tokens: int | None = None
    max_output_tokens: int = DEFAULT_MAX_OUTPUT_TOKENS
    catalog_provider: str | None = None
    discover_limits: bool = True


def load_environment(environment: Mapping[str, str]) -> RuntimeConfig:
    def required(name: str) -> str:
        value = environment.get(name, "")
        if not value.strip() or "\n" in value or "\r" in value:
            raise ValueError(f"Missing or invalid {name}")
        return value

    token = required("TAU_PERSONAL_TELEGRAM_TOKEN")
    validate_token(token)
    api_key = required("TAU_PERSONAL_API_KEY")
    model = required("TAU_PERSONAL_MODEL").strip()
    try:
        user_id = int(required("TAU_PERSONAL_TELEGRAM_USER_ID"))
        chat_id = int(required("TAU_PERSONAL_TELEGRAM_CHAT_ID"))
    except ValueError:
        raise ValueError(
            "Explicit positive TAU_PERSONAL_TELEGRAM_USER_ID and CHAT_ID are required"
        ) from None
    if user_id <= 0 or chat_id <= 0:
        raise ValueError("Explicit positive TAU_PERSONAL_TELEGRAM_USER_ID and CHAT_ID are required")
    base_url = environment.get("TAU_PERSONAL_BASE_URL", "https://api.openai.com/v1").rstrip("/")
    try:
        url = urlsplit(base_url)
        port = url.port
        valid = (
            not any(char.isspace() for char in base_url)
            and (port is None or 1 <= port <= 65535)
            and url.scheme in {"http", "https"}
            and url.hostname is not None
            and not url.username
            and not url.password
            and not url.query
            and not url.fragment
            and (url.scheme == "https" or url.hostname in {"localhost", "127.0.0.1", "::1"})
        )
    except ValueError:
        valid = False
    if not valid:
        raise ValueError(
            "TAU_PERSONAL_BASE_URL requires HTTPS or loopback HTTP, without URL credentials/query"
        )
    try:
        window_raw = environment.get("TAU_PERSONAL_CONTEXT_WINDOW_TOKENS")
        window = None if window_raw is None else int(window_raw)
        output = int(
            environment.get("TAU_PERSONAL_MAX_OUTPUT_TOKENS", str(DEFAULT_MAX_OUTPUT_TOKENS))
        )
    except ValueError:
        raise ValueError("Context window and output budget require positive integers") from None
    ContextBudget(window, output)
    catalog_provider = environment.get("TAU_PERSONAL_CATALOG_PROVIDER")
    discover_raw = environment.get("TAU_PERSONAL_DISCOVER_MODEL_LIMITS", "true")
    if discover_raw not in {"true", "false"}:
        raise ValueError("TAU_PERSONAL_DISCOVER_MODEL_LIMITS must be true or false")
    catalog_model_info(
        model,
        base_url=base_url,
        configured_window=window,
        catalog_provider=catalog_provider,
        output_reserve=output,
    )
    return RuntimeConfig(
        token,
        api_key,
        model,
        user_id,
        chat_id,
        base_url,
        window,
        output,
        catalog_provider,
        discover_raw == "true",
    )


def load_config_file(path: Path) -> tuple[RuntimeConfig, Path, Path]:
    """Read one explicit TOML file, without environment merging or code execution."""
    try:
        path = path.expanduser().resolve()
        if path.suffix.lower() != ".toml":
            raise ValueError("Configuration file must use .toml")
        with path.open("rb") as stream:
            data = tomllib.load(stream)
    except (OSError, RuntimeError, UnicodeError, tomllib.TOMLDecodeError):
        # TOML diagnostics may quote credential-bearing lines. Never echo them.
        raise ValueError(
            "Cannot read TOML configuration; check file, permissions and syntax"
        ) from None

    schema = {
        "telegram": {"token", "user_id", "chat_id"},
        "model": {
            "api_key",
            "name",
            "base_url",
            "context_window_tokens",
            "max_output_tokens",
            "catalog_provider",
            "discover_limits",
        },
        "runtime": {"cwd", "data_dir"},
    }
    if set(data) - schema.keys():
        raise ValueError("Unknown configuration section; expected telegram, model and runtime")
    for section, allowed in schema.items():
        table = data.get(section, {})
        if not isinstance(table, dict) or set(table) - allowed:
            raise ValueError(f"Invalid or unknown fields in {section}")

    def text(section: str, name: str, default: str | None = None) -> str:
        value = data.get(section, {}).get(name, default)
        if not isinstance(value, str) or not value.strip() or "\n" in value or "\r" in value:
            raise ValueError(f"{section}.{name} must be a nonempty single-line string")
        return value

    def identity(name: str) -> int:
        value = data.get("telegram", {}).get(name)
        if type(value) is not int or value <= 0:
            raise ValueError(f"telegram.{name} must be a positive integer, without quotes")
        return value

    # Reuse the existing credential/URL rules, but never read os.environ here.
    environment = {
        "TAU_PERSONAL_TELEGRAM_TOKEN": text("telegram", "token"),
        "TAU_PERSONAL_TELEGRAM_USER_ID": str(identity("user_id")),
        "TAU_PERSONAL_TELEGRAM_CHAT_ID": str(identity("chat_id")),
        "TAU_PERSONAL_API_KEY": text("model", "api_key"),
        "TAU_PERSONAL_MODEL": text("model", "name"),
        "TAU_PERSONAL_BASE_URL": text("model", "base_url", "https://api.openai.com/v1"),
    }
    for name, variable in (
        ("context_window_tokens", "TAU_PERSONAL_CONTEXT_WINDOW_TOKENS"),
        ("max_output_tokens", "TAU_PERSONAL_MAX_OUTPUT_TOKENS"),
    ):
        if name in data.get("model", {}):
            value = data["model"][name]
            if type(value) is not int or value <= 0:
                raise ValueError(f"model.{name} must be a positive integer, without quotes")
            environment[variable] = str(value)
    if "catalog_provider" in data.get("model", {}):
        environment["TAU_PERSONAL_CATALOG_PROVIDER"] = text("model", "catalog_provider")
    if "discover_limits" in data.get("model", {}):
        enabled = data["model"]["discover_limits"]
        if type(enabled) is not bool:
            raise ValueError("model.discover_limits must be a TOML boolean")
        environment["TAU_PERSONAL_DISCOVER_MODEL_LIMITS"] = "true" if enabled else "false"
    config = load_environment(environment)

    def location(name: str, default: str) -> Path:
        raw = text("runtime", name, default)
        try:
            value = Path(raw).expanduser()
            return (value if value.is_absolute() else path.parent / value).resolve()
        except (OSError, RuntimeError, ValueError):
            raise ValueError(f"Cannot resolve runtime.{name}; check path") from None

    return config, location("cwd", "."), location("data_dir", "~/.tau-personal")
