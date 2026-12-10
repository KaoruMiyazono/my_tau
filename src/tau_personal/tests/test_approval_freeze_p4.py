"""Immutable strict JSON and full-context digest tests, no history/model/effects."""

import hashlib
import math
from dataclasses import replace
from pathlib import Path

import pytest

from tau_personal.alwayson.approval_freeze import (
    ALPHABET,
    DOMAIN,
    MAX_ENVELOPE,
    canonical,
    freeze_call,
    parse_arguments_json,
    short_code,
    verify_frozen,
)
from tau_personal.alwayson.approval_models import ApprovalFailure, FrozenCall
from tau_personal.tests.approval_p4_fixture import at, new_context, opened


def test_canonical_nested_snapshot_is_deep_and_unicode_is_not_normalized(tmp_path: Path) -> None:
    state = opened(tmp_path / "state.db")
    try:
        ctx = new_context(state)
        args = {"z": [1, {"a": "汉字 e\u0301"}], "b": {"x": True, "n": None}}
        frozen = freeze_call(ctx, args)
        assert frozen.digest == hashlib.sha256(DOMAIN + frozen.envelope.encode()).hexdigest()
        args["z"] = ["CHANGED"]
        decoded = verify_frozen(frozen)
        assert decoded["args"] == {"z": [1, {"a": "汉字 e\u0301"}], "b": {"x": True, "n": None}}
        assert "汉字" in frozen.envelope and "CHANGED" not in frozen.envelope
        assert (
            freeze_call(ctx, {"value": "é"}).digest != freeze_call(ctx, {"value": "e\u0301"}).digest
        )
        assert "汉字" not in repr(frozen)
    finally:
        state.aclose()


@pytest.mark.parametrize(
    "arguments",
    [
        {"n": math.nan},
        {"n": math.inf},
        {"n": -math.inf},
        {1: "non-string-key"},
        {"x": (1, 2)},
        {"x": {1, 2}},
        {"x": object()},
        {"x": "\ud800"},
        [],
        None,
    ],
)
def test_invalid_json_arguments_are_refused_without_echo(tmp_path: Path, arguments: object) -> None:
    state = opened(tmp_path / "state.db")
    try:
        with pytest.raises(ApprovalFailure) as caught:
            freeze_call(new_context(state), arguments)
        assert str(caught.value) == "Approval operation refused: invalid"
    finally:
        state.aclose()


@pytest.mark.parametrize(
    "encoded",
    [
        '{"a":1,"a":2}',
        '{"x":{"a":1,"a":2}}',
        '{"x":NaN}',
        '{"x":Infinity}',
        "[1]",
        "{invalid",
        '{"x":1e9999}',
    ],
)
def test_raw_json_rejects_duplicate_keys_nonfinite_and_malformed(encoded: str) -> None:
    with pytest.raises(ApprovalFailure):
        parse_arguments_json(encoded)


def test_cycles_depth_and_utf8_byte_limit_are_bounded(tmp_path: Path) -> None:
    state = opened(tmp_path / "state.db")
    try:
        ctx = new_context(state)
        cycle: dict[str, object] = {}
        cycle["x"] = cycle
        with pytest.raises(ApprovalFailure):
            freeze_call(ctx, cycle)
        with pytest.raises(ApprovalFailure):
            freeze_call(ctx, {"x": "汉" * MAX_ENVELOPE})
        base = freeze_call(ctx, {"x": ""})
        room = MAX_ENVELOPE - len(base.envelope.encode())
        exact = freeze_call(ctx, {"x": "a" * room})
        assert len(exact.envelope.encode()) == MAX_ENVELOPE
        with pytest.raises(ApprovalFailure):
            freeze_call(ctx, {"x": "a" * (room + 1)})
    finally:
        state.aclose()


@pytest.mark.parametrize(
    "field,value",
    [
        ("run_id", 8),
        ("native_session_id", "another-native"),
        ("native_anchor_id", "another-anchor"),
        ("mode", "isolated"),
        ("tool_call_id", "another-call"),
        ("tool_name", "another_tool"),
        ("tool_schema_hash", "c" * 64),
        ("executor_revision", "v2"),
        ("policy_revision", 2),
        ("request_nonce", "b" * 32),
    ],
)
def test_every_frozen_context_field_changes_hash(tmp_path: Path, field: str, value: object) -> None:
    state = opened(tmp_path / "state.db")
    try:
        ctx = new_context(state)
        original = freeze_call(ctx, {"x": 1})
        changes = {
            "run_id": replace(ctx, run_id=8),
            "native_session_id": replace(ctx, native_session_id="another-native"),
            "native_anchor_id": replace(ctx, native_anchor_id="another-anchor"),
            "mode": replace(ctx, mode="isolated"),
            "tool_call_id": replace(ctx, tool_call_id="another-call"),
            "tool_name": replace(ctx, tool_name="another_tool"),
            "tool_schema_hash": replace(ctx, tool_schema_hash="c" * 64),
            "executor_revision": replace(ctx, executor_revision="v2"),
            "policy_revision": replace(ctx, policy_revision=2),
            "request_nonce": replace(ctx, request_nonce="b" * 32),
        }
        changed = changes[field]
        assert getattr(changed, field) == value
        assert freeze_call(changed, {"x": 1}).digest != original.digest
        assert (
            freeze_call(replace(ctx, requested_at=at(1), expires_at=at(73)), {"x": 1}).digest
            != original.digest
        )
        for route in (
            replace(ctx.route, instance_id="web:local"),
            replace(ctx.route, conversation_id="other"),
            replace(ctx.route, route_id="other"),
            replace(ctx.route, scope_id="other"),
            replace(ctx.route, scope_version=2),
            replace(ctx.route, route_version=2),
        ):
            assert freeze_call(replace(ctx, route=route), {"x": 1}).digest != original.digest
    finally:
        state.aclose()


@pytest.mark.parametrize("change", ["body", "hash", "whitespace"])
def test_tamper_never_returns_saved_arguments(tmp_path: Path, change: str) -> None:
    state = opened(tmp_path / "state.db")
    try:
        frozen = freeze_call(new_context(state), {"secret": "SYNTHETIC_PRIVATE"})
        changed = FrozenCall(
            frozen.envelope.replace("SYNTHETIC_PRIVATE", "ALTERED")
            if change == "body"
            else frozen.envelope + " "
            if change == "whitespace"
            else frozen.envelope,
            "0" * 64 if change == "hash" else frozen.digest,
        )
        with pytest.raises(ApprovalFailure, match="tampered"):
            verify_frozen(changed)
    finally:
        state.aclose()


def test_random_short_codes_are_not_digest_prefixes() -> None:
    codes = [short_code() for _ in range(128)]
    assert len(set(codes)) == 128
    assert all(len(code) == 10 and set(code) <= set(ALPHABET) for code in codes)
    assert canonical({"b": 1, "a": 2}) == '{"a":2,"b":1}'
