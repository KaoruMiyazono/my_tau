"""Explicit timezone parsing; ambient discovery is lazy and injectable."""

from __future__ import annotations

import os
import re
from collections.abc import Mapping
from datetime import timedelta, timezone, tzinfo
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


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


def zone_of(
    name: str | None = None,
    *,
    environ: Mapping[str, str] | None = None,
    localtime: Path = Path("/etc/localtime"),
) -> tzinfo:
    """Invalid explicit input fails; unusable ambient hints fall through to +08:00."""
    if name is not None:
        return parse_zone(name)
    candidate = (os.environ if environ is None else environ).get("TZ")
    if candidate:
        try:
            return parse_zone(candidate)
        except ValueError:
            pass
    try:
        if localtime.is_symlink():
            target = str(localtime.resolve(strict=False))
            if "/zoneinfo/" in target:
                return parse_zone(target.split("/zoneinfo/", 1)[1])
    except (OSError, RuntimeError, ValueError):
        pass
    return parse_zone("+08:00")
