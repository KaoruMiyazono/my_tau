"""Local owner commands that do not enter the main model turn."""

import re
from typing import Literal

QueryOperation = Literal["waiting", "memory", "mcp", "usage"]
USAGE_HELP = "用法：/usage 或 /usage 1-20（查看最近轮次，默认 5）。"
DEFAULT_USAGE_ROUNDS = 5
MCP_USAGE = "用法：/mcp status 或 /mcp reconnect [服务名]。"
WAITING_USAGE = "用法：/waiting 或 /waiting cancel t编号|m编号|r编号。"


def parse_usage_limit(text: str) -> int | None:
    if text == "":
        return DEFAULT_USAGE_ROUNDS
    if re.fullmatch(r"[1-9]|1[0-9]|20", text):
        return int(text)
    return None


def parse_mcp_command(text: str) -> tuple[str, str | None] | None:
    if text.splitlines() != [text]:
        return None
    parts = text.split()
    if parts == ["status"] or parts == ["reconnect"]:
        return parts[0], None
    if (
        len(parts) == 2
        and parts[0] == "reconnect"
        and len(parts[1]) <= 128
        and parts[1].isprintable()
    ):
        return "reconnect", parts[1]
    return None
