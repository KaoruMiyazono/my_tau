"""Owner/private Telegram authentication, command parsing and supervised polling."""

from __future__ import annotations

import asyncio
import re
import time
from collections.abc import Callable
from typing import Any

from tau_personal.alwayson.models import PreparedSource, Principal, VerifiedInbound
from tau_personal.alwayson.ports import Ingress
from tau_personal.alwayson.schema import DEFAULT_INSTANCE
from tau_personal.channels.telegram.client import TelegramClient, TelegramError
from tau_personal.runtime.direct_queries import (
    MCP_USAGE,
    USAGE_HELP,
    WAITING_USAGE,
    parse_mcp_command,
    parse_usage_limit,
)
from tau_personal.runtime.memory_commands import USAGE as MEMORY_USAGE
from tau_personal.runtime.memory_commands import parse_command


class TelegramSource:
    def __init__(
        self,
        peer: TelegramClient,
        *,
        user_id: int,
        chat_id: int,
        workspace: str,
        clock: Callable[[], float] = time.time,
        approvals: bool = False,
    ) -> None:
        if type(approvals) is not bool or any(
            type(v) is not int or v <= 0 for v in (user_id, chat_id)
        ):
            raise ValueError("Explicit owner/private chat required")
        self.peer, self.user_id, self.chat_id = peer, user_id, chat_id
        self.workspace = workspace
        self.approvals = approvals
        self.started_at = int(clock())
        self.username = ""
        self.receiving = True

    async def prepare(self) -> PreparedSource:
        bot_id, self.username = await self.peer.identity()
        await self.peer.ensure_polling()
        return PreparedSource(
            DEFAULT_INSTANCE,
            "telegram",
            Principal(
                str(self.user_id),
                True,
                frozenset(
                    {"prompt", "local_control"}
                    | ({"approval_answer", "approval_view"} if self.approvals else set())
                ),
            ),
            "legacy-default",
            str(self.chat_id),
            str(self.chat_id),
            (bot_id, self.user_id, self.chat_id, self.workspace),
        )

    def authorized(self, message: dict[str, Any]) -> bool:
        sender, chat = message.get("from"), message.get("chat")
        return (
            isinstance(sender, dict)
            and isinstance(chat, dict)
            and type(sender.get("id")) is int
            and sender["id"] == self.user_id
            and sender.get("is_bot") is False
            and type(chat.get("id")) is int
            and chat["id"] == self.chat_id
            and chat.get("type") == "private"
            and type(message.get("date")) is int
            and message["date"] >= self.started_at
            and type(message.get("message_id")) is int
            and message["message_id"] > 0
        )

    def parse(self, message: dict[str, Any]) -> VerifiedInbound | None:
        if not self.authorized(message) or not isinstance(message.get("text"), str):
            return None
        mid, text = str(message["message_id"]), message["text"]
        kind, page, rejection = "prompt", 1, None
        natural = re.fullmatch(r"(批准|拒绝) ([0123456789ABCDEFGHJKMNPQRSTVWXYZ]{10})", text)
        if natural and self.approvals:
            return VerifiedInbound(mid, "approve" if natural[1] == "批准" else "deny", natural[2])
        if self.approvals and re.match(r"^(批准|拒绝)(?:\s|$)", text):
            return VerifiedInbound(mid, "approval_invalid", "")
        if text.startswith("/"):
            name, *args = text.split(maxsplit=1)
            base, sep, suffix = name.partition("@")
            if sep and suffix.casefold() != self.username.casefold():
                return None
            kind = base[1:].casefold()
            if kind in {"approve", "deny"} and self.approvals:
                if len(args) == 1 and re.fullmatch(
                    r"[0123456789ABCDEFGHJKMNPQRSTVWXYZ]{10}", args[0]
                ):
                    return VerifiedInbound(mid, kind, args[0])
                return VerifiedInbound(mid, "approval_invalid", "")
            if kind == "memory":
                try:
                    parse_command(args[0] if args else "")
                except Exception:
                    return VerifiedInbound(mid, "unsupported", text, rejection=MEMORY_USAGE)
                text = args[0].strip()
            elif kind == "waiting" and (
                not args or re.fullmatch(r"cancel [tmr][1-9][0-9]{0,18}", args[0].strip())
            ):
                text = args[0].strip() if args else ""
            elif kind == "mcp":
                command = (
                    parse_mcp_command(args[0]) if args and text.splitlines() == [text] else None
                )
                if command is None:
                    return VerifiedInbound(mid, "unsupported", "", rejection=MCP_USAGE)
                action, server = command
                text = action if server is None else f"{action} {server}"
            elif kind == "usage":
                limit = parse_usage_limit(args[0].strip() if args else "")
                if limit is None or text.splitlines() != [text]:
                    return VerifiedInbound(mid, "unsupported", "", rejection=USAGE_HELP)
                text = str(limit)
            elif kind == "session" and (
                not args or re.fullmatch(r"[1-9][0-9]{0,5}", args[0].strip())
            ):
                page = int(args[0]) if args else 1
            elif kind == "resume" and args and re.fullmatch(r"[1-9][0-9]{0,8}", args[0].strip()):
                text = args[0].strip()
            elif kind == "skill:development-workflow" and args and args[0].strip():
                kind, text = "prompt", "/skill:development-workflow " + args[0].strip()
            elif args or kind not in {"start", "help", "status", "cancel", "new", "compact"}:
                rejection = (
                    "用法：/session 或 /session 正整数页码；用 /resume 编号恢复。"
                    if kind == "session"
                    else "用法：/resume 正整数编号；先用 /session 查看。"
                    if kind == "resume"
                    else WAITING_USAGE
                    if kind == "waiting"
                    else "不支持此命令/参数；用 /help 查看。"
                )
                kind = "unsupported"
        return VerifiedInbound(mid, kind, text, page, rejection)

    async def handle(self, update: dict[str, Any], ingress: Ingress) -> None:
        if not self.receiving:
            return
        uid = update.get("update_id")
        if type(uid) is not int or uid < 0:
            return
        raw = update.get("message")
        message = self.parse(raw) if isinstance(raw, dict) else None
        if message is not None:
            await ingress.accept(message)
        # Advance only after durable admission/control handling, including ignored updates.
        ingress.advance(str(uid))

    async def run(self, ingress: Ingress) -> None:
        delay = 1
        while self.receiving:
            try:
                updates = await self.peer.updates(int(ingress.cursor))
            except TelegramError as error:
                if error.fatal:
                    raise
                await asyncio.sleep(delay)
                delay = min(delay * 2, 30)
                continue
            delay = 1
            for update in updates:
                if not self.receiving:
                    break
                await self.handle(update, ingress)
            if not updates:
                await asyncio.sleep(0.1)

    async def stop_receiving(self) -> None:
        self.receiving = False

    async def aclose(self) -> None:
        await self.stop_receiving()  # transport is borrowed, closed by its original owner
