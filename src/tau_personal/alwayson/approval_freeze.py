"""Strict immutable JSON envelope + domain-separated SHA256, never args previews."""

from __future__ import annotations

import hashlib
import hmac
import json
import math
import re
import secrets
from dataclasses import asdict
from datetime import datetime, timedelta
from typing import cast

from tau_agent.types import JSONValue
from tau_personal.alwayson.approval_models import ApprovalFailure, FreezeContext, FrozenCall
from tau_personal.alwayson.validation import utc_stamp

MAX_ENVELOPE = 65536
ALPHABET = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"
DOMAIN = b"my_tau.approval.v1\0"


def short_code() -> str:
    return "".join(secrets.choice(ALPHABET) for _ in range(10))


def valid_code(value: str) -> bool:
    return isinstance(value, str) and len(value) == 10 and all(c in ALPHABET for c in value)


def text(value: object, maximum: int = 256) -> str:
    if (
        type(value) is not str
        or not value.strip()
        or len(value) > maximum
        or any(ord(char) < 32 or ord(char) == 127 for char in value)
    ):
        raise ApprovalFailure()
    return value


def _json(value: object, depth: int = 0) -> JSONValue:
    if depth > 32:
        raise ApprovalFailure()
    if value is None or type(value) in {str, bool, int}:
        return cast(JSONValue, value)
    if type(value) is float and math.isfinite(value):
        return value
    if type(value) is list:
        return [_json(item, depth + 1) for item in value]
    if type(value) is dict and all(type(key) is str for key in value):
        return {key: _json(item, depth + 1) for key, item in value.items()}
    raise ApprovalFailure()


def canonical(value: object) -> str:
    try:
        encoded = json.dumps(
            _json(value), sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
        )
        if len(encoded.encode("utf-8")) > MAX_ENVELOPE:
            raise ApprovalFailure()
        return encoded
    except (ValueError, TypeError, OverflowError, RecursionError, UnicodeError):
        raise ApprovalFailure() from None


def _pairs(pairs: list[tuple[str, JSONValue]]) -> dict[str, JSONValue]:
    result: dict[str, JSONValue] = {}
    for key, value in pairs:
        if key in result:
            raise ApprovalFailure()
        result[key] = value
    return result


def _constant(value: str) -> JSONValue:
    raise ApprovalFailure()


def parse_arguments_json(encoded: str) -> dict[str, JSONValue]:
    try:
        if len(encoded.encode("utf-8")) > MAX_ENVELOPE:
            raise ApprovalFailure()
        value = json.loads(encoded, object_pairs_hook=_pairs, parse_constant=_constant)
        checked = _json(value)
        if not isinstance(checked, dict):
            raise ApprovalFailure()
        return checked
    except (ValueError, TypeError, RecursionError, UnicodeError):
        raise ApprovalFailure() from None


def freeze_call(context: FreezeContext, arguments: object) -> FrozenCall:
    try:
        if (
            type(context.run_id) is not int
            or context.run_id < 1
            or type(context.policy_revision) is not int
            or context.policy_revision < 1
            or context.mode not in {"main", "isolated"}
            or not re.fullmatch(r"[a-zA-Z_][a-zA-Z_0-9]{0,99}", context.tool_name)
            or not re.fullmatch(r"[0-9a-f]{64}", context.tool_schema_hash)
            or not re.fullmatch(r"[0-9a-f]{32}", context.request_nonce)
            or type(context.route.scope_version) is not int
            or context.route.scope_version < 1
            or type(context.route.route_version) is not int
            or context.route.route_version < 1
        ):
            raise ApprovalFailure()
        for value in (
            context.native_session_id,
            context.native_anchor_id,
            context.tool_call_id,
            context.executor_revision,
            context.route.scope_id,
            context.route.instance_id,
            context.route.conversation_id,
            context.route.route_id,
        ):
            text(value)
        requested = datetime.fromisoformat(utc_stamp(context.requested_at))
        expires = datetime.fromisoformat(utc_stamp(context.expires_at))
        if expires != requested + timedelta(hours=72) or type(arguments) is not dict:
            raise ApprovalFailure()
        envelope_value = {"schema_version": 1, **asdict(context), "args": arguments}
        encoded = canonical(envelope_value)
        return FrozenCall(encoded, hashlib.sha256(DOMAIN + encoded.encode()).hexdigest())
    except (ValueError, TypeError, OverflowError):
        raise ApprovalFailure() from None


def verify_frozen(frozen: FrozenCall) -> dict[str, JSONValue]:
    """Return a fresh deep value. Hash does not authenticate a privileged DB writer."""
    try:
        value = parse_arguments_json(frozen.envelope)
        if canonical(value) != frozen.envelope or not hmac.compare_digest(
            hashlib.sha256(DOMAIN + frozen.envelope.encode()).hexdigest(), frozen.digest
        ):
            raise ApprovalFailure("tampered")
        return value
    except (ApprovalFailure, ValueError, TypeError, UnicodeError):
        raise ApprovalFailure("tampered") from None
