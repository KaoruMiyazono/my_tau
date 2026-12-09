"""Source checkout entry point; leaves Tau's scripts and packaging untouched."""

from __future__ import annotations

import argparse
import asyncio
import os
import signal
import sys
from collections.abc import Awaitable, Callable, Iterator
from contextlib import AsyncExitStack, contextmanager, suppress
from pathlib import Path

from tau_ai.env import OpenAICompatibleConfig
from tau_ai.openai_compatible import OpenAICompatibleProvider
from tau_personal.application.config import Config, ConfigError, load_config
from tau_personal.application.resources import install_development_skill
from tau_personal.channels.telegram.app import Application
from tau_personal.channels.telegram.client import TelegramClient, TelegramError
from tau_personal.runtime.collection_service import run_with_collection
from tau_personal.runtime.collector import ManagedCollector
from tau_personal.runtime.diagnostics import (
    Diagnostic,
    Reason,
    SafeFailure,
    Stage,
    exception_diagnostic,
)
from tau_personal.runtime.memory_consolidation import CONSOLIDATION_TOKENS, ConsolidationClient
from tau_personal.runtime.memory_gate import GATE_TOKENS, GateClient


@contextmanager
def process_lock(root: Path) -> Iterator[None]:
    if os.name != "posix":
        raise SafeFailure(Diagnostic(Stage.LOCK, Reason.PLATFORM))
    import fcntl

    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    with (root / "telegram.lock").open("a") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise SafeFailure(Diagnostic(Stage.LOCK, Reason.LOCKED)) from None
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


async def _close_resource(close: Callable[[], Awaitable[None]]) -> None:
    try:
        await close()
    except Exception as error:
        raise SafeFailure(exception_diagnostic(error, Stage.SHUTDOWN)) from None


def _collection_permission(config: Config, allowed: bool) -> None:
    if config.collector is not None and not allowed:
        raise SafeFailure(Diagnostic(Stage.COLLECTION, Reason.COLLECTION_PERMISSION))
    if config.collector is None and allowed:
        raise SafeFailure(Diagnostic(Stage.COLLECTION, Reason.COLLECTION_CONFIG))
    if config.collector is not None and (
        config.host.watch_data_root is None
        or config.host.watch_data_root.resolve() != config.collector.data_root.resolve()
    ):
        raise SafeFailure(Diagnostic(Stage.COLLECTION, Reason.COLLECTION_ROOT))
    if config.collector is not None and os.name != "posix":
        raise SafeFailure(Diagnostic(Stage.COLLECTION, Reason.PLATFORM))


def create_gate_provider(config: Config) -> OpenAICompatibleProvider | None:
    memory = config.host.memory
    if memory is None or not memory.auto_recall or not memory.gate_enabled:
        return None
    # Explicitly reuse main endpoint/credential, never ambient config. A separate
    # transport budget avoids mutating or racing the main provider's token cap.
    return OpenAICompatibleProvider(
        OpenAICompatibleConfig(
            api_key=config.api_key,
            base_url=config.base_url,
            max_retries=0,
            max_tokens=GATE_TOKENS,
            timeout_seconds=8.0,
            provider_name="personal-memory-gate",
            supports_images=False,
        )
    )


def _consolidation_permission(config: Config, allowed: bool) -> None:
    enabled = bool(config.host.memory and config.host.memory.consolidation_enabled)
    if type(allowed) is not bool or enabled != allowed:
        raise SafeFailure(Diagnostic(Stage.MEMORY, Reason.RESOURCE))


def create_consolidation_provider(
    config: Config, *, allowed: bool = False
) -> OpenAICompatibleProvider | None:
    _consolidation_permission(config, allowed)
    if not allowed:
        return None
    return OpenAICompatibleProvider(
        OpenAICompatibleConfig(
            api_key=config.api_key,
            base_url=config.base_url,
            max_retries=0,
            max_tokens=CONSOLIDATION_TOKENS,
            timeout_seconds=30.0,
            provider_name="personal-memory-consolidation",
            supports_images=False,
        )
    )


