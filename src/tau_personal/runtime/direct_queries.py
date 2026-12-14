"""Local owner commands that do not enter the main model turn."""

from typing import Literal

QueryOperation = Literal["waiting", "memory"]
WAITING_USAGE = "用法：/waiting 或 /waiting cancel t编号|m编号|r编号。"
