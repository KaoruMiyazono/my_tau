"""Source checkout entry point; leaves Tau's scripts and packaging untouched."""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from tau_ai.env import OpenAICompatibleConfig
from tau_ai.openai_compatible import OpenAICompatibleProvider
from tau_personal.application.config import Config, load_config
from tau_personal.channels.telegram.app import Application
from tau_personal.channels.telegram.client import TelegramClient, TelegramError


@contextmanager
def process_lock(root: Path) -> Iterator[None]:
    if os.name != "posix":
        raise RuntimeError("This frontend currently requires POSIX process locking")
    import fcntl

    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    with (root / "telegram.lock").open("a") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise RuntimeError("Another frontend owns this state directory") from None
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


async def serve(config: Config) -> None:
    peer = TelegramClient(config.token)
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
    try:
        await Application(
            config.host, provider, peer, user_id=config.user_id, chat_id=config.chat_id
        ).run()
    finally:
        try:
            await provider.aclose()
        finally:
            await peer.aclose()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Telegram frontend for native Tau CodingSession")
    parser.add_argument(
        "--config", type=Path, required=True, help="Explicit private TOML; no ambient merge"
    )
    parser.add_argument("--check-config", action="store_true", help="Offline validation only")
    parser.add_argument(
        "--allow-host-tools", action="store_true", help="Accept non-sandboxed host tools"
    )
    args = parser.parse_args(argv)
    try:
        config = load_config(args.config)
        if args.check_config:
            print("配置结构有效（离线）；未验证凭证/服务，未启动 Agent。")
            return 0
        if not args.allow_host_tools:
            print("未启动：需显式 --allow-host-tools；cwd/trust 不是 OS 沙箱。", file=sys.stderr)
            return 2
        old_umask = os.umask(0o077)
        try:
            with process_lock(config.host.data_dir):
                asyncio.run(serve(config))
        finally:
            os.umask(old_umask)
        return 0
    except KeyboardInterrupt:
        return 0
    except TelegramError as error:
        print(
            f"Telegram 请求失败：HTTP {error.status or '未报告'}，API {error.code or '未报告'}；"
            "检查网络/代理、凭证或轮询冲突。详细内容未输出。",
            file=sys.stderr,
        )
        return 1
    except Exception:
        print(
            "启动/运行失败：检查新配置、状态目录、进程锁和服务连接；详细内容未输出。",
            file=sys.stderr,
        )
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