async def serve(
    config: Config, *, allow_collection: bool = False, allow_consolidation: bool = False
) -> None:
    _collection_permission(config, allow_collection)
    _consolidation_permission(config, allow_consolidation)
    try:
        async with AsyncExitStack() as resources:
            peer = TelegramClient(config.token)
            resources.push_async_callback(_close_resource, peer.aclose)
            provider = OpenAICompatibleProvider(
                OpenAICompatibleConfig(
                    api_key=config.api_key,
                    base_url=config.base_url,
                    max_retries=0,
                    max_tokens=config.host.max_output_tokens,
                    provider_name="personal",
                    supports_images=False,
                )
            )
            resources.push_async_callback(_close_resource, provider.aclose)
            gate_provider = create_gate_provider(config)
            gate = None
            if gate_provider is not None:
                resources.push_async_callback(_close_resource, gate_provider.aclose)
                gate = GateClient(gate_provider, config.host.model)
            consolidation_provider = create_consolidation_provider(
                config, allowed=allow_consolidation
            )
            consolidator = None
            if consolidation_provider is not None:
                resources.push_async_callback(_close_resource, consolidation_provider.aclose)
                consolidator = ConsolidationClient(consolidation_provider, config.host.model)
            app = Application(
                config.host,
                provider,
                peer,
                user_id=config.user_id,
                chat_id=config.chat_id,
                gate=gate,
                consolidator=consolidator,
                allow_consolidation=allow_consolidation,
            )
            if config.collector is None:
                await app.run()
            else:
                await run_with_collection(ManagedCollector(config.collector), app.run)
    except (SafeFailure, TelegramError):
        raise
    except Exception as error:
        raise SafeFailure(exception_diagnostic(error, Stage.INITIALIZE)) from None


async def _serve_cli(config: Config, allowed: bool, allow_consolidation: bool = False) -> None:
    consolidation_args = {"allow_consolidation": True} if allow_consolidation else {}
    if config.collector is None:
        await serve(config, **consolidation_args)
        return
    loop = asyncio.get_running_loop()
    task = asyncio.current_task()
    assert task is not None
    previous = {sig: signal.getsignal(sig) for sig in (signal.SIGINT, signal.SIGTERM)}
    installed = []
    try:
        for sig in previous:
            loop.add_signal_handler(sig, task.cancel)
            installed.append(sig)
        with suppress(asyncio.CancelledError):
            await serve(config, allow_collection=allowed, **consolidation_args)
    finally:
        for sig in installed:
            loop.remove_signal_handler(sig)
            signal.signal(sig, previous[sig])


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Telegram frontend for native Tau CodingSession")
    parser.add_argument(
        "--config", type=Path, required=True, help="Explicit private TOML; no ambient merge"
    )
    action = parser.add_mutually_exclusive_group()
    action.add_argument("--check-config", action="store_true", help="Offline validation only")
    action.add_argument(
        "--install-development-skill",
        action="store_true",
        help="Install bundled native skill offline, without overwriting local changes",
    )
    parser.add_argument(
        "--allow-host-tools", action="store_true", help="Accept non-sandboxed host tools"
    )
    parser.add_argument(
        "--allow-collection",
        action="store_true",
        help="Allow trusted collector subprocess to read its accounts and collect health data",
    )
    parser.add_argument(
        "--allow-memory-consolidation",
        action="store_true",
        help=(
            "Authorize possibly paid same-model requests sending screened new "
            "user/assistant text, without thinking or raw tool messages/arguments"
        ),
    )
    args = parser.parse_args(argv)
    phase = Stage.CONFIG
    try:
        config = load_config(args.config)
        if args.check_config:
            print("配置结构有效（离线）；未验证凭证/服务，未启动 Agent。")
            return 0
        if args.install_development_skill:
            changed = install_development_skill(config.host)
            print("开发流 Skill 已安装。" if changed else "开发流 Skill 内容相同，未重复写入。")
            print("启用 resources.skills_enabled=true 后重启；未连接模型或 Telegram。")
            return 0
        _collection_permission(config, args.allow_collection)
        _consolidation_permission(config, args.allow_memory_consolidation)
        if not args.allow_host_tools:
            print("未启动：需显式 --allow-host-tools；cwd/trust 不是 OS 沙箱。", file=sys.stderr)
            return 2
        phase = Stage.LOCK
        old_umask = os.umask(0o077)
        try:
            with process_lock(config.host.data_dir):
                asyncio.run(
                    _serve_cli(config, args.allow_collection, args.allow_memory_consolidation)
                )
        finally:
            os.umask(old_umask)
        return 0
    except KeyboardInterrupt:
        return 0
    except ConfigError as error:
        print(error.diagnostic.status_text(), file=sys.stderr)
        return 1
    except TelegramError as error:
        print(error.diagnostic.status_text(), file=sys.stderr)
        return 1
    except SafeFailure as error:
        print(error.diagnostic.status_text(), file=sys.stderr)
        return 1
    except Exception as error:
        print(exception_diagnostic(error, phase).status_text(), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
