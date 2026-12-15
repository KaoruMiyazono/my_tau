"""Local owner commands that do not enter the main model turn."""

from typing import Literal

QueryOperation = Literal["waiting", "memory", "mcp"]
MCP_USAGE = "用法：/mcp status 或 /mcp reconnect [服务名]。"
WAITING_USAGE = "用法：/waiting 或 /waiting cancel t编号|m编号|r编号。"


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
