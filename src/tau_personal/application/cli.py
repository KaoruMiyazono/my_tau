"""Explicit privileged entry point and application resource ownership."""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import sys
from collections.abc import Iterator, Sequence
from contextlib import AsyncExitStack, contextmanager
from dataclasses import replace
from importlib.metadata import version
from pathlib import Path

from tau_ai.env import OpenAICompatibleConfig
from tau_ai.openai_model_limits import (
    OpenAICompatibleModelLimitsProvider as OpenAICompatibleProvider,
)
from tau_personal.application.config import RuntimeConfig, load_config_file, load_environment
from tau_personal.channels.telegram.app import (
    TelegramApplication,
    TelegramSettings,
    TelegramStartupError,
)
from tau_personal.channels.telegram.client import TelegramClient, TelegramError
from tau_personal.persistence.session import SessionPersistenceError
from tau_personal.runtime.diagnostics import DiagnosticError
from tau_personal.runtime.models import ModelBudgetError, catalog_model_info, public_model_rows


class RuntimeBusyError(RuntimeError):
    """Another local application owns the data root."""


@contextmanager
def runtime_lock(root: Path) -> Iterator[None]:
    """Nonblocking local process lock, held until all app resources are closed."""
    try:
        import fcntl
    except ImportError:
        raise RuntimeError("The experimental Telegram CLI currently requires macOS/Linux") from None
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    descriptor = os.open(root / "telegram.lock", os.O_CREAT | os.O_RDWR, 0o600)
    with os.fdopen(descriptor, "a+b") as file:
        try:
            fcntl.flock(file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeBusyError(
                "A personal-agent process is already running in this data directory"
            ) from None
        try:
            yield
        finally:
            fcntl.flock(file.fileno(), fcntl.LOCK_UN)


async def run_bot(config: RuntimeConfig, settings: TelegramSettings) -> None:
    # HTTPX's INFO request logs contain the token-bearing Bot API URL.
    for name in ("httpx", "httpcore"):
        logging.getLogger(name).setLevel(logging.WARNING)
    with runtime_lock(settings.data_dir):
        async with AsyncExitStack() as resources:
            client = TelegramClient(config.telegram_token)
            resources.push_async_callback(client.aclose)
            provider = OpenAICompatibleProvider(
                OpenAICompatibleConfig(
                    api_key=config.api_key,
                    base_url=config.base_url,
                    max_retries=0,
                    max_tokens=config.max_output_tokens,
                    supports_images=False,
                )
            )
            resources.push_async_callback(provider.aclose)
            settings = replace(
                settings,
                model_base_url=config.base_url,
                catalog_provider=config.catalog_provider,
                discover_limits=config.discover_limits,
            )
            app = TelegramApplication(settings, client=client, provider=provider)
            resources.push_async_callback(app.aclose)
            await app.start()
            print(
                "Telegram ready. Send a new private message; "
                "generation/session loading run on demand.",
                file=sys.stderr,
            )
            await app.run()


def _safe_failure(error: BaseException) -> str:
    for _ in range(8):
        if isinstance(error, ModelBudgetError):
            return (
                "Reply reserve conflicts with resolved model capability; "
                "lower model.max_output_tokens and check model settings."
            )
        if isinstance(error, DiagnosticError):
            return error.diagnostic.status_text()
        if isinstance(error, TelegramError):
            code = error.code if type(error.code) is int else None
            return (
                f"Telegram API failure (code {code}); "
                "check token, network/proxy or polling conflicts."
            )
        if isinstance(error, TelegramStartupError):
            return "Existing webhook is active; remove it explicitly before using polling."
        if isinstance(error, RuntimeBusyError):
            return "Another personal-agent process already owns this data directory."
        if isinstance(error, SessionPersistenceError):
            return "Private state could not be read or saved; preserve files for inspection."
        if error.__cause__ is None:
            break
        error = error.__cause__
    return "Telegram agent stopped with an error. Check configuration, network and private state."


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Personal Telegram agent with host read/write/edit/bash permissions"
    )
    parser.add_argument("--version", action="version", version=f"tau-personal {version('tau-ai')}")
    parser.add_argument(
        "--config", type=Path, help="Explicit private TOML file; no environment merging"
    )
    parser.add_argument(
        "--cwd", type=Path, help="Workspace override; required without --config (not a sandbox)"
    )
    parser.add_argument("--data-dir", type=Path, help="Override config/default state directory")
    parser.add_argument(
        "--allow-host-tools",
        action="store_true",
        help="Acknowledge remote host filesystem and shell access",
    )
    parser.add_argument(
        "--check-config",
        action="store_true",
        help="Validate configuration without network or file writes",
    )
    parser.add_argument(
        "--list-models",
        action="store_true",
        help="List bundled model information offline; no credentials or state writes",
    )
    parser.add_argument("--provider", help="Filter --list-models by exact catalog provider ID")
    args = parser.parse_args(argv)
    if args.list_models:
        rows = public_model_rows(args.provider)
        if not rows:
            parser.error("No bundled models matched the provider filter")
        for row in rows:
            print(json.dumps(row, ensure_ascii=False))
        return 0
    if args.provider is not None:
        parser.error("--provider is only supported with --list-models")
    if args.config is None and args.cwd is None:
        parser.error("--cwd is required unless --config supplies the workspace")
    if not args.check_config and not args.allow_host_tools:
        parser.error("--allow-host-tools is required: write/edit/bash run as your host user")
    try:
        if args.config is not None:
            config, cwd, data_dir = load_config_file(args.config)
        else:
            config = load_environment(os.environ)
            cwd, data_dir = Path.cwd(), Path.home() / ".tau-personal"
        settings = TelegramSettings(
            user_id=config.user_id,
            chat_id=config.chat_id,
            model=config.model,
            context_window_tokens=config.context_window_tokens,
            max_output_tokens=config.max_output_tokens,
            cwd=args.cwd.expanduser().resolve() if args.cwd is not None else cwd,
            data_dir=args.data_dir.expanduser().resolve()
            if args.data_dir is not None
            else data_dir,
        )
    except ValueError as exc:
        print(f"Configuration invalid: {exc}", file=sys.stderr)
        return 2
    except (OSError, RuntimeError):
        print("Configuration paths could not be resolved.", file=sys.stderr)
        return 2
    if args.check_config:
        print("Configuration valid; no network access or state writes performed.")
        info = catalog_model_info(
            config.model,
            base_url=config.base_url,
            configured_window=config.context_window_tokens,
            catalog_provider=config.catalog_provider,
            output_reserve=config.max_output_tokens,
        )
        if info.source != "configured" and not config.discover_limits:
            info = replace(info, discovery="disabled")
        print(info.status_text(config.max_output_tokens))
        return 0
    print(
        "Starting personal Telegram agent. Host tools are NOT sandboxed. Press Ctrl-C to stop.",
        file=sys.stderr,
    )
    try:
        asyncio.run(run_bot(config, settings))
    except KeyboardInterrupt:
        print("Stopped.", file=sys.stderr)
        return 130
    except Exception as exc:
        # Only known-safe categories/codes; arbitrary bodies can contain tokens.
        print(_safe_failure(exc), file=sys.stderr)
        return 1
    return 0
