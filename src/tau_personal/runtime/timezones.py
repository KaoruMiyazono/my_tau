"""Explicit timezone parsing; ambient discovery is lazy and injectable."""

from __future__ import annotations

import os
from collections.abc import Mapping
from datetime import tzinfo
from pathlib import Path

from tau_personal.alwayson.validation import parse_zone as parse_zone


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
