"""Explicit, pure platform timestamp/timezone validation; no ambient discovery."""

from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone, tzinfo
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


def utc_stamp(value: str) -> str:
    if not isinstance(value, str) or not re.fullmatch(
        r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}\.[0-9]{6}\+00:00", value
    ):
        raise ValueError("Expected canonical UTC timestamp")
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        raise ValueError("Invalid UTC timestamp") from None
    if parsed.isoformat(timespec="microseconds") != value:
        raise ValueError("Invalid UTC timestamp")
    return value


def parse_zone(value: str) -> tzinfo:
    if not isinstance(value, str) or not value:
        raise ValueError("Invalid zone")
    if re.fullmatch(r"[+-][0-9]{2}:[0-9]{2}", value):
        hours, minutes = map(int, value[1:].split(":"))
        if hours > 23 or minutes > 59:
            raise ValueError("Invalid zone")
        return timezone(timedelta(hours=hours, minutes=minutes) * (1 if value[0] == "+" else -1))
    try:
        return ZoneInfo(value)
    except (ValueError, ZoneInfoNotFoundError):
        raise ValueError("Invalid zone") from None
