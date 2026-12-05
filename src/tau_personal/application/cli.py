"""Source checkout entry point; leaves Tau's scripts and packaging untouched."""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
from collections.abc import Awaitable, Callable, Iterator
from contextlib import AsyncExitStack, contextmanager
from pathlib import Path

from tau_ai.env import OpenAICompatibleConfig
from tau_ai.openai_compatible import OpenAICompatibleProvider
from tau_personal.application.config import Config, ConfigError, load_config
from tau_personal.application.resources import install_development_skill
from tau_personal.channels.telegram.app import Application
from tau_personal.channels.telegram.client import TelegramClient, TelegramError
from tau_personal.runtime.diagnostics import (
    Diagnostic,
    Reason,
    SafeFailure,
    Stage,
    exception_diagnostic,
)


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


async def serve(config: Config) -> None:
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
            await Application(
                config.host, provider, peer, user_id=config.user_id, chat_id=config.chat_id
            ).run()
    except (SafeFailure, TelegramError):
        raise
    except Exception as error:
        raise SafeFailure(exception_diagnostic(error, Stage.INITIALIZE)) from None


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
        if config.collector is not None:
            raise SafeFailure(Diagnostic(Stage.COLLECTION, Reason.COLLECTION_PENDING))
        if not args.allow_host_tools:
            print("未启动：需显式 --allow-host-tools；cwd/trust 不是 OS 沙箱。", file=sys.stderr)
            return 2
        phase = Stage.LOCK
        old_umask = os.umask(0o077)
        try:
            with process_lock(config.host.data_dir):
                asyncio.run(serve(config))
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
